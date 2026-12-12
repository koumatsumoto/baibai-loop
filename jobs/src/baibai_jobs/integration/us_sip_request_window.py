"""Freeze a completed SIP daily request's wire end without moving its logical market date."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

SIP_DAILY_DELAY = timedelta(minutes=16)
_NY = ZoneInfo("America/New_York")


class SIPDailyRequestPending(ValueError):
    """The verified regular close is not yet outside the delayed data window."""


def sip_daily_request_end(
    session: date, *, close_at: datetime, checked_at: datetime
) -> datetime | None:
    """Return the latest permitted second, or None for a complete NY date.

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
    end = (checked_at.astimezone(UTC) - SIP_DAILY_DELAY).replace(microsecond=0)
    # A date-only request includes the whole NY day, even just after midnight.
    if end.astimezone(_NY).date() > session:
        return None
    if end < close_at.astimezone(UTC):
        raise SIPDailyRequestPending("SIP daily bars are not ready after the verified close")
    return end
