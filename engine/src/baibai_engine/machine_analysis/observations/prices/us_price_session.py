"""Latest completed US regular session, independently of the acquisition universe."""

from __future__ import annotations

from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

from baibai_engine.data_collection.providers.alpaca_calendar import (
    AlpacaCalendarReading,
    USRegularSession,
)

_NY = ZoneInfo("America/New_York")


def _calendar_received_by(calendar: AlpacaCalendarReading, instant: datetime) -> bool:
    received = calendar.received_at
    return (
        calendar.problem is None
        and received is not None
        and received.utcoffset() is not None
        and received <= instant
    )


def _last_close(calendar: AlpacaCalendarReading, instant: datetime) -> USRegularSession:
    day = instant.astimezone(_NY).date()
    if not calendar.start <= day <= calendar.end:
        raise ValueError("US Research requires verified cash calendar through its cutoff")
    completed = [item for item in calendar.sessions if item.close_at.astimezone(UTC) <= instant]
    if not completed:
        raise ValueError("US Research has no verified completed US price session")
    return max(completed, key=lambda item: item.trading_date)


def require_us_price_session(
    calendar: AlpacaCalendarReading,
    *,
    cutoff: datetime,
    checked_at: datetime,
    price_session: date,
    session_close_at: datetime,
    checked_calendar: AlpacaCalendarReading | None = None,
) -> None:
    """Verify the latest completed regular close without consulting any target list."""
    if any(instant.utcoffset() is None for instant in (cutoff, checked_at, session_close_at)):
        raise ValueError("US Research admission requires timezone-aware clocks")
    cutoff, checked_at = cutoff.astimezone(UTC), checked_at.astimezone(UTC)
    if cutoff > checked_at or not _calendar_received_by(calendar, cutoff):
        raise ValueError("US Research requires a verified calendar received by the cutoff")
    completed = _last_close(calendar, cutoff)
    # A later receipt may prove that the close still applies, not what the draft knew.
    if checked_calendar is not None and not _calendar_received_by(checked_calendar, checked_at):
        raise ValueError("US Research requires a verified calendar received by the check")
    latest_calendar = calendar if checked_calendar is None else checked_calendar
    # The next open session does not itself supersede the latest completed price.
    checked_close = _last_close(latest_calendar, checked_at)
    if (
        completed != checked_close
        or completed.trading_date != price_session
        or completed.close_at.astimezone(UTC) != session_close_at.astimezone(UTC)
    ):
        raise ValueError("US Research price session is not the latest verified completed session")
