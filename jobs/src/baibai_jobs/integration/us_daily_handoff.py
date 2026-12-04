"""Acquire one date of approved SIP originals into a run-private workflow handoff."""

from __future__ import annotations

import os
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from logging import getLogger
from math import inf
from pathlib import Path
from time import monotonic
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from httpx2 import BaseTransport, HTTPTransport

from baibai_engine.data_collection.providers.alpaca import BarsCapture, BarsResponse
from baibai_engine.data_collection.providers.alpaca_calendar import AlpacaCalendarReading
from baibai_engine.data_collection.providers.alpaca_http import (
    AlpacaCredentials,
    AlpacaHTTPReceipt,
    AlpacaTransportReadError,
    receive_alpaca,
    receive_paper_calendar,
)
from baibai_engine.data_collection.providers.alpaca_sip_native import AlpacaSIPDay
from baibai_engine.data_collection.transport.http import (
    AcquisitionDeadlineExceeded,
    parse_retry_after_deadline,
    wait_for_read_retry,
)
from baibai_engine.machine_analysis.observations.stocks.listing_master_file import (
    ALPACA_ASSETS_SOURCE,
    LISTING_MASTER_MAX_BYTES,
    CurrentListingMarket,
    decode_current_listing_master,
)
from baibai_engine.storage.filesystem import write_bytes_atomic
from baibai_engine.storage.json import canonical_json, write_json_atomic
from baibai_jobs.integration.us_daily_plan import has_us_price_scope
from baibai_jobs.integration.us_daily_prices import (
    USDailyPriceCollection,
    collect_current_us_daily_prices,
    latest_closed_us_session,
)
from baibai_jobs.integration.us_sip_request_window import (
    SIPDailyRequestPending,
    sip_daily_request_end,
)

_LOG = getLogger(__name__)
_SOURCE = "alpaca-us-daily"
_NY = ZoneInfo("America/New_York")
_BARS_INTERVAL = 0.4  # Pace request starts to at most 150 per minute.
_RETRY_WAIT_CAP = 60.0
_RETRYABLE_BARS_STATUS = frozenset({408, 429, 500, 502, 503, 504})


def _now() -> datetime:
    return datetime.now(UTC)


def receive_operational_calendar(
    start: date,
    end: date,
    *,
    credentials: AlpacaCredentials,
    transport: BaseTransport,
    clock: Callable[[], datetime],
) -> tuple[AlpacaCalendarReading, AlpacaHTTPReceipt | None]:
    """Retry one rate-limited Paper calendar GET, never changing its date window."""

    def read() -> tuple[AlpacaCalendarReading, AlpacaHTTPReceipt | None]:
        return receive_paper_calendar(
            start, end, credentials=credentials, transport=transport, clock=clock
        )

    first = read()
    wire = first[1]
    if wire is None or wire.response.status_code != 429:
        return first
    until, unrepresentable = parse_retry_after_deadline(wire.retry_after, wire.response.received_at)
    if until is None and unrepresentable:
        return first
    delay = (
        (until - wire.response.received_at).total_seconds()
        if until is not None
        else _RETRY_WAIT_CAP
    )
    if delay > _RETRY_WAIT_CAP:
        return first
    try:
        wait_for_read_retry(delay)
        return read()
    except AcquisitionDeadlineExceeded:
        # A refused retry still leaves a verified 429; it does not make a calendar.
        return first


def receive_us_daily_calendar(
    *,
    credentials: AlpacaCredentials,
    transport: BaseTransport,
    clock: Callable[[], datetime],
) -> tuple[AlpacaCalendarReading, AlpacaHTTPReceipt | None]:
    first_clock = clock()
    if first_clock.utcoffset() is None:
        raise ValueError("US handoff clock requires a timezone")
    end = first_clock.astimezone(_NY).date()
    return receive_operational_calendar(
        end - timedelta(days=7), end, credentials=credentials, transport=transport, clock=clock
    )


