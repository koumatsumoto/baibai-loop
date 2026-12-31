"""Read fixed US provider originals and encode their private transfer receipts.

No provider calls, screening or report authoring; callers own admission and writes.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from datetime import UTC, date, datetime
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from httpx2 import Headers

from baibai_engine.data_collection.providers.alpaca import (
    PAGE_LIMIT,
    AlpacaBarsFeed,
    BarsCapture,
    BarsResponse,
    DailyBarsQuery,
    capture_daily_bars,
)
from baibai_engine.data_collection.providers.alpaca_calendar import (
    AlpacaCalendarReading,
    AlpacaCalendarResponse,
    read_paper_us_calendar,
)
from baibai_engine.primitives.json import unique_json_object

if TYPE_CHECKING:
    from baibai_engine.data_collection.providers.alpaca_http import AlpacaHTTPReceipt

_CONTENT_HEADERS = {
    "content-type",
    "content-length",
    "content-encoding",
    "content-range",
    "transfer-encoding",
}
type FixedReceiptRecord = dict[str, Any]
type FixedBodyLoader = Callable[[str], bytes]


def read_fixed_receipt_clock(value: str) -> datetime:
    """Keep the exact UTC reading of a fixed page receipt, including the original precision rule."""
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() is None or not re.search(r"(?:Z|[+-][0-9]{2}:[0-5][0-9])\Z", value):
        raise ValueError("fixed receipt clocks require a Z or ±HH:MM offset")
    # fromisoformat silently truncates; do not collapse a later receipt into the cutoff.
    if any(fraction[6:].strip("0") for fraction in re.findall(r"[.,]([0-9]+)", value)):
        raise ValueError("fixed receipt clocks require exact microsecond precision")
    return stamp.astimezone(UTC)


def read_fixed_iso_day(value: str) -> date:
    day = date.fromisoformat(value)
    if day.isoformat() != value:
        raise ValueError("fixed periods require ISO dates")
    return day


def read_fixed_response(
    row: FixedReceiptRecord, load: FixedBodyLoader
) -> tuple[bytes, int, datetime]:
    body = load(row["file"])
    if sha256(body).hexdigest() != row["sha256"]:
        raise ValueError("raw body SHA-256 mismatch")
    status = row["status"]
    if type(status) is not int or not 100 <= status <= 599:
        raise ValueError("invalid captured HTTP status")
    return body, status, read_fixed_receipt_clock(row["received_at"])


def fixed_content_headers(record: FixedReceiptRecord) -> Headers:
    raw = record.get("headers", {})
    if not isinstance(raw, dict) or any(
        not isinstance(key, str) or not isinstance(value, str) for key, value in raw.items()
    ):
        raise ValueError("invalid captured response headers")
    return Headers({key: value for key, value in raw.items() if key.lower() in _CONTENT_HEADERS})


def _whole_identity_headers(record: FixedReceiptRecord, body: bytes) -> Headers:
    """Check recorded wire claims about these fixed, unencoded original bytes."""
    headers = fixed_content_headers(record)
    length = headers.get("Content-Length")
    transfer = headers.get("Transfer-Encoding")
    if (
        "Content-Range" in headers
        or headers.get("Content-Encoding", "identity").strip().lower() != "identity"
        or (transfer is not None and (transfer.strip().lower() != "chunked" or length is not None))
        or (length is not None and (length.strip().lstrip("0") or "0") != str(len(body)))
    ):
        raise ValueError("incomplete, encoded or inconsistent original response")
    return headers


def complete_single_hop(record: FixedReceiptRecord, url: str) -> bool:
    return (
        record.get("request_url") == record.get("response_url") == url
        and record.get("complete") is True
        and record.get("redirected") is False
    )


def read_fixed_alpaca_capture(
    spec: FixedReceiptRecord,
    symbols: tuple[str, ...],
    load: FixedBodyLoader,
    cutoff: datetime,
    *,
    adjustment: Literal["raw", "split"] = "split",
    feed: AlpacaBarsFeed = "iex",
    page_limit: int = PAGE_LIMIT,
    end_at: datetime | None = None,
) -> BarsCapture | str:
    try:
        pages = spec["pages"]
        if not isinstance(pages, list) or not pages:
            return "alpaca_receipt_missing"
        # Even an empty terminal page defines completeness. Do not read future bodies.
        if any(read_fixed_receipt_clock(page["received_at"]) > cutoff for page in pages):
            return "alpaca_chain_not_yet_received"
        query = DailyBarsQuery(
            symbols,
            read_fixed_iso_day(spec["start"]),
            read_fixed_iso_day(spec["end"]),
            "-",
            adjustment,
            feed=feed,
            page_limit=page_limit,
            end_at=end_at,
        )
        receipts = iter(pages)

        def recorded_response(url: str) -> BarsResponse:
            page = next(receipts, None)
            if page is None:
                raise OSError("no fixed receipt for next page")
            if not complete_single_hop(page, url):
                raise ValueError("Alpaca page was not fully received from the fixed query")
            body, status, received = read_fixed_response(page, load)
            if status == 200:
                _whole_identity_headers(page, body)
            return BarsResponse(status, received, body)

        capture = capture_daily_bars(
            query, request_id=spec["request_id"], transport=recorded_response
        )
        if capture.failure is not None:
            return f"alpaca_incomplete:{capture.failure}"
        if next(receipts, None) is not None:
            return "alpaca_invalid_fixed_receipt"
        return capture
    except (KeyError, TypeError, ValueError, OSError, ArithmeticError):
        return "alpaca_invalid_fixed_receipt"


def adjacent_body_loader(manifest: Path) -> FixedBodyLoader:
    root = manifest.resolve().parent

    def read_native(name: str) -> bytes:
        if Path(name).name != name or name in ("", ".", ".."):
            raise ValueError("provider body file must be adjacent to the manifest")
        path = (root / name).resolve()
        if path.parent != root:
            raise ValueError("provider body file escapes the designated directory")
        return path.read_bytes()

    return read_native


def decode_fixed_json(body: bytes) -> object:
    return json.loads(
        body.decode("utf-8"), object_pairs_hook=unique_json_object, parse_float=Decimal
    )


def read_transfer_time(stamp: object) -> datetime:
    """Read the strict transfer field used by the committed handoff and calendar formats."""
    if (
        not isinstance(stamp, str)
        or stamp.endswith("-00:00")
        or re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
            r"(?:\.[0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])",
            stamp,
        )
        is None
    ):
        raise ValueError("receipt requires an exact transfer time")
    return datetime.fromisoformat(stamp)


CALENDAR_PROOF_MAX_BYTES = 32 * 1024


def read_calendar_proof_file(path: Path) -> AlpacaCalendarReading:
    # This is a run-local capture, not a new live request or a calendar store.
    with path.open("rb") as stream:
        return calendar_proof_from_bytes(stream.read(CALENDAR_PROOF_MAX_BYTES + 1))


def calendar_proof_from_bytes(data: bytes) -> AlpacaCalendarReading:
    """Replay exactly the recorded Paper Calendar request and original body."""
    if len(data) > CALENDAR_PROOF_MAX_BYTES:
        raise ValueError("US calendar receipt exceeds its size bound")
    spec = json.loads(data, object_pairs_hook=unique_json_object)
    if not isinstance(spec, dict) or set(spec) != {
        "start",
        "end",
        "request_url",
        "response_url",
        "received_at",
        "status",
        "complete",
        "redirected",
        "body",
        "sha256",
    }:
        raise ValueError("invalid US calendar receipt fields")
    if (
        not isinstance(body := spec["body"], str)
        or spec["redirected"] is not False
        or type(spec["status"]) is not int
        or spec["complete"] is not True
    ):
        raise ValueError("unverified US calendar receipt")
    payload = body.encode("utf-8")
    if sha256(payload).hexdigest() != spec["sha256"]:
        raise ValueError("US calendar receipt body differs")

    def fixed_response(url: str) -> AlpacaCalendarResponse:
        if spec["request_url"] != url:
            raise ValueError("US calendar receipt request does not match its window")
        return AlpacaCalendarResponse(
            response_url=spec["response_url"],
            status_code=spec["status"],
            received_at=read_transfer_time(spec["received_at"]),
            body=payload,
            complete=True,
        )

    return read_paper_us_calendar(
        date.fromisoformat(spec["start"]),
        date.fromisoformat(spec["end"]),
        get_authorized=fixed_response,
    )


def alpaca_wire_receipt_fields(wire: AlpacaHTTPReceipt, *, digest: str) -> dict[str, object]:
    return {
        "request_url": wire.url,
        "response_url": wire.url,
        "status": wire.response.status_code,
        "complete": True,
        "redirected": False,
        "received_at": wire.response.received_at.isoformat(),
        "sha256": digest,
    }


def calendar_proof_record(wire: AlpacaHTTPReceipt, *, start: date, end: date) -> dict[str, object]:
    body = wire.response.body
    return {
        **alpaca_wire_receipt_fields(wire, digest=sha256(body).hexdigest()),
        "start": start.isoformat(),
        "end": end.isoformat(),
        "body": body.decode("utf-8"),
    }
