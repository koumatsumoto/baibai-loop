"""Current US instrument and latest completed price-session validation."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

from baibai_engine.data_collection.providers.alpaca_calendar import (
    AlpacaCalendarReading,
    USRegularSession,
)
from baibai_engine.machine_analysis.observations.stocks.listing_master import ListingKey
from baibai_engine.machine_analysis.observations.stocks.listing_master_file import (
    ALPACA_ASSETS_SOURCE,
    CurrentListingMarket,
    active_us_listing_ids,
)

_NY = ZoneInfo("America/New_York")


@dataclass(frozen=True, slots=True)
class USResearchListingBasis:
    """An exact instrument-instance binding for new analysis, not order readiness."""

    listing_session_et: date
    instrument_id: str

    def __post_init__(self) -> None:
        if not self.instrument_id.strip():
            raise ValueError("US Research listing identity is empty")


def _calendar_received_by(calendar: AlpacaCalendarReading, instant: datetime) -> bool:
    received = calendar.received_at
    return (
        calendar.problem is None
        and received is not None
        and received.utcoffset() is not None
        and received <= instant
    )


def _sessions_at(
    calendar: AlpacaCalendarReading, instant: datetime
) -> tuple[date, USRegularSession]:
    day = instant.astimezone(_NY).date()
    if not calendar.start <= day <= calendar.end:
        raise ValueError("US Research requires verified cash calendar through its cutoff")
    dates = [item for item in calendar.sessions if item.trading_date <= day]
    completed = [item for item in dates if item.close_at.astimezone(UTC) <= instant]
    if not completed:
        raise ValueError("US Research has no verified completed US price session")
    return (
        max(item.trading_date for item in dates),
        max(completed, key=lambda item: item.trading_date),
    )


def require_us_price_session(
    calendar: AlpacaCalendarReading,
    *,
    cutoff: datetime,
    checked_at: datetime,
    price_session: date,
    session_close_at: datetime,
    checked_calendar: AlpacaCalendarReading | None = None,
) -> date:
    """Verify the latest completed regular close without consulting any target list."""
    if any(instant.utcoffset() is None for instant in (cutoff, checked_at, session_close_at)):
        raise ValueError("US Research admission requires timezone-aware clocks")
    cutoff, checked_at = cutoff.astimezone(UTC), checked_at.astimezone(UTC)
    if cutoff > checked_at or not _calendar_received_by(calendar, cutoff):
        raise ValueError("US Research requires a verified calendar received by the cutoff")
    listing_session, completed = _sessions_at(calendar, cutoff)
    # A later receipt may prove that the close still applies, not what the draft knew.
    if checked_calendar is not None and not _calendar_received_by(checked_calendar, checked_at):
        raise ValueError("US Research requires a verified calendar received by the check")
    latest_calendar = calendar if checked_calendar is None else checked_calendar
    # The next open session does not itself supersede the latest completed price.
    _, checked_close = _sessions_at(latest_calendar, checked_at)
    if (
        completed != checked_close
        or completed.trading_date != price_session
        or completed.close_at.astimezone(UTC) != session_close_at.astimezone(UTC)
    ):
        raise ValueError("US Research price session is not the latest verified completed session")
    return listing_session


def require_us_research_listing(
    current: CurrentListingMarket | None,
    calendar: AlpacaCalendarReading,
    *,
    key: ListingKey,
    cutoff: datetime,
    checked_at: datetime,
    price_session: date,
    session_close_at: datetime,
    checked_calendar: AlpacaCalendarReading | None = None,
) -> USResearchListingBasis:
    """Validate the price-session clock and look up today's exact report target separately."""
    listing_session = require_us_price_session(
        calendar,
        cutoff=cutoff,
        checked_at=checked_at,
        price_session=price_session,
        session_close_at=session_close_at,
        checked_calendar=checked_calendar,
    )
    if (
        current is None
        or current.source != ALPACA_ASSETS_SOURCE
        or current.received_at > checked_at
        or (instrument_id := active_us_listing_ids(current).get(key)) is None
    ):
        raise ValueError("US Research requires the current report target")
    return USResearchListingBasis(listing_session, instrument_id)