def paced_sip_bar_reader(
    *,
    credentials: AlpacaCredentials,
    transport: BaseTransport,
    clock: Callable[[], datetime],
    on_receipt: Callable[[AlpacaHTTPReceipt], None] | None = None,
    wait: Callable[[float], None] = wait_for_read_retry,
    monotonic_clock: Callable[[], float] = monotonic,
) -> tuple[Callable[[str], BarsResponse], Callable[[BarsCapture], bool]]:
    """Share one start-rate and Retry-After budget across a unit of native SIP reads."""
    not_before: float | None = None
    last_wire: AlpacaHTTPReceipt | None = None
    transient_error = False
    provider_wait = False

    def read_bar_page(url: str) -> BarsResponse:
        nonlocal not_before, last_wire, transient_error, provider_wait
        if not_before is not None:
            delay = not_before - monotonic_clock()
            if delay > _RETRY_WAIT_CAP:
                raise AcquisitionDeadlineExceeded("Alpaca SIP wait exceeds this read budget")
            if delay > 0:
                wait(delay)
        not_before = monotonic_clock() + _BARS_INTERVAL
        transient_error = False
        provider_wait = False
        try:
            last_wire = receive_alpaca(
                url, endpoint="bars", credentials=credentials, transport=transport, clock=clock
            )
        except AlpacaTransportReadError:
            transient_error = True
            raise
        if on_receipt is not None:
            on_receipt(last_wire)
        received = last_wire.response.received_at
        if last_wire.response.status_code in _RETRYABLE_BARS_STATUS:
            until, unrepresentable = parse_retry_after_deadline(last_wire.retry_after, received)
            if until is not None or unrepresentable:
                provider_wait = True
                delay = (until - received).total_seconds() if until is not None else inf
                # Applies to any next GET, even after this batch spent its retry.
                not_before = max(not_before, monotonic_clock() + delay)
        return last_wire.response

    def wait_and_retry(capture: BarsCapture) -> bool:
        nonlocal not_before
        if capture.failure == "transport_error" and transient_error:
            delay = 1.0
        elif (
            capture.failure == "http_status"
            and last_wire is not None
            and last_wire.response.status_code in _RETRYABLE_BARS_STATUS
        ):
            delay = _RETRY_WAIT_CAP if last_wire.response.status_code == 429 else 1.0
        else:
            return False
        if not provider_wait:
            now = monotonic_clock()
            not_before = max(not_before or now, now + delay)
        return True

    return read_bar_page, wait_and_retry


def receive_us_daily_prices(
    current: CurrentListingMarket | None,
    *,
    calendar: AlpacaCalendarReading,
    credentials: AlpacaCredentials,
    transport: BaseTransport,
    clock: Callable[[], datetime],
    attempt_id: UUID,
    expected_session: date | None = None,
    session_cutoff: datetime | None = None,
    close_as_of: datetime | None = None,
    request_end_at: datetime | None = None,
    previous_session: date | None = None,
    previous_day: AlpacaSIPDay | None = None,
    wait: Callable[[float], None] = wait_for_read_retry,
    monotonic_clock: Callable[[], float] = monotonic,
) -> USDailyPriceCollection | None:
    """Collect the fixed close using the supplied Alpaca roster; do not write storage."""
    read_bar_page, wait_and_retry = paced_sip_bar_reader(
        credentials=credentials,
        transport=transport,
        clock=clock,
        wait=wait,
        monotonic_clock=monotonic_clock,
    )
    return collect_current_us_daily_prices(
        current,
        calendar,
        attempt_id=attempt_id,
        clock=clock,
        transport=read_bar_page,
        expected_price_session=expected_session,
        session_cutoff=session_cutoff,
        close_as_of=close_as_of,
        request_end_at=request_end_at,
        closed_session_pin=True,
        previous_session=previous_session,
        wait_and_retry=wait_and_retry,
        previous_day=previous_day,
    )


def _page_spec(wire: AlpacaHTTPReceipt, *, digest: str) -> dict[str, object]:
    return {
        "request_url": wire.url,
        "response_url": wire.url,
        "status": wire.response.status_code,
        "complete": True,
        "redirected": False,
        "received_at": wire.response.received_at.isoformat(),
        "sha256": digest,
    }


