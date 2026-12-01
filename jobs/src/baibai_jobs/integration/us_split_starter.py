"""Short vendor-split source for the current US daily: no price writes or experimental tools."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from hashlib import sha256
from itertools import zip_longest
from time import monotonic
from uuid import UUID

from httpx2 import BaseTransport

from baibai_engine.data_collection.providers.alpaca import (
    BarsCapture,
    capture_daily_bars,
)
from baibai_engine.data_collection.providers.alpaca_calendar import (
    AlpacaCalendarReading,
    AlpacaCalendarResponse,
    read_paper_us_calendar,
)
from baibai_engine.data_collection.providers.alpaca_http import (
    AlpacaCredentials,
    AlpacaHTTPReceipt,
)
from baibai_engine.data_collection.providers.alpaca_sip_native import (
    AlpacaSIPDay,
    SavedAlpacaSIPDay,
)
from baibai_engine.data_collection.transport.http import wait_for_read_retry
from baibai_engine.machine_analysis.models.market_context.us_industry import US_INDUSTRY_BENCHMARKS
from baibai_engine.machine_analysis.observations.prices.us_sip_coverage import AlpacaSIPDailyBatch
from baibai_engine.machine_analysis.observations.stocks.listing_master_file import (
    ALPACA_ASSETS_SOURCE,
    CurrentListingMarket,
    decode_current_listing_master,
)
from baibai_engine.primitives.json import canonical_json
from baibai_jobs.integration.us_daily_handoff import paced_sip_bar_reader
from baibai_jobs.integration.us_daily_plan import (
    USTechnicalScope,
    _verified_window,
    plan_current_alpaca_research_prices,
    plan_us_technical_scope,
    starter_history_first,
)
from baibai_jobs.integration.us_daily_prices import native_sip_scope, require_native_sip_scope
from baibai_jobs.integration.us_sip_request_window import (
    SIP_DAILY_DELAY,
    SIPDailyRequestPending,
    sip_daily_request_end,
)
from baibai_jobs.integration.us_technical_handoff import (
    _batches,
    _read_calendar_windows,
    technical_request_id,
)
from baibai_jobs.integration.us_technical_input import USTechnicalInput, _admit_models

type CalendarWires = tuple[tuple[AlpacaCalendarReading, AlpacaHTTPReceipt], ...]


@dataclass(frozen=True, slots=True)
class USSplitStarterSource:
    listing_bytes: bytes
    raw_sha256: str
    session: date
    cutoff_at: datetime
    calendars: CalendarWires
    captures: tuple[BarsCapture, ...]
    end_at: datetime | None = None


def _bound_scope(
    current: CurrentListingMarket | None,
    readings: tuple[AlpacaCalendarReading, ...],
    cutoff: datetime,
    *,
    session: date,
    closed_at: datetime,
    expected: int,
    scope_sha256: str,
    day: AlpacaSIPDay | None,
    previous_session: date | None,
) -> USTechnicalScope | None:
    if current is None or current.source != ALPACA_ASSETS_SOURCE:
        return None
    scope = plan_us_technical_scope(
        current,
        readings,
        cutoff=cutoff,
        closed_session_pin=True,
        previous_session=previous_session,
        expected_price_session=session,
    )
    if scope is None or scope.calendar.as_of != session or scope.closed_at != closed_at:
        return None
    # today_open is not used for the previous closed-session pin.
    plan = plan_current_alpaca_research_prices(
        current,
        today_open=False,
        price_session=session,
        cutoff=cutoff,
        adjustment="raw",
        price_close_at=scope.closed_at,
        closed_session_pin=True,
        previous_session=previous_session,
    )
    if plan is None:
        return None
    if day is not None:
        if day.unverified or not day.bars or any(bar.received_at > cutoff for bar in day.bars):
            return None
        try:
            require_native_sip_scope(day, plan, closed_at=scope.closed_at)
        except ValueError:
            return None
    else:
        # Already verified by the native producer; L2 checks only that those
        # facts describe the exact same list/close. This is not an L3 quote.
        if expected != len(plan.targets) or native_sip_scope(plan)[1] != scope_sha256:
            return None
    return scope


def _requests(
    scope: USTechnicalScope,
    listing_sha: str,
    raw_sha: str,
    windows: CalendarWires,
    *,
    end_at: datetime | None = None,
) -> Iterator[tuple[AlpacaSIPDailyBatch, str]]:
    # Keep legacy IDs; timed attempts additionally bind the actual fixed request bound.
    profile = (
        ["alpaca-sip-split-starter-v1"]
        if end_at is None
        else ["alpaca-sip-split-starter-timed-v1", end_at.astimezone(UTC)]
    )
    seed = canonical_json(
        [
            *profile,
            listing_sha,
            raw_sha,
            [
                [
                    wire.url,
                    wire.response.received_at,
                    sha256(wire.response.body).hexdigest(),
                ]
                for _, wire in windows
            ],
        ]
    )
    attempt = UUID(bytes=sha256(seed.encode()).digest()[:16])
    limited = replace(scope, first=starter_history_first(scope))
    for index, batch in enumerate(_batches(limited), 1):
        if end_at is not None:
            batch = replace(batch, query=replace(batch.query, end_at=end_at))
        yield (
            batch,
            technical_request_id(
                attempt,
                listing_sha=listing_sha,
                as_of=scope.calendar.as_of,
                ordinal=index,
                closed_session_pin=True,
            ),
        )


def _timed_receipts_match(source: USSplitStarterSource, *, closed_at: datetime) -> bool:
    end = source.end_at
    if end is None:
        return True  # Historic date-only evidence keeps its original validation contract.
    if end.utcoffset() is None or source.cutoff_at.utcoffset() is None:
        return False
    try:
        received_from = end.astimezone(UTC) + SIP_DAILY_DELAY
        if (
            sip_daily_request_end(source.session, close_at=closed_at, checked_at=received_from)
            != end
        ):
            return False
    except (OverflowError, ValueError):
        return False
    # Each complete capture checks ascending receipts. The first page determines
    # whether the exact requested instant was already eligible for historical SIP.
    return received_from <= source.cutoff_at and all(
        capture.pages and capture.pages[0].response.received_at >= received_from
        for capture in source.captures
    )


def acquire_us_split_starter(
    *,
    listing_bytes: bytes,
    raw_day: SavedAlpacaSIPDay,
    credentials: AlpacaCredentials,
    transport: BaseTransport,
    clock: Callable[[], datetime],
    previous_session: date | None = None,
    wait: Callable[[float], None] = wait_for_read_retry,
    monotonic_clock: Callable[[], float] = monotonic,
) -> USSplitStarterSource | None:
    """Use native Paper calendar and explicitly split SIP pages; no full-year price backfill."""
    current = decode_current_listing_master(listing_bytes).get("US")
    if (
        current is None
        or current.source != ALPACA_ASSETS_SOURCE
        or not raw_day.day.bars
        or raw_day.day.unverified
    ):
        return None
    now = clock()
    if now.utcoffset() is None:
        raise ValueError("US split starter needs a timezone-aware clock")
    day = raw_day.day
    try:
        end_at = sip_daily_request_end(day.session, close_at=day.closed_at, checked_at=now)
    except SIPDailyRequestPending:
        return None
    windows = _read_calendar_windows(
        now=now, credentials=credentials, transport=transport, clock=clock
    )
    if not windows:
        return None
    readings = tuple(reading for reading, _ in windows)
    scope = _bound_scope(
        current,
        readings,
        clock(),
        session=day.session,
        closed_at=day.closed_at,
        expected=day.expected,
        scope_sha256=day.scope_sha256,
        day=day,
        previous_session=previous_session,
    )
    if scope is None:
        return None

    read, should_retry = paced_sip_bar_reader(
        credentials=credentials,
        transport=transport,
        clock=clock,
        wait=wait,
        monotonic_clock=monotonic_clock,
    )
    captures = []
    for batch, request_id in _requests(
        scope, sha256(listing_bytes).hexdigest(), raw_day.sha256, windows, end_at=end_at
    ):
        captured = capture_daily_bars(batch.query, request_id=request_id, transport=read)
        if not captured.complete and should_retry(captured):
            captured = capture_daily_bars(
                batch.query, request_id=request_id + "-retry", transport=read
            )
        if not captured.complete:
            return None
        captures.append(captured)
    cutoff = clock()
    if (
        plan_us_technical_scope(
            current,
            readings,
            cutoff=cutoff,
            closed_session_pin=True,
            previous_session=previous_session,
            expected_price_session=day.session,
        )
        != scope
    ):
        return None
    source = USSplitStarterSource(
        listing_bytes,
        raw_day.sha256,
        raw_day.day.session,
        cutoff,
        windows,
        tuple(captures),
        end_at=end_at,
    )
    return source if _timed_receipts_match(source, closed_at=day.closed_at) else None


def admit_us_split_starter(
    source: USSplitStarterSource, *, raw_day: SavedAlpacaSIPDay
) -> USTechnicalInput | None:
    """Producer: compare native read-back and full actual asset membership before publishing."""
    day = raw_day.day
    if source.raw_sha256 != raw_day.sha256 or source.session != day.session:
        return None
    return _admit_starter(
        source,
        raw_scope_sha256=day.scope_sha256,
        raw_closed_at=day.closed_at,
        raw_expected=day.expected,
        raw_unpriced_asset_ids=day.unpriced_asset_ids,
        day=day,
    )


def replay_us_split_starter(
    source: USSplitStarterSource,
    *,
    raw_scope_sha256: str,
    raw_closed_at: datetime,
    raw_expected: int,
    raw_unpriced_asset_ids: tuple[UUID, ...] | None,
) -> USTechnicalInput | None:
    """L2: consume one complete, producer-verified body; no native-price or latest-master GET."""
    if raw_unpriced_asset_ids is None:
        # A previously written split wire can be read for its write precondition, not price proof.
        return None
    return _admit_starter(
        source,
        raw_scope_sha256=raw_scope_sha256,
        raw_closed_at=raw_closed_at,
        raw_expected=raw_expected,
        raw_unpriced_asset_ids=raw_unpriced_asset_ids,
        day=None,
    )


def _admit_starter(
    source: USSplitStarterSource,
    *,
    raw_scope_sha256: str,
    raw_closed_at: datetime,
    raw_expected: int,
    raw_unpriced_asset_ids: tuple[UUID, ...],
    day: AlpacaSIPDay | None,
) -> USTechnicalInput | None:
    if not source.calendars or not _timed_receipts_match(source, closed_at=raw_closed_at):
        return None
    readings = []
    for reading, wire in source.calendars:
        response = wire.response
        native = AlpacaCalendarResponse(
            wire.url,
            response.status_code,
            response.received_at,
            response.body,
            response.status_code == 200,
        )

        def replay_wire(_: str, receipt: AlpacaCalendarResponse = native) -> AlpacaCalendarResponse:
            return receipt

        replay = read_paper_us_calendar(reading.start, reading.end, get_authorized=replay_wire)
        if replay.problem is not None or reading != replay:
            return None
        readings.append(replay)
    pin = source.listing_bytes
    listing = decode_current_listing_master(pin).get("US")
    # Recover the calendar's P independently of the fixed roster's actual receipt date.
    window = _verified_window(
        readings, cutoff=source.cutoff_at, expected_price_session=source.session
    )
    if window is None or (window[0].as_of, window[1][-1]) != (source.session, raw_closed_at):
        return None
    previous_session = (
        None
        if listing is not None and listing.slice.session == source.session
        else window[0].trading_dates[-2]
    )
    scope = _bound_scope(
        listing,
        tuple(readings),
        source.cutoff_at,
        session=source.session,
        closed_at=raw_closed_at,
        expected=raw_expected,
        scope_sha256=raw_scope_sha256,
        day=day,
        previous_session=previous_session,
    )
    if scope is None:
        return None
    raw_unpriced = {f"us:alpaca:{asset_id}" for asset_id in raw_unpriced_asset_ids}
    if len(raw_unpriced) != len(raw_unpriced_asset_ids) or not raw_unpriced < {
        target.instrument_id for target in scope.targets
    }:
        return None

    listing_sha = sha256(pin).hexdigest()
    expected = _requests(
        scope, listing_sha, source.raw_sha256, source.calendars, end_at=source.end_at
    )
    if any(
        request is None
        or capture is None
        or capture.query != request[0].query
        or capture.request_id not in (request[1], request[1] + "-retry")
        for request, capture in zip_longest(expected, source.captures)
    ):
        return None
    result = _admit_models(
        listing_bytes=pin,
        captured_listing_sha256=listing_sha,
        calendars=readings,
        captures=source.captures,
        cutoff=source.cutoff_at,
        closed_session_pin=True,
        previous_session=previous_session,
        expected_price_session=source.session,
        starter=True,
        # Adjusted returns cannot substitute for an unavailable same-session raw benchmark.
        collect_industry=not any(
            target.listing_key[1] in US_INDUSTRY_BENCHMARKS and target.instrument_id in raw_unpriced
            for target in scope.targets
        ),
    )
    if result is None:
        return None
    assert isinstance(result, USTechnicalInput)
    # The two series have distinct purposes. Do not erase split observations or
    # let them substitute for the same listing's unavailable raw close.
    return replace(
        result,
        rows=tuple(
            replace(row, technical=replace(row.technical, state="unavailable", price_ready=False))
            if row.target.instrument_id in raw_unpriced
            else row
            for row in result.rows
        ),
    )
