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
    active_us_listing_ids,
    decode_current_listing_market,
)
from baibai_engine.primitives.json import canonical_json
from baibai_jobs.acquisition.us_history_boundaries import HistoryBoundaries
from baibai_jobs.integration.us_daily_handoff import paced_sip_bar_reader
from baibai_jobs.integration.us_daily_plan import (
    USPriceTarget,
    USTechnicalScope,
    _verified_window,
    starter_history_first,
)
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
from baibai_jobs.integration.us_technical_input import (
    ReadUSSplitArchive,
    USTechnicalInput,
    _admit_models,
)

type CalendarWires = tuple[tuple[AlpacaCalendarReading, AlpacaHTTPReceipt], ...]


@dataclass(frozen=True, slots=True)
class USSplitStarterSource:
    listing_bytes: bytes
    raw_sha256: str
    session: date
    cutoff_at: datetime
    calendars: CalendarWires
    captures: tuple[BarsCapture, ...]
    raw_priced_symbols: tuple[str, ...]
    end_at: datetime | None = None


def _bound_scope(
    current: CurrentListingMarket | None,
    readings: tuple[AlpacaCalendarReading, ...],
    cutoff: datetime,
    *,
    session: date,
    closed_at: datetime,
) -> USTechnicalScope | None:
    if (
        cutoff.utcoffset() is None
        or current is None
        or current.source != ALPACA_ASSETS_SOURCE
        or current.received_at > cutoff
    ):
        return None
    window = _verified_window(readings, cutoff=cutoff, expected_price_session=session)
    if window is None:
        return None
    calendar, closes, confirmed_at, _ = window
    if calendar.as_of != session or closes[-1] != closed_at:
        return None
    # The current inventory chooses what to request. It is not evidence of who
    # could trade on the raw receipt's date, or when a ticker's history started.
    targets = tuple(
        USPriceTarget(key, instrument)
        for key, instrument in sorted(
            active_us_listing_ids(current).items(), key=lambda item: item[0][1]
        )
    )
    if not targets:
        return None
    return USTechnicalScope(
        current.slice.session,
        calendar,
        targets,
        {target.listing_key[1]: 0 for target in targets},
        closed_at,
        max(current.received_at, confirmed_at),
    )


def _usable_raw(day: AlpacaSIPDay, *, cutoff: datetime) -> bool:
    return (
        cutoff.utcoffset() is not None
        and day.closed_at <= cutoff
        and bool(day.bars)
        and all(row.received_at <= cutoff for row in (*day.bars, *day.zero_volume))
    )


def _raw_symbols_for_targets(
    day: AlpacaSIPDay, targets: tuple[USPriceTarget, ...]
) -> tuple[str, ...]:
    identities = {target.listing_key: target.instrument_id for target in targets}
    return tuple(
        sorted(
            row.symbol
            for row in day.bars
            if identities.get((row.mic, row.symbol)) == row.instrument_id
        )
    )


def _requests(
    scope: USTechnicalScope,
    listing_sha: str,
    raw_sha: str,
    windows: CalendarWires,
    *,
    end_at: datetime | None = None,
) -> Iterator[tuple[AlpacaSIPDailyBatch, str]]:
    # Two captures on the same NY date can have different delayed request bounds.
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
        return True  # A date-only query has no intraday bound to verify.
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
    wait: Callable[[float], None] = wait_for_read_retry,
    monotonic_clock: Callable[[], float] = monotonic,
) -> USSplitStarterSource | None:
    """Use native Paper calendar and explicitly split SIP pages; no full-year price backfill."""
    current = decode_current_listing_market(listing_bytes, "US")
    now = clock()
    if now.utcoffset() is None:
        raise ValueError("US split starter needs a timezone-aware clock")
    day = raw_day.day
    if (
        current is None
        or current.source != ALPACA_ASSETS_SOURCE
        or current.received_at > now
        or not _usable_raw(day, cutoff=now)
    ):
        return None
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
        _bound_scope(current, readings, cutoff, session=day.session, closed_at=day.closed_at)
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
        raw_priced_symbols=_raw_symbols_for_targets(day, scope.targets),
        end_at=end_at,
    )
    return source if _timed_receipts_match(source, closed_at=day.closed_at) else None


def admit_us_split_starter(
    source: USSplitStarterSource, *, raw_day: SavedAlpacaSIPDay
) -> USTechnicalInput | None:
    """Producer: bind positive raw observations to the exact current listings."""
    day = raw_day.day
    if (
        source.raw_sha256 != raw_day.sha256
        or source.session != day.session
        or not _usable_raw(day, cutoff=source.cutoff_at)
    ):
        return None
    return replay_us_split_starter(
        source,
        raw_closed_at=day.closed_at,
        raw_expected=day.expected,
        raw_day=day,
    )


def replay_us_split_starter(
    source: USSplitStarterSource,
    *,
    raw_closed_at: datetime,
    raw_expected: int,
    read_archive: ReadUSSplitArchive | None = None,
    raw_day: AlpacaSIPDay | None = None,
    history_boundaries: HistoryBoundaries | None = None,
) -> USTechnicalInput | None:
    """Use producer-checked raw marks without reconstructing an older master."""
    raw_priced = frozenset(source.raw_priced_symbols)
    if len(raw_priced) != len(source.raw_priced_symbols) or len(raw_priced) > raw_expected:
        return None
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
    listing_sha = sha256(pin).hexdigest()

    def request_scope(current: CurrentListingMarket | None) -> USTechnicalScope | None:
        scope = _bound_scope(
            current,
            tuple(readings),
            source.cutoff_at,
            session=source.session,
            closed_at=raw_closed_at,
        )
        if scope is None or (
            raw_day is not None
            and _raw_symbols_for_targets(raw_day, scope.targets) != source.raw_priced_symbols
        ):
            return None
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
        return scope

    result = _admit_models(
        listing_bytes=pin,
        captured_listing_sha256=listing_sha,
        calendars=readings,
        captures=source.captures,
        cutoff=source.cutoff_at,
        closed_session_pin=True,
        expected_price_session=source.session,
        starter=True,
        bind_starter_scope=request_scope,
        read_archive=read_archive,
        history_boundaries=history_boundaries,
        # Adjusted returns cannot substitute for an unavailable same-session raw benchmark.
        collect_industry=raw_priced.issuperset(US_INDUSTRY_BENCHMARKS),
    )
    if result is None:
        return None
    assert isinstance(result, USTechnicalInput)
    # The two series have distinct purposes. Do not erase split observations or
    # let them substitute for a listing's unavailable raw close. L3 reads its own quote.
    return replace(
        result,
        rows=tuple(
            replace(row, technical=replace(row.technical, state="unavailable", price_ready=False))
            if row.target.listing_key[1] not in raw_priced
            else row
            for row in result.rows
        ),
    )
