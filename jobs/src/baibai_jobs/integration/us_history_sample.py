"""Collect one closed year of the fixed Alpaca SIP research sample, not daily inputs."""

from __future__ import annotations

import argparse
import base64
import json
import os
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, date, datetime
from hashlib import sha256
from typing import Literal
from uuid import uuid4
from zoneinfo import ZoneInfo

from httpx2 import HTTPTransport
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from baibai_engine.data_collection.providers.alpaca import (
    MAX_PAGES,
    BarsCapture,
    BarsResponse,
    DailyBarsQuery,
    capture_daily_bars,
)
from baibai_engine.data_collection.providers.alpaca_http import BARS_BODY_MAX_BYTES, receive_alpaca
from baibai_engine.data_collection.providers.alpaca_sip_native import Digest
from baibai_engine.machine_analysis.observations.prices.alpaca_normalization import (
    normalize_alpaca_daily_bars,
)
from baibai_engine.primitives.json import canonical_json
from baibai_engine.storage.objects.json import MAX_PRIVATE_OBJECT_BYTES, put_private, read_private
from baibai_engine.storage.objects.r2 import (
    Boto3R2Store,
    LakeCASConflict,
    LakePublishError,
    ObjectStore,
    R2Error,
    R2OperationStopped,
)
from baibai_jobs.integration.us_daily_handoff import alpaca_paper_credentials_from_env

SYMBOLS = ("SPY", "RSP", "SOXX", "XLF", "XLI", "NVDA", "KO")
PREFIX = "l1/alpaca/sip-history-sample/v1/"
_PAGE_LIMIT = 400
_NY = ZoneInfo("America/New_York")