def write_calendar_proof(path: Path, *, wire: AlpacaHTTPReceipt, start: date, end: date) -> str:
    body = wire.response.body
    write_json_atomic(
        path,
        {
            **_page_spec(wire, digest=sha256(body).hexdigest()),
            "start": start.isoformat(),
            "end": end.isoformat(),
            "body": body.decode("utf-8"),
        },
    )
    return sha256(path.read_bytes()).hexdigest()


def write_bars_proof(
    directory: Path,
    capture: BarsCapture,
    pages: dict[str, AlpacaHTTPReceipt],
    *,
    bind_native_receipts: bool,
) -> str:
    manifest: list[dict[str, object]] = []
    for page in capture.pages:
        wire = pages[page.request_url]
        name = f"page-{page.page_number:02d}.json"
        write_bytes_atomic(directory / name, page.response.body)
        member = {
            **_page_spec(wire, digest=page.body_sha256),
            "file": name,
            "headers": dict(wire.headers),
        }
        if bind_native_receipts:
            member["receipt_id"] = page.receipt_id
        manifest.append(member)
    data = canonical_json(
        {
            **({} if bind_native_receipts else {"source_handoff": _SOURCE}),
            "request_id": capture.request_id,
            "start": capture.query.start.isoformat(),
            "end": capture.query.end.isoformat(),
            **({"end_at": capture.query.end_at.isoformat()} if capture.query.end_at else {}),
            "symbols": list(capture.query.symbols),
            "pages": manifest,
        }
    )
    write_bytes_atomic(directory / "capture.json", data)
    return sha256(data).hexdigest()


def _save(
    directory: Path,
    collection: USDailyPriceCollection,
    *,
    listing_sha: str,
    calendar: AlpacaHTTPReceipt,
    calendar_start: date,
    calendar_end: date,
    pages: dict[str, AlpacaHTTPReceipt],
) -> dict[str, object]:
    plan = collection.plan
    observations = len(collection.observations)
    zero_volume = sum(len(r.coverage.zero_volume) for r in collection.receipts)
    report: dict[str, object] = {
        "source": _SOURCE,
        "asof": plan.price_session.isoformat(),
        "listing_session": plan.listing_session.isoformat(),
        "listing_master_sha256": listing_sha,
        "calendar": "calendar.json",
        "status": "complete" if collection.fully_observed else "partial",
        "expected": len(plan.targets),
        "received": observations,
        "zero_volume": zero_volume,
        "missing": sum(len(r.coverage.missing) for r in collection.receipts),
        "unverified": sum(len(r.coverage.unverified) for r in collection.receipts),
        "http_errors": sorted(
            {
                receipt.capture.pages[-1].response.status_code
                for receipt in collection.receipts
                if receipt.capture is not None and receipt.capture.failure == "http_status"
            }
        ),
    }
    # Retain proof even when every returned raw observation has zero volume.
    if not (observations or zero_volume):
        return {**report, "status": "unavailable", "calendar": None}
    directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    write_calendar_proof(
        directory / "calendar.json",
        wire=calendar,
        start=calendar_start,
        end=calendar_end,
    )
    batches: list[dict[str, object]] = []
    for index, item in enumerate(collection.receipts, 1):
        coverage, capture = item.coverage, item.capture
        proof: str | None = None
        proof_sha: str | None = None
        if (
            capture is not None
            and coverage.failure is None
            and (coverage.observations or coverage.zero_volume)
        ):
            batch_directory = directory / f"batch-{index:03d}"
            proof = f"{batch_directory.name}/capture.json"
            proof_sha = write_bars_proof(
                batch_directory, capture, pages, bind_native_receipts=False
            )
        batches.append(
            {
                "proof": proof,
                "proof_sha256": proof_sha,
                "expected": len(coverage.batch.expected),
                "received": len(coverage.received),
                "zero_volume": len(coverage.zero_volume),
                "missing": len(coverage.missing),
                "unverified": len(coverage.unverified),
                "failure": coverage.failure,
            }
        )
    # Commit marker, after all private proof files. The existing authored proof
    # reader uses these exact manifests without installing a second price store.
    write_json_atomic(directory / "result.json", {**report, "batches": batches})
    return report


