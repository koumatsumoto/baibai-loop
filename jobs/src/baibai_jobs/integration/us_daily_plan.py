"""Plan Alpaca daily inputs from an explicitly selected current US listing scope."""

from __future__ import annotations

from bisect import bisect_left
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from baibai_engine.data_collection.providers.alpaca_calendar import (
    CALENDAR_WINDOW_MAX_DAYS,
    AlpacaCalendarReading,
    USRegularSession,
)
from baibai_engine.data_collection.providers.nasdaq_symbols import US_PRIMARY_VENUES
from baibai_engine.machine_analysis.observations.prices.price_observation import (
    PriceCalendar,
    price_calendar,
)
from baibai_engine.machine_analysis.observations.prices.us_sip_coverage import (
    AlpacaSIPDailyBatch,
    plan_alpaca_sip_daily_batches,
)
from baibai_engine.machine_analysis.observations.stocks.alpaca_listing_input import (
    alpaca_research_ids_for_close,
    matches_alpaca_preclose_listing,
)
from baibai_engine.machine_analysis.observations.stocks.listing_master import ListingKey
from baibai_engine.machine_analysis.observations.stocks.listing_master_file import (
    ALPACA_ASSETS_SOURCE,
    CurrentListingMarket,
    active_us_listing_ids,
    read_bound_rakuten_scope,
)
from baibai_engine.machine_analysis.observations.stocks.us_universe import (
    cover_current_rakuten_catalog_targets,
)

TECHNICAL_WINDOW_SESSIONS = 253
TECHNICAL_STARTER_SESSIONS = 21
TECHNICAL_CALENDAR_CHUNKS = 16
TECHNICAL_TRIAL_REQUEST_PREFIX = "us-technical-trial-"
TECHNICAL_CLOSED_REQUEST_PREFIX = "us-technical-closed-"
_NY = ZoneInfo("America/New_York")
_ONE_DAY = timedelta(days=1)

type USTechnicalSampleKey = tuple[str, UUID]


def parse_technical_sample(values: list[str] | None) -> USTechnicalSampleKey | None:
    if values is None:
        return None
    if len(values) != 1:
        raise ValueError("choose exactly one technical sample")
    (value,) = values
    mic, _, raw_id = value.partition("=")
    message = "technical sample requires MIC=canonical Alpaca UUID"
    try:
        asset_id = UUID(raw_id)
    except ValueError as error:
        raise ValueError(message) from error
    if mic not in US_PRIMARY_VENUES or str(asset_id) != raw_id:
        raise ValueError(message)
    return mic, asset_id


def technical_sample_text(sample: USTechnicalSampleKey) -> str:
    mic, asset_id = sample
    return f"{mic}={asset_id}"


@dataclass(frozen=True, slots=True)
class USPriceTarget:
    listing_key: ListingKey
    instrument_id: str


@dataclass(frozen=True, slots=True)
class USDailyPricePlan:
    listing_session: date
    price_session: date
    targets: tuple[USPriceTarget, ...]
    batches: tuple[AlpacaSIPDailyBatch, ...]


def has_us_price_scope(current: CurrentListingMarket | None) -> bool:
    """Choose a recognized pin before calendar lookup, not price or order eligibility."""
    return current is not None and (
        current.source == ALPACA_ASSETS_SOURCE or current.rakuten is not None
    )


