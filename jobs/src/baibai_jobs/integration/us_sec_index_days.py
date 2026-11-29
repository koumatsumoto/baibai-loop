"""Discovery of explicitly catalogued closed SEC index dates for existing daily intake."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from baibai_engine.data_collection.providers.sec_daily_directory import (
    SecDailyDirectory,
    SecIndexQuarter,
)

_NY = ZoneInfo("America/New_York")
_FIRST_QUARTER = SecIndexQuarter(1994, 3)


@dataclass(frozen=True, slots=True)
class USSecIndexDays:
    expected_index_days: tuple[date, ...]
    unavailable_quarter: SecIndexQuarter | None = None


def _last_candidate_day(cutoff: datetime) -> date:
    if cutoff.utcoffset() is None:
        raise ValueError("SEC index planning needs a timezone-aware cutoff")
    return cutoff.astimezone(_NY).date() - timedelta(days=1)


def _ordinal(quarter: SecIndexQuarter) -> int:
    return quarter.year * 4 + quarter.quarter - 1


def _quarter(ordinal: int) -> SecIndexQuarter:
    year, offset = divmod(ordinal, 4)
    return SecIndexQuarter(year, offset + 1)


def sec_index_quarters(
    *, cutoff: datetime, scanned_through: date | None
) -> tuple[SecIndexQuarter, ...]:
    """A cold start uses one latest observed day; retries catch up after their cursor."""
    last = _last_candidate_day(cutoff)
    if scanned_through is not None and scanned_through >= last:
        return ()
    last_quarter = SecIndexQuarter.for_day(last)
    end = _ordinal(last_quarter)
    if scanned_through is None:
        # If this quarter has no eligible observed files yet, allow the previous quarter.
        return (
            (last_quarter,) if last_quarter == _FIRST_QUARTER else (last_quarter, _quarter(end - 1))
        )
    first_quarter = SecIndexQuarter.for_day(scanned_through + timedelta(days=1))
    return tuple(_quarter(key) for key in range(_ordinal(first_quarter), end + 1))


def select_sec_index_days(
    directories: Mapping[SecIndexQuarter, SecDailyDirectory],
    *,
    cutoff: datetime,
    scanned_through: date | None,
) -> USSecIndexDays:
    """Plan only observed older ET dates; do not jump over an unavailable quarter."""
    last = _last_candidate_day(cutoff)
    selected: list[date] = []
    for quarter in sec_index_quarters(cutoff=cutoff, scanned_through=scanned_through):
        observed = directories.get(quarter)
        if observed is None or (
            observed.quarter != quarter
            or observed.received_at.utcoffset() is None
            or observed.received_at > cutoff
        ):
            return USSecIndexDays(tuple(selected), unavailable_quarter=quarter)
        days = [
            day
            for day in observed.days
            if day <= last and (scanned_through is None or day > scanned_through)
        ]
        if scanned_through is None:
            if days:
                return USSecIndexDays((max(days),))
        else:
            selected.extend(days)
    return USSecIndexDays(tuple(selected))
