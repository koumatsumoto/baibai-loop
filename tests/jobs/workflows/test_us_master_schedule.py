from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from baibai_jobs.schedule import (
    MARKET_SCHEDULE_SCOPES,
    US_MASTER_SCHEDULED_FIRE_TIME,
    us_market_run_origin,
)


@pytest.mark.parametrize("delay", [timedelta(0), timedelta(minutes=10)])
@pytest.mark.parametrize(
    ("session", "et_hour"),
    [(date(2026, 7, 15), 9), (date(2026, 11, 23), 8), (date(2026, 11, 27), 8)],
)
def test_us_daily_pins_its_origin_to_the_shared_slot_across_dst(session, et_hour, delay):
    fire = datetime.combine(session, US_MASTER_SCHEDULED_FIRE_TIME)
    origin = us_market_run_origin(fire + delay, fire + timedelta(hours=8), scheduled=True)
    assert origin == fire
    assert origin.astimezone(ZoneInfo("Asia/Tokyo")).strftime("%H:%M") == "22:43"
    assert origin.astimezone(ZoneInfo("America/New_York")).strftime("%H:%M") == f"{et_hour:02}:43"


def test_manual_path_pins_original_clock_and_does_not_claim_later_day():
    created = datetime.fromisoformat("2026-11-28T04:50:00Z")  # Friday 23:50 ET.
    assert us_market_run_origin(created, created + timedelta(minutes=5), scheduled=False) == created
    with pytest.raises(ValueError, match="no longer for the current New York date"):
        us_market_run_origin(created, created + timedelta(minutes=15), scheduled=False)


def test_scheduled_creation_before_slot_cannot_take_that_slots_date():
    before = datetime.fromisoformat("2026-11-27T13:42:59Z")
    with pytest.raises(ValueError, match="no longer for the current New York date"):
        us_market_run_origin(before, before + timedelta(minutes=3), scheduled=True)


def test_no_naive_or_future_run_clock():
    created = datetime(2026, 11, 27, 13, 43, tzinfo=UTC)
    for invalid in (created.replace(tzinfo=None), created - timedelta(seconds=1)):
        with pytest.raises(ValueError, match=r"timezone-aware|in the future"):
            us_market_run_origin(created, invalid, scheduled=True)


def test_us_origin_does_not_add_a_jst_source_slot():
    assert "43 13 * * *" not in MARKET_SCHEDULE_SCOPES
