"""Pure annual plan tests. Provider samples here are synthetic and never leave the runner."""

import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from itertools import pairwise
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import pytest
from tests.helpers.alpaca_assets import asset as _asset
from tests.helpers.alpaca_assets import receipt as _receipt

from baibai_engine.data_collection.providers.alpaca import MAX_PAGES, MAX_SYMBOLS
from baibai_engine.data_collection.providers.alpaca_calendar import (
    AlpacaCalendarResponse,
    read_paper_us_calendar,
)
from baibai_engine.machine_analysis.observations.prices.us_sip_coverage import (
    inspect_alpaca_sip_daily_batch,
)
from baibai_engine.machine_analysis.observations.stocks.alpaca_listing_input import (
    prepare_alpaca_research_inventory,
)
from baibai_jobs.integration.us_daily_plan import plan_alpaca_current_roster_prices
from baibai_jobs.integration.us_history_plan import (
    US_HISTORY_PAGE_LIMIT,
    history_calendar_windows,
    history_shard_count,
    plan_us_sip_history,
)
from baibai_jobs.integration.us_history_scope import USHistoryRoster, make_us_history_roster

_YEAR = 2025
_ROSTER_AT = datetime(2026, 11, 29, 14, tzinfo=UTC)
_CUTOFF = _ROSTER_AT + timedelta(minutes=1)
_HOLIDAYS = frozenset(
    date.fromisoformat(f"{_YEAR}-{day}")
    for day in [
        "01-01",
        "01-09",
        "01-20",
        "02-17",
        "04-18",
        "05-26",
        "06-19",
        "07-04",
        "09-01",
        "11-27",
        "12-25",
    ]
)
_SHORT = {date(2025, 7, 3), date(2025, 11, 28), date(2025, 12, 24)}


def _calendars(year=_YEAR, *, through=None, receipt_at=_ROSTER_AT):
    readings = []
    for start, end in history_calendar_windows(year, through=through):
        rows = []
        for offset in range((end - start).days + 1):
            day = start + timedelta(days=offset)
            if day.weekday() < 5 and day not in _HOLIDAYS and day != date(2026, 11, 26):
                rows.append(
                    {
                        "date": day.isoformat(),
                        "open": "09:30",
                        "close": "13:00" if day in _SHORT or day == date(2026, 11, 27) else "16:00",
                    }
                )
        body = json.dumps(rows).encode()
        readings.append(
            read_paper_us_calendar(
                start,
                end,
                get_authorized=lambda url, body=body: AlpacaCalendarResponse(
                    url, 200, receipt_at, body, True
                ),
            )
        )
    return tuple(readings)


def _full_roster(count):
    return USHistoryRoster(
        source="alpaca-assets",
        received_at=_ROSTER_AT,
        source_sha256="1" * 64,
        received_count=count,
        targets=tuple(("XNAS", f"T{idx:05d}", UUID(int=idx + 1)) for idx in range(count)),
    )


def _plan(**kwargs):
    args = {
        "year": _YEAR,
        "roster": _full_roster(1),
        "calendars": _calendars(),
        "cutoff": _CUTOFF,
        "adjustment": "split",
    }
    return plan_us_sip_history(**(args | kwargs))


def test_calendar_windows_cover_leap_year_without_overlap():
    windows = history_calendar_windows(2024)
    assert len(windows) == 12
    assert windows[0][0] == date(2024, 1, 1)
    assert windows[1] == (date(2024, 2, 1), date(2024, 2, 29))
    assert windows[-1][1] == date(2024, 12, 31)
    assert all((end - start).days < 31 for start, end in windows)
    assert all(a[1] + timedelta(days=1) == b[0] for a, b in pairwise(windows))


def test_full_13249_scope_partitions_in_two_halves_without_omitting_symbols_or_days():
    roster = _full_roster(13_249)
    plan = _plan(roster=roster, calendars=reversed(_calendars()))
    assert plan.roster is roster
    assert len(plan.sessions) == 250
    assert plan.expected_count == 3_312_250
    assert plan.dense_page_count == 9_274
    assert len(plan.batches) == history_shard_count(len(roster.targets), through=None) == 1_326
    a, b = plan.batches[:663], plan.batches[663:]
    assert sorted(session.trading_date for session in plan.sessions if session.shortened) == sorted(
        _SHORT
    )
    for batches, start, end in (
        (a, date(2025, 1, 2), date(2025, 6, 30)),
        (b, date(2025, 7, 1), date(2025, 12, 31)),
    ):
        assert tuple(symbol for q in batches for symbol in q.query.symbols) == tuple(
            s for _, s, _ in roster.targets
        )
        assert all(
            group.query.start == start
            and group.query.end == end
            and group.query.page_limit == 400
            and len(group.query.symbols) <= MAX_SYMBOLS
            and len(group.query.symbols) * len(group.session_dates)
            <= MAX_PAGES * US_HISTORY_PAGE_LIMIT
            for group in batches
        )
        assert len(batches[-1].query.symbols) == 9
    assert (
        sum(len(g.query.symbols) * len(g.session_dates) for g in plan.batches)
        == plan.expected_count
    )


