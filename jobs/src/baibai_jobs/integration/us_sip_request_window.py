"""Freeze a completed SIP daily request's wire end without moving its logical market date."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

SIP_DAILY_DELAY = timedelta(minutes=16)
_NY = ZoneInfo("America/New_York")
_ONE_DAY = timedelta(days=1)
_ONE_SECOND = timedelta(seconds=1)


class SIPDailyRequestPending(ValueError):
    """The verified regular close is not yet outside the delayed data window."""


def sip_daily_request_end(
    session: date, *, close_at: datetime, checked_at: datetime
) -> datetime | None:
    """Return a timed end, or None to use the legacy date-only end.

    Use one actual capture-start clock for a plan. The calendar's verified
    regular close, including a short session, is the earliest permitted end.
    """
    if (
        type(session) is not date
        or close_at.utcoffset() is None
        or checked_at.utcoffset() is None
        or close_at.astimezone(_NY).date() != session
    ):
        raise ValueError("SIP daily requests require a NY session date and matching aware clocks")
    close = close_at.astimezone(UTC)
    checked = checked_at.astimezone(UTC)
    next_midnight = datetime.combine(session + _ONE_DAY, time.min, tzinfo=_NY).astimezone(UTC)
    # A date-only end may extend to the end of the NY date; keep an explicit
    # end briefly after midnight until all of that date is outside the delay.
    if checked >= next_midnight + SIP_DAILY_DELAY:
        return None
    end = min(checked - SIP_DAILY_DELAY, next_midnight - _ONE_SECOND).replace(microsecond=0)
    if end < close:
        raise SIPDailyRequestPending("SIP daily bars are not ready after the verified close")
    return end
