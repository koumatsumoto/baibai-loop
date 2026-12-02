"""Plan bounded historical SIP reads for a frozen current daily-eligible US roster."""

from __future__ import annotations

from calendar import monthrange
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import date, datetime
from itertools import pairwise
from typing import Literal
from zoneinfo import ZoneInfo

from baibai_engine.data_collection.providers.alpaca import MAX_PAGES, MAX_SYMBOLS
from baibai_engine.data_collection.providers.alpaca_calendar import (
    AlpacaCalendarReading,
    USRegularSession,
)
from baibai_engine.machine_analysis.observations.prices.us_sip_coverage import (
    AlpacaSIPDailyBatch,
    plan_alpaca_sip_daily_batches,
)
from baibai_jobs.integration.us_history_scope import USHistoryRoster, is_completed_history_date

US_HISTORY_PAGE_LIMIT = 400  # PAGE_LIMIT=10,000 would not respect the HTTP byte bound.
_NY = ZoneInfo("America/New_York")


def history_calendar_windows(
    year: int, *, through: date | None = None
) -> tuple[tuple[date, date], ...]:
    """Request exact disjoint civil months within Paper Calendar's 31-day limit."""
    if type(year) is not int or not 2016 <= year <= 9999:
        raise ValueError("historical SIP requires a calendar year since 2016")
    if through is not None and (type(through) is not date or through.year != year):
        raise ValueError("historical SIP through date must belong to its requested year")
    end = through or date(year, 12, 31)
    return tuple(
        (date(year, month, 1), min(end, date(year, month, monthrange(year, month)[1])))
        for month in range(1, end.month + 1)
    )


def _history_halves(through: date | None) -> tuple[bool, ...]:
    return (True,) if through is not None and through.month <= 6 else (True, False)


def history_shard_count(eligible_symbols: int, *, through: date | None) -> int:
    """One shard per symbol group in each requested half."""
    groups = (eligible_symbols + MAX_SYMBOLS - 1) // MAX_SYMBOLS
    return groups * len(_history_halves(through))


def _dense_pages(batch: AlpacaSIPDailyBatch) -> int:
    positions = len(batch.query.symbols) * len(batch.session_dates)
    return (positions + batch.query.page_limit - 1) // batch.query.page_limit


@dataclass(frozen=True, slots=True)
class USHistoryPlan:
    year: int
    adjustment: Literal["raw", "split"]
    roster: USHistoryRoster
    sessions: tuple[USRegularSession, ...]
    batches: tuple[AlpacaSIPDailyBatch, ...]
    through: date | None = None  # An explicitly bounded window, not a completed year.

    @property
    def expected_count(self) -> int:
        """Count queried positions, not evidence a symbol was listed on every date."""
        return len(self.roster.targets) * len(self.sessions)

    @property
    def dense_page_count(self) -> int:
        """Estimate for all positions returned in packed pages; not a request cap."""
        return sum(map(_dense_pages, self.batches))


def _verified_sessions(
    windows: tuple[tuple[date, date], ...],
    calendars: Iterable[AlpacaCalendarReading],
    *,
    cutoff: datetime,
) -> tuple[USRegularSession, ...]:
    verified: dict[tuple[date, date], tuple[USRegularSession, ...]] = {}
    for reading in calendars:
        window = (reading.start, reading.end)
        stamp = reading.received_at
        if (
            window not in windows
            or window in verified
            or reading.problem is not None
            or stamp is None
            or stamp.utcoffset() is None
            or stamp > cutoff
            or any(
                not reading.start <= session.trading_date <= reading.end
                or session.close_at.utcoffset() is None
                or session.close_at.astimezone(_NY).date() != session.trading_date
                or session.close_at > cutoff
                for session in reading.sessions
            )
        ):
            raise ValueError("historical SIP calendar does not prove a fixed month")
        verified[window] = reading.sessions
    if len(verified) != len(windows):
        raise ValueError("historical SIP requires all planned calendar months")
    sessions = tuple(session for window in windows for session in verified[window])
    if any(a.trading_date >= b.trading_date for a, b in pairwise(sessions)):
        raise ValueError("historical SIP calendar sessions are duplicated or out of order")
    return sessions


def plan_us_sip_history(
    *,
    year: int,
    roster: USHistoryRoster,
    calendars: Iterable[AlpacaCalendarReading],
    cutoff: datetime,
    adjustment: Literal["raw", "split"],
    through: date | None = None,
) -> USHistoryPlan:
    """Plan a completed year or an exact closed-session window, without asserting past identity."""
    windows = history_calendar_windows(year, through=through)
    if cutoff.utcoffset() is None:
        raise ValueError("historical SIP requires an aware New York cutoff")
    if not is_completed_history_date(through or date(year, 12, 31), at=cutoff):
        raise ValueError("historical SIP requires a completed New York date or calendar year")
    if roster.received_at > cutoff:
        raise ValueError("historical SIP roster receipt follows its planning clock")
    sessions = _verified_sessions(windows, calendars, cutoff=cutoff)
    if through is not None and (not sessions or sessions[-1].trading_date != through):
        raise ValueError("historical SIP through date must be a closed New York session")
    batch_list: list[AlpacaSIPDailyBatch] = []
    # Partition time as well as tickers so recovery never has to restart a year.
    for first_half in _history_halves(through):
        days = tuple(
            session.trading_date
            for session in sessions
            if (session.trading_date.month <= 6) == first_half
        )
        if not days:
            raise ValueError("historical SIP requires regular sessions in each planned half")
        for group in plan_alpaca_sip_daily_batches(
            roster.listing_keys, session_dates=days, adjustment=adjustment
        ):
            batch = replace(group, query=replace(group.query, page_limit=US_HISTORY_PAGE_LIMIT))
            if _dense_pages(batch) > MAX_PAGES:
                raise ValueError("historical SIP query cannot fit its fixed page budget")
            batch_list.append(batch)
    return USHistoryPlan(year, adjustment, roster, sessions, tuple(batch_list), through=through)
