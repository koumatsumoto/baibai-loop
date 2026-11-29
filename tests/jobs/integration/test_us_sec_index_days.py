"""The existing filing intake gets observed SEC dates, never inferred holidays."""

from datetime import UTC, date, datetime, timedelta

import pytest

from baibai_engine.data_collection.providers.sec_daily_directory import (
    SecDailyDirectory,
    SecIndexQuarter,
)
from baibai_jobs.integration.us_sec_index_days import (
    USSecIndexDays,
    sec_index_quarters,
    select_sec_index_days,
)
from baibai_jobs.integration.us_sec_intake_plan import plan_us_sec_intake

_Q3, _Q4 = SecIndexQuarter(2026, 3), SecIndexQuarter(2026, 4)
_SEP29, _SEP30 = date(2026, 9, 29), date(2026, 9, 30)
_OCT1, _OCT2 = date(2026, 10, 1), date(2026, 10, 2)
_EARLY = datetime(2026, 10, 1, 0, 30, tzinfo=UTC)  # still September 30 in NY
_NEXT = datetime(2026, 10, 2, 16, tzinfo=UTC)


def _directory(quarter, received, *days):
    return SecDailyDirectory(quarter, received, "receipt", "a" * 64, days)


def test_cold_start_takes_only_latest_observed_closed_date_at_et_quarter_boundary():
    a = _directory(_Q3, _EARLY, _SEP29, _SEP30)
    b = _directory(_Q4, _NEXT, _OCT1, _OCT2)
    assert sec_index_quarters(cutoff=_EARLY, scanned_through=None)[0] == _Q3
    assert select_sec_index_days(
        {_Q3: a, _Q4: b},
        cutoff=_EARLY,
        scanned_through=None,
    ) == USSecIndexDays((_SEP29,))
    assert select_sec_index_days(
        {_Q3: a, _Q4: b},
        cutoff=_NEXT,
        scanned_through=None,
    ) == USSecIndexDays((_OCT1,))


def test_verified_empty_earlier_than_close_allows_previous_quarter_but_missing_does_not():
    a = _directory(_Q3, _EARLY, _SEP29, _SEP30)
    b = _directory(_Q4, _NEXT, _OCT2)
    assert select_sec_index_days(
        {_Q3: a, _Q4: b},
        cutoff=_NEXT,
        scanned_through=None,
    ) == USSecIndexDays((_SEP30,))
    assert select_sec_index_days({_Q3: a}, cutoff=_NEXT, scanned_through=None) == USSecIndexDays(
        (),
        unavailable_quarter=_Q4,
    )


def test_resuming_gets_all_observed_newer_days_and_does_not_jump_unavailable_quarters():
    a = _directory(_Q3, _EARLY, _SEP29, _SEP30)
    b = _directory(_Q4, _NEXT, _OCT1)
    assert sec_index_quarters(cutoff=_NEXT, scanned_through=_SEP29) == (_Q3, _Q4)
    assert select_sec_index_days(
        {_Q3: a, _Q4: b},
        cutoff=_NEXT,
        scanned_through=_SEP29,
    ) == USSecIndexDays((_SEP30, _OCT1))
    assert select_sec_index_days(
        {_Q4: b},
        cutoff=_NEXT,
        scanned_through=_SEP29,
    ) == USSecIndexDays((), unavailable_quarter=_Q3)
    assert select_sec_index_days(
        {_Q3: a},
        cutoff=_NEXT,
        scanned_through=_SEP29,
    ) == USSecIndexDays((_SEP30,), unavailable_quarter=_Q4)
    assert select_sec_index_days(
        {_Q4: b},
        cutoff=_NEXT,
        scanned_through=_OCT1,
    ) == USSecIndexDays(())


def test_future_directory_never_certifies_a_day_even_if_the_filename_is_old():
    too_late = _directory(_Q4, _NEXT + timedelta(seconds=1), _OCT1)
    assert select_sec_index_days(
        {_Q4: too_late},
        cutoff=_NEXT,
        scanned_through=_SEP30,
    ) == USSecIndexDays((), unavailable_quarter=_Q4)


def test_observed_availability_is_not_day_success_until_native_index_is_admitted():
    ready = select_sec_index_days(
        {
            _Q3: _directory(_Q3, _EARLY, _SEP29, _SEP30),
            _Q4: _directory(_Q4, _NEXT, _OCT1),
        },
        cutoff=_NEXT,
        scanned_through=_SEP29,
    )
    indexes = {_SEP30: None, _OCT1: (("0000000123", "0000000123-26-000001"),)}
    result = plan_us_sec_intake(
        scanned_through=_SEP29,
        filings_by_index_day={day: indexes[day] for day in ready.expected_index_days},
        usable_ciks={"0000000123"},
        completed=set(),
        previous_pending=(),
        max_filings=1,
    )
    assert result.scanned_through == _SEP29
    assert not result.requested


def test_naive_cutoff_cannot_imply_an_exchange_or_machine_timezone():
    with pytest.raises(ValueError, match="timezone-aware"):
        sec_index_quarters(cutoff=_NEXT.replace(tzinfo=None), scanned_through=None)
