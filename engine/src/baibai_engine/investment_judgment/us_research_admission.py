"""Current US Research eligibility from one listing pin and a verified NY calendar."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime
from logging import getLogger
from typing import Annotated
from zoneinfo import ZoneInfo

from pydantic import Field

from baibai_engine.data_collection.providers.alpaca_calendar import (
    AlpacaCalendarReading,
    USRegularSession,
)
from baibai_engine.machine_analysis.observations.stocks.alpaca_listing_input import (
    alpaca_research_ids_for_close,
)
from baibai_engine.machine_analysis.observations.stocks.listing_master import ListingKey
from baibai_engine.machine_analysis.observations.stocks.listing_master_file import (
    CurrentListingMarket,
)

_NY = ZoneInfo("America/New_York")
_LOG = getLogger(__name__)


@dataclass(frozen=True, slots=True)
class USResearchListingBasis:
    """An exact instrument-instance binding for new analysis, not order readiness."""

    listing_session_et: date
    instrument_id: str
    # A retained roster has its own date; keep the admission session for rechecks.
    admission_session_et: Annotated[date | None, Field(exclude_if=lambda d: d is None)] = None

    @property
    def admitted_session(self) -> date:
        return self.admission_session_et or self.listing_session_et

    def permits_recheck(
        self, current: USResearchListingBasis, *, allow_retained_roster: bool
    ) -> bool:
        if self.instrument_id != current.instrument_id:
            return False
        if allow_retained_roster:
            return (
                self.listing_session_et <= current.listing_session_et
                and self.admitted_session <= current.admitted_session
            )
        # A newly received roster can confirm the retained one within the signed session.
        return self == current or (
            self.admission_session_et is not None
            and current.admission_session_et is None
            and self.admitted_session == current.admitted_session
        )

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


def require_us_research_listing(
    current: CurrentListingMarket | None,
    calendar: AlpacaCalendarReading,
    *,
    key: ListingKey,
    cutoff: datetime,
    checked_at: datetime,
    price_session: date,
    session_close_at: datetime,
    allow_previous_roster: bool,
    checked_calendar: AlpacaCalendarReading | None = None,
) -> USResearchListingBasis:
    """Do not bind old prices to a relisted/reused/venue-transferred security."""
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
    checked_session, checked_close = _sessions_at(latest_calendar, checked_at)
    if (
        completed != checked_close
        or (listing_session != checked_session and not allow_previous_roster)
        or completed.trading_date != price_session
        or completed.close_at.astimezone(UTC) != session_close_at.astimezone(UTC)
    ):
        raise ValueError("US Research price session is not the latest verified completed session")
    prior = (
        calendar.previous_session_date(completed)
        if allow_previous_roster and current is not None and current.slice.session < price_session
        else None
    )
    identities = alpaca_research_ids_for_close(
        current,
        require_today_roster=listing_session == cutoff.astimezone(_NY).date()
        and not allow_previous_roster,
        price_session=price_session,
        price_close_at=completed.close_at,
        cutoff=cutoff,
        previous_session=prior,
    )
    instrument_id = next((identity for candidate, identity in identities if candidate == key), None)
    if instrument_id is None:
        raise ValueError(
            "US Research requires the exact current Alpaca identity at the price close"
        )
    if current is not None and current.slice.session < listing_session:
        _LOG.warning(
            "US listing master received %s is eligible for price session %s "
            "(master date %s; target %s)",
            current.received_at.isoformat(),
            price_session,
            current.slice.session,
            listing_session,
        )
        return USResearchListingBasis(
            current.slice.session, instrument_id, admission_session_et=listing_session
        )
    return USResearchListingBasis(listing_session, instrument_id)
