from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from baibai_jobs.integration.us_sip_request_window import (
    SIP_DAILY_DELAY,
    SIPDailyRequestPending,
    sip_daily_request_end,
)

_NY = ZoneInfo("America/New_York")
_JST = ZoneInfo("Asia/Tokyo")
_WINTER = date(2026, 11, 30)
_WINTER_CLOSE = datetime(2026, 11, 30, 21, tzinfo=UTC)


@pytest.mark.parametrize(
    ("session", "close"),
    [
        (date(2026, 7, 13), datetime(2026, 7, 13, 20, tzinfo=UTC)),
        (_WINTER, _WINTER_CLOSE),
        (date(2026, 11, 27), datetime(2026, 11, 27, 18, tzinfo=UTC)),
    ],
    ids=["summer-regular-close", "winter-regular-close", "shortened-session-close"],
)
def test_waits_through_the_delay_measured_from_each_verified_close(session, close):
    ready_at = close + timedelta(minutes=16)
    for checked in (close - timedelta(seconds=1), close, ready_at - timedelta(microseconds=1)):
        with pytest.raises(SIPDailyRequestPending, match="not ready"):
            sip_daily_request_end(session, close_at=close, checked_at=checked)
    assert sip_daily_request_end(session, close_at=close, checked_at=ready_at) == close
    assert sip_daily_request_end(
        session,
        close_at=close,
        checked_at=ready_at + timedelta(seconds=1),
    ) == close + timedelta(seconds=1)


@pytest.mark.parametrize(
    ("checked", "explicit_end"),
    [
        (
            datetime(2026, 12, 1, 1, 16, tzinfo=UTC),
            datetime(2026, 12, 1, 1, tzinfo=UTC),
        ),
        (
            datetime(2026, 12, 1, 1, 16, 0, 999999, tzinfo=UTC),
            datetime(2026, 12, 1, 1, tzinfo=UTC),
        ),
        (
            datetime(2026, 12, 1, 4, 59, 59, tzinfo=UTC),
            datetime(2026, 12, 1, 4, 43, 59, tzinfo=UTC),
        ),
        (
            datetime(2026, 12, 1, 5, tzinfo=UTC),
            datetime(2026, 12, 1, 4, 44, tzinfo=UTC),
        ),
        (
            datetime(2026, 12, 1, 5, 15, 59, 999999, tzinfo=UTC),
            datetime(2026, 12, 1, 4, 59, 59, tzinfo=UTC),
        ),
    ],
    ids=[
        "explicit-20-NY",
        "frozen-wire-second",
        "before-NY-midnight",
        "at-NY-midnight",
        "last-delayed-instant",
    ],
)
def test_timed_end_stays_on_the_target_ny_date_and_outside_the_delay(checked, explicit_end):
    end = sip_daily_request_end(_WINTER, close_at=_WINTER_CLOSE, checked_at=checked)
    assert end == explicit_end
    assert end.astimezone(_NY).date() == _WINTER
    assert _WINTER_CLOSE <= end <= checked - SIP_DAILY_DELAY


@pytest.mark.parametrize(
    ("session", "close", "checked"),
    [
        (
            date(2026, 11, 27),
            datetime(2026, 11, 27, 18, tzinfo=UTC),
            datetime(2026, 11, 30, 21, tzinfo=UTC),
        ),
        (
            date(2026, 7, 13),
            datetime(2026, 7, 13, 20, tzinfo=UTC),
            datetime(2026, 7, 14, 4, 16, tzinfo=UTC),
        ),
        (_WINTER, _WINTER_CLOSE, datetime(2026, 12, 1, 5, 16, tzinfo=UTC)),
        (_WINTER, _WINTER_CLOSE, datetime(2026, 12, 1, 20, tzinfo=UTC)),
    ],
    ids=["older-short-session", "summer-boundary", "winter-boundary", "later-past-session"],
)
def test_keeps_date_only_for_ready_past_market_dates(session, close, checked):
    assert sip_daily_request_end(session, close_at=close, checked_at=checked) is None


def test_one_explicit_clock_is_repeatable_across_callers_and_timezones():
    checked = datetime(2026, 12, 1, 2, 3, 4, tzinfo=UTC)
    expected = datetime(2026, 12, 1, 1, 47, 4, tzinfo=UTC)
    for reading in (checked, checked.astimezone(_NY), checked.astimezone(_JST), checked):
        assert (
            sip_daily_request_end(
                _WINTER, close_at=_WINTER_CLOSE.astimezone(_NY), checked_at=reading
            )
            == expected
        )


@pytest.mark.parametrize("bad_clock", ["naive-close", "naive-check", "wrong-ny-close"])
def test_rejects_unverified_or_mismatched_clock_inputs(bad_clock):
    close, checked = _WINTER_CLOSE, datetime(2026, 12, 1, 1, 16, tzinfo=UTC)
    if bad_clock == "naive-close":
        close = close.replace(tzinfo=None)
    elif bad_clock == "naive-check":
        checked = checked.replace(tzinfo=None)
    else:
        close = close - timedelta(days=1)
    with pytest.raises(ValueError, match="matching aware clocks") as error:
        sip_daily_request_end(_WINTER, close_at=close, checked_at=checked)
    assert not isinstance(error.value, SIPDailyRequestPending)