def acquire_us_daily(
    *,
    listing_master: Path,
    directory: Path,
    expected_session: date | None,
    transport: BaseTransport,
    credentials: AlpacaCredentials,
    clock: Callable[[], datetime],
) -> dict[str, object]:
    if directory.exists(follow_symlinks=False):
        raise FileExistsError("US price handoff must use a new run-private directory")
    with listing_master.open("rb") as stream:
        listing_bytes = stream.read(LISTING_MASTER_MAX_BYTES + 1)
    current = decode_current_listing_master(listing_bytes).get("US")
    if current is None or not has_us_price_scope(current):
        return {"source": _SOURCE, "status": "scope_unavailable"}
    calendar, calendar_wire = receive_us_daily_calendar(
        credentials=credentials, transport=transport, clock=clock
    )
    if calendar.problem is not None:
        report: dict[str, object] = {
            "source": _SOURCE,
            "status": "calendar_unavailable",
            "reason": calendar.problem,
        }
        if calendar_wire is not None:
            return {**report, "http_status": calendar_wire.response.status_code}
        return report

    cutoff = clock()
    session = latest_closed_us_session(calendar, cutoff=cutoff)
    if (
        calendar_wire is None
        or session is None
        or (expected_session is not None and session.trading_date != expected_session)
    ):
        return {"source": _SOURCE, "status": "session_or_scope_unavailable"}
    try:
        request_end_at = sip_daily_request_end(
            session.trading_date, close_at=session.close_at, checked_at=cutoff
        )
    except SIPDailyRequestPending:
        return {"source": _SOURCE, "status": "pending_historical_sip"}

    # A fixed close may use the same pre-close Alpaca pin as ordinary daily ingestion.
    # Don't redirect a fresh roster (including carried UUIDs) or an implicit latest request.
    retained = (
        expected_session is not None
        and current.source == ALPACA_ASSETS_SOURCE
        and current.slice.session < cutoff.astimezone(_NY).date()
        and current.received_at < session.close_at
    )
    previous = (
        calendar.previous_session_date(session)
        if retained and current.slice.session < session.trading_date
        else None
    )
    pages: dict[str, AlpacaHTTPReceipt] = {}

    def read_bar_page(url: str) -> BarsResponse:
        page = receive_alpaca(
            url, endpoint="bars", credentials=credentials, transport=transport, clock=clock
        )
        pages[url] = page
        return page.response

    collection = collect_current_us_daily_prices(
        current,
        calendar,
        attempt_id=uuid4(),
        clock=clock,
        transport=read_bar_page,
        expected_price_session=session.trading_date,
        session_cutoff=cutoff,
        request_end_at=request_end_at,
        closed_session_pin=retained,
        previous_session=previous,
    )
    if collection is None:
        return {"source": _SOURCE, "status": "session_or_scope_unavailable"}
    if retained:
        _LOG.warning(
            "US SIP handoff uses listing master %s (received %s) for price session %s",
            current.slice.session,
            current.received_at.isoformat(),
            session.trading_date,
        )
    return _save(
        directory,
        collection,
        listing_sha=sha256(listing_bytes).hexdigest(),
        calendar=calendar_wire,
        calendar_start=calendar.start,
        calendar_end=calendar.end,
        pages=pages,
    )


def alpaca_paper_credentials_from_env() -> AlpacaCredentials:
    return AlpacaCredentials(
        os.environ.get("APCA_API_KEY_ID", ""), os.environ.get("APCA_API_SECRET_KEY", "")
    )


def acquire_us_daily_from_env(
    *, listing_master: Path, directory: Path, expected_session: date | None
) -> dict[str, object]:
    credentials = alpaca_paper_credentials_from_env()
    with HTTPTransport(trust_env=False, retries=0) as transport:
        return acquire_us_daily(
            listing_master=listing_master,
            directory=directory,
            expected_session=expected_session,
            transport=transport,
            credentials=credentials,
            clock=_now,
        )