def plan_current_us_daily_prices(
    current: CurrentListingMarket | None,
    *,
    today_open: bool,
    price_session: date,
    cutoff: datetime,
    adjustment: Literal["raw", "split"],
    price_close_at: datetime | None = None,
    closed_session_pin: bool = False,
    previous_session: date | None = None,
) -> USDailyPricePlan | None:
    """Use today's scope on an open NY day, even before its close.

    Use the explicitly supplied pin's source, not an automatic provider fallback.
    A weekend does not create a retroactive listing, broker decision or price.
    """
    if (closed_session_pin or previous_session is not None) and (
        current is None or current.source != ALPACA_ASSETS_SOURCE
    ):
        return None
    if current is not None and current.source == ALPACA_ASSETS_SOURCE:
        return plan_current_alpaca_research_prices(
            current,
            today_open=today_open,
            price_session=price_session,
            cutoff=cutoff,
            adjustment=adjustment,
            price_close_at=price_close_at,
            closed_session_pin=closed_session_pin,
            previous_session=previous_session,
        )
    if cutoff.utcoffset() is None:
        raise ValueError("US daily price plan requires a timezone")
    today = cutoff.astimezone(_NY).date()
    if type(price_session) is not date or price_session > today:
        raise ValueError("price session cannot follow the current NY date")
    scope = read_bound_rakuten_scope(
        current, session=today if today_open else price_session, cutoff=cutoff
    )
    if scope is None or current is None:
        return None

    listed = {row.key: row for row in current.slice.rows}
    targets = {row.listing_key: row for row in scope.rows if row.state == "catalog_target"}
    coverage = cover_current_rakuten_catalog_targets(
        ((key, row.broker_symbol) for key, row in targets.items()),
        listings=listed.values(),
    )
    price_targets: list[USPriceTarget] = []
    for row in coverage:
        if row.state != "eligible" or row.venue is None or row.alpaca_symbol is None:
            continue
        key = (row.venue, row.alpaca_symbol)
        listing = listed[key]
        if (
            listing.identity_since is None
            or listing.identity_since > price_session
            or (listing.effective_session is not None and listing.effective_session > price_session)
        ):
            continue
        price_targets.append(USPriceTarget(key, targets[key].instrument_id))
    return _daily_plan(scope.effective_session, price_session, price_targets, adjustment)


def plan_current_alpaca_research_prices(
    current: CurrentListingMarket | None,
    *,
    today_open: bool,
    price_session: date,
    cutoff: datetime,
    adjustment: Literal["raw", "split"],
    price_close_at: datetime | None = None,
    closed_session_pin: bool = False,
    previous_session: date | None = None,
) -> USDailyPricePlan | None:
    """Plan explicit current research coverage without making broker-order claims."""
    identities = alpaca_research_ids_for_close(
        current,
        require_today_roster=today_open and not closed_session_pin,
        price_session=price_session,
        price_close_at=price_close_at,
        cutoff=cutoff,
        previous_session=previous_session,
    )
    if current is None or not identities:
        return None
    if (
        closed_session_pin
        and previous_session is None
        and (
            price_close_at is None
            or not matches_alpaca_preclose_listing(
                current, session=price_session, close_at=price_close_at
            )
        )
    ):
        return None
    targets = [USPriceTarget(key, instrument_id) for key, instrument_id in identities]
    return _daily_plan(current.slice.session, price_session, targets, adjustment)


def plan_alpaca_current_roster_backfill(
    current: CurrentListingMarket, *, price_session: date, closed_at: datetime
) -> USDailyPricePlan | None:
    """Request exact past SIP symbols from an Alpaca snapshot observed after that close."""
    if (
        current.source != ALPACA_ASSETS_SOURCE
        or closed_at.utcoffset() is None
        or closed_at.astimezone(_NY).date() != price_session
        or current.received_at <= closed_at
        or current.slice.session != current.received_at.astimezone(_NY).date()
        or any(row.identity_observed_at != current.received_at for row in current.slice.rows)
    ):
        return None
    targets = [
        USPriceTarget(key, identity) for key, identity in active_us_listing_ids(current).items()
    ]
    return _daily_plan(current.slice.session, price_session, targets, "raw")


def _daily_plan(
    listing_session: date,
    price_session: date,
    targets: list[USPriceTarget],
    adjustment: Literal["raw", "split"],
) -> USDailyPricePlan | None:
    if not targets:
        return None
    ordered = tuple(sorted(targets, key=lambda target: target.listing_key[1]))
    return USDailyPricePlan(
        listing_session,
        price_session,
        ordered,
        plan_alpaca_sip_daily_batches(
            (target.listing_key for target in ordered),
            session_dates=(price_session,),
            adjustment=adjustment,
        ),
    )


