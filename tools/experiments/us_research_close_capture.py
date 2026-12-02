"""Capture one private, post-close Research proof; do not write decision state."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from httpx2 import BaseTransport, HTTPTransport
from pydantic import UUID4, BaseModel, ConfigDict
from tools.experiments.us_research_report import calendar_proof_from_bytes

from baibai_engine.data_collection.providers.alpaca import (
    DailyBarsQuery,
    capture_daily_bars,
    is_alpaca_symbol,
    read_complete_daily_bar_pages,
)
from baibai_engine.data_collection.providers.alpaca_http import (
    AlpacaCredentials,
    AlpacaHTTPReceipt,
)
from baibai_engine.data_collection.providers.alpaca_sip_native import Digest
from baibai_engine.data_collection.transport.http import (
    AcquisitionDeadlineExceeded,
    check_acquisition_deadline,
)
from baibai_engine.investment_judgment.us_proposal import (
    SIPDailyCloseZeroVolume,
    sip_daily_close_fields,
)
from baibai_engine.investment_judgment.us_research_admission import (
    USResearchListingBasis,
    require_us_research_listing,
)
from baibai_engine.machine_analysis.observations.stocks.listing_master_file import (
    decode_current_listing_master,
)
from baibai_engine.primitives.json import canonical_json
from baibai_engine.storage.objects.json import put_private
from baibai_engine.storage.objects.r2 import Boto3R2Store, LakePublishError, R2OperationStopped
from baibai_jobs.acquisition.economic_staging import stage_prefix
from baibai_jobs.integration.listing_master_current import (
    LISTING_MASTER_CURRENT_KEY,
    read_current_listing_master_bytes,
)
from baibai_jobs.integration.us_daily_handoff import (
    alpaca_paper_credentials_from_env,
    paced_sip_bar_reader,
    receive_operational_calendar,
    write_bars_proof,
    write_calendar_proof,
)
from baibai_jobs.integration.us_sip_request_window import (
    SIPDailyRequestPending,
    sip_daily_request_end,
)

_NY = ZoneInfo("America/New_York")
_REQUEST_MAX_BYTES = 1024
_PROOF_MAX_BYTES = 512 * 1024
_MEMBERS = ("calendar.json", "capture.json", "page-01.json")


class _Request(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    nonce: UUID4
    ticker: str
    venue: Literal["XNAS", "XNYS"]
    asset_id: UUID
    expected_date: date
    listing_master_sha256: Digest


class _MissingDailyBar(Exception):
    """A fully verified response contains no bar for the fixed symbol and session."""


class _Unavailable(Exception):
    def __init__(self, http_status: int | None = None) -> None:
        self.http_status = http_status


def request_key(digest: str) -> str:
    if re.fullmatch(r"[0-9a-f]{64}", digest) is None:
        raise ValueError("private Research request requires an exact digest")
    stage = stage_prefix(f"alpaca-sip-close-request-{digest}", namespace="source-inputs")
    return f"{stage}/request.json"


def _run_stage(run_id: str, attempt: str) -> str:
    if any(re.fullmatch(r"[1-9][0-9]{0,19}", value) is None for value in (run_id, attempt)):
        raise ValueError("private Research proof requires a workflow run and attempt")
    return f"alpaca-sip-close-{run_id}-{attempt}"


def proof_key(run_id: str, attempt: str) -> str:
    return stage_prefix(_run_stage(run_id, attempt), namespace="source-inputs") + "/proof.json"


def _verified(store: Boto3R2Store, key: str, *, digest: str, max_bytes: int) -> bytes:
    check_acquisition_deadline()
    result = store.get_verified_object(key, sha256=digest, max_bytes=max_bytes, single_attempt=True)
    if result is None:
        raise ValueError("private Research input is absent")
    return result[0]


def _capture(
    store: Boto3R2Store,
    *,
    request_digest: str,
    run_id: str,
    attempt: str,
    credentials: AlpacaCredentials,
    transport: BaseTransport,
    clock: Callable[[], datetime],
) -> None:
    key = proof_key(run_id, attempt)
    raw = _verified(
        store, request_key(request_digest), digest=request_digest, max_bytes=_REQUEST_MAX_BYTES
    )
    request = _Request.model_validate_json(raw)
    # The request is made privately, serialized canonically, and explicitly selected by digest.
    if (
        not is_alpaca_symbol(request.ticker)
        or raw != canonical_json(request.model_dump(mode="json")).encode()
    ):
        raise ValueError("invalid private Research request")
    day = request.expected_date
    today = clock().astimezone(_NY).date()
    if not today - timedelta(days=7) <= day <= today:
        raise ValueError("Research proof requires a recent New York session")

    check_acquisition_deadline()
    listing = read_current_listing_master_bytes(store, single_attempt=True)
    if listing is None or sha256(listing).hexdigest() != request.listing_master_sha256:
        raise ValueError("the current listing master does not match the approved pin")
    current = decode_current_listing_master(listing).get("US")
    listing_key = (request.venue, request.ticker)
    expected_id = f"us:alpaca:{request.asset_id}"
    if current is None or not any(
        row.key == listing_key and row.instrument_id == expected_id for row in current.slice.rows
    ):
        raise ValueError("the selected identity is not in the checked current roster")

    start = day - timedelta(days=7)
    calendar, calendar_wire = receive_operational_calendar(
        start, today, credentials=credentials, transport=transport, clock=clock
    )
    if calendar.problem is not None or calendar_wire is None:
        raise _Unavailable(calendar_wire.response.status_code if calendar_wire else None)
    session = calendar.session(day)
    if session is None:
        raise ValueError("the requested session is not in the verified calendar")
    checked = clock()
    close = session.close_at
    end_at = sip_daily_request_end(day, close_at=close, checked_at=checked)

    def admit(at: datetime) -> USResearchListingBasis:
        return require_us_research_listing(
            current,
            calendar,
            key=listing_key,
            cutoff=at,
            checked_at=at,
            price_session=day,
            session_close_at=close,
            allow_previous_roster=True,
        )

    basis = admit(checked)
    if basis.instrument_id != expected_id:
        raise ValueError("the selected identity cannot be proved at the price close")

    pages: dict[str, AlpacaHTTPReceipt] = {}

    def record(wire: AlpacaHTTPReceipt) -> None:
        pages[wire.url] = wire

    read, wait_and_retry = paced_sip_bar_reader(
        credentials=credentials, transport=transport, clock=clock, on_receipt=record
    )
    query = DailyBarsQuery((request.ticker,), day, day, "-", "raw", feed="sip", end_at=end_at)
    request_id = _run_stage(run_id, attempt)
    capture = capture_daily_bars(query, request_id=request_id, transport=read, max_pages=1)
    if wait_and_retry(capture):
        # A later wire read owns a distinct receipt, even for the same fixed query.
        capture = capture_daily_bars(
            query, request_id=f"{request_id}-retry", transport=read, max_pages=1
        )
    if not capture.complete:
        raise _Unavailable(capture.pages[0].response.status_code if capture.pages else None)
    finished = clock()
    if admit(finished) != basis:
        raise ValueError("the verified current Research scope changed during capture")

    def recheck_listing() -> None:
        # Check just the metadata, not the whole master again.
        check_acquisition_deadline()
        head = store.head(LISTING_MASTER_CURRENT_KEY, single_attempt=True)
        if (
            head is None
            or not head.etag
            or head.size != len(listing)
            or head.metadata.get("sha256") != request.listing_master_sha256
        ):
            raise ValueError("the current listing master changed during capture")

    ((_, groups),) = read_complete_daily_bar_pages(capture)
    bars = groups.get(request.ticker, [])
    if not bars:
        recheck_listing()
        raise _MissingDailyBar()
    if len(bars) != 1:
        raise _Unavailable()
    try:
        sip_daily_close_fields(
            capture,
            ticker=request.ticker,
            session_et=day,
            session_close_at=close,
            cutoff_at=finished,
        )
    except SIPDailyCloseZeroVolume:
        recheck_listing()
        raise

    with TemporaryDirectory(prefix="baibai-sip-close-proof-") as directory:
        path = Path(directory)
        calendar_path = path / "calendar.json"
        write_calendar_proof(calendar_path, wire=calendar_wire, start=start, end=today)
        try:
            restored_calendar = calendar_proof_from_bytes(calendar_path.read_bytes())
        except ValueError:
            raise _Unavailable() from None
        if restored_calendar != calendar:
            raise _Unavailable()
        write_bars_proof(path, capture, pages, bind_native_receipts=True)
        payload = canonical_json(
            {
                "format": "alpaca-sip-close-proof-v1",
                "request_sha256": request_digest,
                "ticker": request.ticker,
                "venue": request.venue,
                "instrument_id": basis.instrument_id,
                "expected_date": day.isoformat(),
                "listing_master_sha256": request.listing_master_sha256,
                "members": {name: (path / name).read_bytes().decode("utf-8") for name in _MEMBERS},
            }
        ).encode()

    recheck_listing()

    check_acquisition_deadline()
    put_private(
        store, key, payload, previous_etag=None, max_bytes=_PROOF_MAX_BYTES, single_attempt=True
    )
    verified = _verified(store, key, digest=sha256(payload).hexdigest(), max_bytes=_PROOF_MAX_BYTES)
    if verified != payload:
        raise LakePublishError("private Research proof readback differs")


def _now() -> datetime:
    return datetime.now(UTC)


def main() -> int:
    try:
        if (
            os.environ["GITHUB_EVENT_NAME"] != "workflow_dispatch"
            or os.environ["GITHUB_REPOSITORY"] != "koumatsumoto/baibai-loop"
            or os.environ["GITHUB_REF"] != "refs/heads/main"
        ):
            return 2
        with Path(os.environ["GITHUB_EVENT_PATH"]).open("rb") as event_file:
            event_bytes = event_file.read(128 * 1024 + 1)
        if len(event_bytes) > 128 * 1024:
            return 2
        event = json.loads(event_bytes)
        inputs = event["inputs"]
        digest = inputs["research_request"]
        if inputs["feed"] != "sip-close-proof" or type(digest) is not str:
            return 2
        run_id, attempt = os.environ["GITHUB_RUN_ID"], os.environ["GITHUB_RUN_ATTEMPT"]
        # Reject malformed inputs before opening any authenticated transport.
        request_key(digest)
        proof_key(run_id, attempt)
        credentials = alpaca_paper_credentials_from_env()
        with (
            closing(
                Boto3R2Store(
                    bucket="baibai-stores",
                    verify_put_with_head=False,
                    socket_timeout_seconds=10,
                )
            ) as store,
            HTTPTransport(trust_env=False, retries=0) as transport,
        ):
            _capture(
                store,
                request_digest=digest,
                run_id=run_id,
                attempt=attempt,
                credentials=credentials,
                transport=transport,
                clock=_now,
            )
    except SIPDailyRequestPending:
        return 3
    except _MissingDailyBar:
        return 7
    except SIPDailyCloseZeroVolume:
        return 9
    except _Unavailable as error:
        if error.http_status == 403:
            return 4
        if error.http_status == 429:
            return 8
        return 5
    except (LakePublishError, R2OperationStopped, AcquisitionDeadlineExceeded):
        return 6
    except (ArithmeticError, KeyError, OSError, TypeError, ValueError):
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