class _OriginalPage(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    request_url: str
    status_code: Literal[200]
    received_at: AwareDatetime
    body_b64: str = Field(max_length=4 * ((BARS_BODY_MAX_BYTES + 2) // 3))
    body_sha256: Digest

    def response(self) -> BarsResponse:
        body = base64.b64decode(self.body_b64, validate=True)
        if not 0 < len(body) <= BARS_BODY_MAX_BYTES or sha256(body).hexdigest() != self.body_sha256:
            raise ValueError("annual SIP page size or digest differs from its receipt")
        return BarsResponse(self.status_code, self.received_at, body)


class _YearSample(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    format: Literal["alpaca-sip-history-sample-v1"]
    year: int
    request_id: str
    pages: tuple[_OriginalPage, ...] = Field(min_length=1, max_length=MAX_PAGES)


def _coverage(capture: BarsCapture) -> dict[str, dict[str, int | str]]:
    if any(
        page.response.received_at.astimezone(_NY).year <= capture.query.start.year
        or not 0 < len(page.response.body) <= BARS_BODY_MAX_BYTES
        for page in capture.pages
    ):
        raise ValueError("annual SIP receipt has an invalid clock or size")
    dates: dict[str, list[date]] = {symbol: [] for symbol in SYMBOLS}
    for row in normalize_alpaca_daily_bars(capture):
        # The ordinary normalizer groups identical observations and retains all their origins.
        # This bounded experiment requires a unique row for each symbol and session.
        if len(row.sources) != 1 or row.returned_symbol not in dates:
            raise ValueError("annual SIP sample has a duplicate or unexpected observation")
        dates[row.returned_symbol].append(row.trade_date)
    if not all(dates.values()):
        raise ValueError("annual SIP sample lacks one or more requested symbols")
    return {
        symbol: {"count": len(days), "first": min(days).isoformat(), "last": max(days).isoformat()}
        for symbol, days in dates.items()
    }


def _encode(capture: BarsCapture) -> bytes:
    return canonical_json(
        {
            "format": "alpaca-sip-history-sample-v1",
            "year": capture.query.start.year,
            "request_id": capture.request_id,
            "pages": [
                {
                    "request_url": page.request_url,
                    "status_code": page.response.status_code,
                    "received_at": page.response.received_at.isoformat(),
                    "body_b64": base64.b64encode(page.response.body).decode("ascii"),
                    "body_sha256": page.body_sha256,
                }
                for page in capture.pages
            ],
        }
    ).encode()


def _readback(query: DailyBarsQuery, payload: bytes) -> tuple[int, dict[str, dict[str, int | str]]]:
    evidence = _YearSample.model_validate_json(payload)
    if evidence.year != query.start.year:
        raise ValueError("annual SIP evidence does not match its year")
    receipts = iter(evidence.pages)

    def stored_response(url: str) -> BarsResponse:
        page = next(receipts, None)
        if page is None or url != page.request_url:
            raise ValueError("annual SIP receipt does not match its request")
        return page.response()

    capture = capture_daily_bars(query, request_id=evidence.request_id, transport=stored_response)
    if next(receipts, None) is not None:
        raise ValueError("annual SIP evidence contains extra pages")
    return len(capture.pages), _coverage(capture)


def _read_year(store: ObjectStore, key: str) -> bytes | None:
    if isinstance(store, Boto3R2Store):
        # Start Alpaca only after a definitive 404, not an optional transport failure.
        found = store.get_checked_object(
            key, max_bytes=MAX_PRIVATE_OBJECT_BYTES, single_attempt=True
        )
        return found[0] if found is not None else None
    saved = read_private(store, key)
    return saved.payload if saved is not None else None


def run_history_sample(
    store: ObjectStore,
    *,
    year: int,
    now: datetime,
    read_page: Callable[[str], BarsResponse],
) -> tuple[int, dict[str, object]]:
    """Save only a complete sample response, not a claim of complete session coverage."""
    if now.utcoffset() is None or not 2016 <= year < now.astimezone(_NY).year:
        raise ValueError("annual SIP sample requires a closed New York year since 2016")
    query = DailyBarsQuery(
        SYMBOLS,
        date(year, 1, 1),
        date(year, 12, 31),
        "-",
        "split",
        "sip",
        _PAGE_LIMIT,
    )
    key = f"{PREFIX}{year:04d}.json"

    def report(status: str, payload: bytes) -> tuple[int, dict[str, object]]:
        pages, coverage = _readback(query, payload)
        return 0, {
            "status": status,
            "year": year,
            "pages": pages,
            "coverage": coverage,
            "sha256": sha256(payload).hexdigest(),
            "bytes": len(payload),
            "historical_availability_proven": False,
        }

    existing = _read_year(store, key)
    if existing is not None:
        return report("already_saved", existing)

    capture = capture_daily_bars(
        query, request_id=f"sip-history-sample-{year}-{uuid4().hex}", transport=read_page
    )
    if not capture.complete:
        return 1, {
            "status": "capture_incomplete",
            "year": year,
            "reason": capture.failure or "no_receipt",
            "pages": len(capture.pages),
            **(
                {"http_status": capture.pages[-1].response.status_code}
                if capture.failure == "http_status"
                else {}
            ),
        }
    _coverage(capture)
    payload = _encode(capture)
    try:
        put_private(store, key, payload, previous_etag=None, single_attempt=True)
    except LakeCASConflict:
        winner = _read_year(store, key)
        if winner is None:
            raise
        return report("already_saved", winner)
    except LakePublishError as error:
        if isinstance(error, R2Error) and error.http_status in {401, 403, 429}:
            raise
        # A committed PUT can lose its response. Verify the exact file, never re-PUT.
        if _read_year(store, key) != payload:
            raise
    else:
        if _read_year(store, key) != payload:
            raise LakePublishError("annual SIP evidence readback differs from the saved sample")
    return report("saved", payload)


def _now() -> datetime:
    return datetime.now(UTC)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--year", type=int, required=True)
    year = parser.parse_args(argv).year
    try:
        with (
            closing(
                Boto3R2Store(
                    bucket=os.environ.get("R2_STORES_BUCKET") or "baibai-stores",
                    verify_put_with_head=False,
                )
            ) as store,
            HTTPTransport(trust_env=False, retries=0) as transport,
        ):
            code, summary = run_history_sample(
                store,
                year=year,
                now=_now(),
                read_page=lambda url: (
                    receive_alpaca(
                        url,
                        endpoint="bars",
                        credentials=alpaca_paper_credentials_from_env(),
                        transport=transport,
                        clock=_now,
                    ).response
                ),
            )
    except (ValueError, OSError, LakePublishError, R2OperationStopped) as error:
        code = 1
        summary = {"status": "failed", "year": year, "error_type": type(error).__name__}
    print(json.dumps(summary, ensure_ascii=False))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