def _verified_window(
    readings: Iterable[AlpacaCalendarReading],
    *,
    cutoff: datetime,
    expected_price_session: date | None = None,
) -> tuple[PriceCalendar, tuple[datetime, ...], datetime, bool] | None:
    today = cutoff.astimezone(_NY).date()
    known: dict[date, USRegularSession | None] = {}
    confirmed_at: datetime | None = None
    for reading in readings:
        stamp = reading.received_at
        length = (reading.end - reading.start).days + 1
        if (
            reading.problem is not None
            or stamp is None
            or stamp.utcoffset() is None
            or stamp > cutoff
            or not 1 <= length <= CALENDAR_WINDOW_MAX_DAYS
        ):
            return None
        confirmed_at = stamp if confirmed_at is None else max(confirmed_at, stamp)
        active = {row.trading_date: row for row in reading.sessions}
        for index in range(length):
            day = reading.start + index * _ONE_DAY
            row = active.get(day)
            if day in known and known[day] != row:
                return None
            known[day] = row
    if confirmed_at is None or today not in known:
        return None
    if expected_price_session is not None:
        expected = known.get(expected_price_session)
        if expected is None or expected.close_at > cutoff:
            return None
    # Walk civil days, not just provider's open dates, so missing calendar pages
    # can never silently shorten the momentum/path windows.
    sessions: list[USRegularSession] = []
    day = today if expected_price_session is None else expected_price_session
    while len(sessions) < TECHNICAL_WINDOW_SESSIONS:
        if day not in known:
            return None
        row = known[day]
        if row is not None and row.close_at <= cutoff:
            sessions.append(row)
        day -= _ONE_DAY
    start, latest = sessions[-1].trading_date, sessions[0]
    calendar = price_calendar(
        {day: row is not None for day, row in known.items() if start <= day <= latest.trading_date},
        as_of=latest.trading_date,
    )
    closes = tuple(row.close_at for row in reversed(sessions))
    return calendar, closes, max(confirmed_at, latest.close_at), known[today] is not None


@dataclass(frozen=True, slots=True)
class USTechnicalScope:
    listing_session: date
    calendar: PriceCalendar
    targets: tuple[USPriceTarget, ...]
    first: Mapping[str, int]
    closed_at: datetime
    not_before: datetime


def starter_history_first(scope: USTechnicalScope) -> dict[str, int]:
    """Bound vendor price acquisition without replacing an asset's actual identity date."""
    floor = max(0, len(scope.calendar.trading_dates) - TECHNICAL_STARTER_SESSIONS)
    return {symbol: max(index, floor) for symbol, index in scope.first.items()}


def plan_us_technical_scope(
    current: CurrentListingMarket | None,
    calendars: Iterable[AlpacaCalendarReading],
    *,
    cutoff: datetime,
    sample: USTechnicalSampleKey | None = None,
    closed_session_pin: bool = False,
    previous_session: date | None = None,
    expected_price_session: date | None = None,
) -> USTechnicalScope | None:
    """Keep the ordinary scope unless using the exact previous finished session's pin."""
    if closed_session_pin and sample is not None:
        raise ValueError("closed-session technical scope cannot be used for a trial")
    if cutoff.utcoffset() is None:
        raise ValueError("US technical cutoff requires a timezone")
    window = _verified_window(
        calendars, cutoff=cutoff, expected_price_session=expected_price_session
    )
    if current is None or window is None:
        return None
    calendar, closes, start_clock, today_open = window
    if previous_session is not None and calendar.trading_dates[-2] != previous_session:
        return None
    plan = plan_current_us_daily_prices(
        current,
        today_open=today_open,
        price_session=calendar.as_of,
        price_close_at=closes[-1],
        cutoff=cutoff,
        adjustment="split",
        closed_session_pin=closed_session_pin,
        previous_session=previous_session,
    )
    if plan is None:
        return None
    targets = plan.targets
    if sample is not None:
        if current.source != ALPACA_ASSETS_SOURCE:
            return None
        mic, asset_id = sample
        targets = tuple(
            target
            for target in targets
            if target.listing_key[0] == mic and target.instrument_id == f"us:alpaca:{asset_id}"
        )
        if len(targets) != 1:
            return None
    native = {row.key: row for row in current.slice.rows}
    first: dict[str, int] = {}
    for target in targets:
        row = native[target.listing_key]
        # The earliest usable bar belongs to the exact current key, not just
        # this ticker. A first observation after a short close starts later.
        if current.source == ALPACA_ASSETS_SOURCE:
            observed_at = row.identity_observed_at
            assert observed_at is not None  # The price plan already qualified the row.
            start = bisect_left(closes, observed_at)
        else:
            floor = row.identity_since
            assert floor is not None
            if row.effective_session is not None:
                floor = max(floor, row.effective_session)
            start = bisect_left(calendar.trading_dates, floor)
        first[target.listing_key[1]] = start
    broker_clocks = current.rakuten.clocks if current.rakuten is not None else ()
    return USTechnicalScope(
        plan.listing_session,
        calendar,
        targets,
        first,
        closes[-1],
        max(start_clock, current.received_at, *broker_clocks),
    )