@pytest.mark.parametrize("adjustment", ["raw", "split"])
def test_historical_scope_matches_daily_eligibility_but_does_not_backdate_roster(adjustment):
    inventory = prepare_alpaca_research_inventory(
        _receipt(
            _asset(1, "BRK.B", "NYSE"),
            _asset(2, "ONLY", "NASDAQ", tradable=False),
            _asset(3, "OTC1", "OTC"),
            _asset(4, "DUP"),
            _asset(5, "DUP", "OTC"),
            _asset(6, "TEXAS", "TXSE"),
            received_at=_ROSTER_AT,
        )
    ).current
    roster = make_us_history_roster(inventory)
    year = _plan(roster=roster, adjustment=adjustment)
    last = year.sessions[-1]
    daily = plan_alpaca_current_roster_prices(
        inventory,
        price_session=last.trading_date,
        closed_at=last.close_at,
        cutoff=_ROSTER_AT,
        adjustment=adjustment,
    )
    assert daily is not None
    assert {batch.query.page_limit for batch in daily.batches} == {10_000}
    assert roster.listing_keys == tuple(target.listing_key for target in daily.targets)
    assert year.roster.received_at > last.close_at
    assert year.roster.received_count == 6
    assert {batch.query.symbols for batch in year.batches} == {("BRK.B", "ONLY", "TEXAS")}
    params = parse_qs(urlsplit(year.batches[0].query.url()).query)
    assert params["timeframe"] == ["1Day"]
    assert params["asof"] == ["-"]
    assert params["feed"] == ["sip"]
    assert params["currency"] == ["USD"]
    assert params["adjustment"] == [adjustment]
    assert params["limit"] == ["400"]
    assert (
        inspect_alpaca_sip_daily_batch(year.batches[0], None).unverified == year.batches[0].expected
    )


@pytest.mark.parametrize(
    "case",
    ["missing", "duplicate", "future", "bad_status", "unknown_receipt", "outside", "shortened"],
)
def test_unknown_calendar_windows_do_not_turn_into_missing_prices(case):
    known = _calendars()
    first, *rest = known
    if case == "missing":
        modified = rest
    elif case == "duplicate":
        modified = (*known, first)
    elif case == "future":
        modified = (replace(first, received_at=_CUTOFF + timedelta(microseconds=1)), *rest)
    elif case == "bad_status":
        modified = (replace(first, problem="invalid_calendar"), *rest)
    elif case == "unknown_receipt":
        modified = (replace(first, received_at=None), *rest)
    elif case == "outside":
        modified = (replace(first, sessions=rest[0].sessions), *rest)
    else:
        modified = (replace(first, end=first.end - timedelta(days=1)), *rest)
    with pytest.raises(ValueError, match="calendar"):
        _plan(calendars=modified)


@pytest.mark.parametrize(
    "cutoff",
    [datetime(2026, 1, 1, 3, tzinfo=UTC), _CUTOFF.replace(tzinfo=None)],
)
def test_year_is_closed_in_new_york_not_utc(cutoff):
    with pytest.raises(ValueError, match=r"completed New York|aware New York"):
        _plan(cutoff=cutoff)


def test_roster_must_have_been_received_by_planning_cutoff():
    roster = _full_roster(1).model_copy(update={"received_at": _CUTOFF + timedelta(seconds=1)})
    with pytest.raises(ValueError, match="roster receipt"):
        _plan(roster=roster)


@pytest.mark.parametrize(
    ("through", "months", "batch_count"), [(date(2026, 3, 31), 3, 1), (date(2026, 11, 27), 11, 2)]
)
def test_explicit_ytd_window_never_queries_after_its_last_closed_day(through, months, batch_count):
    calendars = _calendars(2026, through=through)
    plan = _plan(year=2026, through=through, calendars=calendars)
    assert len(calendars) == months
    assert calendars[-1].end == through
    assert plan.through == through
    assert plan.sessions[-1].trading_date == through
    assert len(plan.batches) == history_shard_count(1, through=through) == batch_count
    assert plan.expected_count == sum(len(b.session_dates) for b in plan.batches)
    assert plan.batches[-1].query.end == through
    assert all(o.trading_date <= through for o in plan.sessions)


def test_ytd_through_is_not_a_weekend_or_a_future_date():
    saturday = date(2026, 11, 28)
    with pytest.raises(ValueError, match="closed New York session"):
        _plan(year=2026, through=saturday, calendars=_calendars(2026, through=saturday))
    with pytest.raises(ValueError, match="completed New York date"):
        _plan(year=2026, through=date(2026, 12, 1), calendars=())


def test_ytd_through_requires_the_whole_ny_day_even_for_short_sessions():
    short = date(2026, 11, 27)
    asof = datetime(2026, 11, 27, 18, tzinfo=UTC)
    receipt_at = asof - timedelta(minutes=1)
    roster = _full_roster(1).model_copy(update={"received_at": receipt_at})
    options = dict(
        year=2026,
        through=short,
        roster=roster,
        calendars=_calendars(2026, through=short, receipt_at=receipt_at),
    )
    midnight = datetime(2026, 11, 28, 5, tzinfo=UTC)
    for cutoff in (asof, midnight - timedelta(microseconds=1)):
        with pytest.raises(ValueError, match="completed New York date"):
            _plan(**options, cutoff=cutoff)
    assert _plan(**options, cutoff=midnight).sessions[-1].close_at == asof


def test_ytd_through_cannot_name_another_year_or_a_datetime():
    with pytest.raises(ValueError, match="belong to"):
        history_calendar_windows(2026, through=date(2025, 12, 31))
    with pytest.raises(ValueError, match="belong to"):
        history_calendar_windows(2026, through=_CUTOFF)
