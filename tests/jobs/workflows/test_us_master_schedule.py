from datetime import UTC, datetime, timedelta

import pytest

from baibai_jobs.schedule import MARKET_SCHEDULE_SCOPES, us_market_run_origin


@pytest.mark.parametrize(
    "created_at",
    ["2026-12-11T06:49:04Z", "2026-12-15T10:59:18Z", "2026-12-16T06:47:50Z"],
)
def test_newly_created_run_does_not_infer_a_missed_cron_slot(created_at):
    created = datetime.fromisoformat(created_at)
    assert us_market_run_origin(created, created + timedelta(seconds=22)) == created


def test_original_clock_does_not_change_on_ny_rollover():
    created = datetime.fromisoformat("2026-11-28T04:50:00Z")  # Friday 23:50 ET.
    assert us_market_run_origin(created, created + timedelta(minutes=5)) == created
    later = created + timedelta(minutes=15)
    with pytest.raises(ValueError, match="no longer for the current New York date"):
        us_market_run_origin(created, later)
    assert us_market_run_origin(created, later, allow_next_ny_day=True) == created
    with pytest.raises(ValueError, match="no longer for the current New York date"):
        us_market_run_origin(created, later + timedelta(days=1), allow_next_ny_day=True)


def test_no_naive_or_future_run_clock():
    created = datetime(2026, 11, 27, 13, 43, tzinfo=UTC)
    for invalid in (created.replace(tzinfo=None), created - timedelta(seconds=1)):
        with pytest.raises(ValueError, match=r"timezone-aware|in the future"):
            us_market_run_origin(created, invalid)


def test_us_origin_does_not_add_a_jst_source_slot():
    assert "43 21 * * *" not in MARKET_SCHEDULE_SCOPES
