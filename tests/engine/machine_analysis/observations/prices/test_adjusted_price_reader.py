"""銘柄別の調整係数と一括/scoped読取の一致を検証する。"""

from contextlib import closing
from datetime import UTC, date, datetime, time, timedelta
from math import inf, nextafter

import pytest
from tests.helpers.price_native import project_price_records

from baibai_engine.machine_analysis.models.technical_analysis.price_path import observe_price_path
from baibai_engine.machine_analysis.observations.prices.adjusted_prices import read_price_bars
from baibai_engine.machine_analysis.observations.prices.price_observation import price_calendar
from baibai_engine.machine_analysis.observations.prices.price_observation_reader import (
    read_price_day_inputs,
)
from baibai_engine.machine_analysis.observations.prices.price_reader import (
    read_retained_jquants_session,
)
from baibai_engine.portfolio.holdings.market_observations import read_unadjusted_close
from baibai_engine.storage.sqlite.source_cache.read import connect_read_only
from baibai_engine.storage.sqlite.source_cache.schema import open_connection


def test_streamed_companies_keep_independent_adjustments_and_null_close_actions(tmp_path):
    path = tmp_path / "market.sqlite"
    with closing(open_connection(path)) as connection:
        connection.executemany(
            "INSERT INTO jquants_daily_bars"
            "(ticker,traded_at,close,adjustment_factor,turnover_value) VALUES (?,?,?,?,?)",
            [
                ("1111", "2026-01-05", 100.0, 1.0, 1000.0),
                ("1111", "2026-01-06", None, 0.5, None),
                ("1111", "2026-01-07", 60.0, 1.0, 600.0),
                ("2222", "2026-01-05", 200.0, 1.0, 2000.0),
                ("2222", "2026-01-07", 220.0, 1.0, 2200.0),
            ],
        )
        connection.commit()
    all_bars = read_price_bars(path, start=date(2026, 1, 5), end=date(2026, 1, 7))
    assert [bar.price for bar in all_bars["1111"]] == [50.0, 60.0]
    assert [bar.price for bar in all_bars["2222"]] == [200.0, 220.0]
    assert [bar.turnover_value for bar in all_bars["1111"]] == [1000.0, 600.0]
    for ticker in all_bars:
        assert read_price_bars(
            path, tickers=(ticker,), start=date(2026, 1, 5), end=date(2026, 1, 7)
        ) == {ticker: all_bars[ticker]}


def test_decimal_splits_preserve_equal_and_adjacent_received_closes(tmp_path):
    path = tmp_path / "prices.sqlite"
    source = [
        ("2026-01-05", nextafter(1003.0, 0.0), 1.0, None),
        ("2026-01-06", 1003.0, 1.0, None),
        ("2026-01-07", nextafter(1003.0, inf), 1.0, None),
        ("2026-01-08", 501.5, 0.5, "1"),
        ("2026-01-09", 100.3, 0.2, "1"),
    ]
    project_price_records(
        path,
        [
            {
                "Code": "11110",
                "Date": day,
                **dict.fromkeys(("O", "H", "L", "C"), close),
                "Vo": 100,
                "Va": 100 * close,
                "AdjFactor": factor,
                "ExRT": action,
            }
            for day, close, factor, action in source
        ],
    )
    adjusted = read_price_bars(path, start=date(2026, 1, 5), end=date(2026, 1, 9))
    low, flat, high, after_first, current = (bar.price for bar in adjusted["1111"])
    assert flat == after_first == current == 100.3
    assert low < current < high


@pytest.mark.parametrize(
    ("close", "volume", "traded_value", "exclude_close"),
    [
        pytest.param(800, 100, 123456, True, id="close-outside-range"),
        pytest.param(100, -5, 123456, False, id="negative-volume-independent-close"),
        pytest.param(100, 0, 123456, True, id="zero-raw-volume"),
        pytest.param(100, 100, 0, True, id="zero-raw-turnover"),
    ],
)
def test_adjusted_price_path_excludes_only_the_contradictory_close(
    tmp_path, close, volume, traded_value, exclude_close
):
    path = tmp_path / "prices.sqlite"
    as_of = date(2026, 1, 30)
    days = [as_of - timedelta(days=n) for n in range(40)]
    calendar = price_calendar({d: d.weekday() < 5 for d in days}, as_of=as_of)
    window = calendar.windows[20]
    assert window is not None
    event_day = window[10]
    records = []
    for day in window:
        normal_close = 200 if day < event_day else (110 if day == as_of else 100)
        records.append(
            {
                "Code": "12340",
                "Date": day.isoformat(),
                **dict.fromkeys(("O", "H", "L", "C"), normal_close),
                "Vo": 100,
                "Va": 123456,
                "AdjFactor": 1,
            }
        )
    records[10].update(
        {
            "C": close,
            "Vo": volume,
            "Va": traded_value,
            "AdjFactor": 0.5,
            "ExRT": "1",
        }
    )
    project_price_records(path, records)
    with closing(connect_read_only(path)) as connection:
        states, turnover = read_price_day_inputs(
            connection,
            start=window[0],
            end=as_of,
            tickers=("1234",),
            turnover_start=window[0],
            turnover_tickers=("1234",),
        )
        marks = []
        for day in (window[0], event_day, as_of):
            session = read_retained_jquants_session(connection, ticker="1234", session=day)
            assert session is not None
            marks.extend(item.bar for item in session)
        assert {bar.traded_at: bar.close for bar in marks} == (
            {window[0]: 200, as_of: 110}
            if exclude_close
            else {window[0]: 200, event_day: 100, as_of: 110}
        )
        retained = connection.execute(
            "SELECT close, volume, turnover_value FROM jquants_daily_bars WHERE ticker='1234' AND traded_at=?",
            (event_day.isoformat(),),
        ).fetchone()
        assert tuple(retained) == (close, volume, traded_value)
        quote = read_unadjusted_close(
            sqlite_path=path,
            ticker="1234",
            at=datetime.combine(event_day, time(8), tzinfo=UTC),
            connection=connection,
        )
        assert (None if quote is None else quote.close_yen) == (None if exclude_close else close)
    assert states["1234"][event_day] == "invalid"
    assert turnover["1234"][event_day] == (
        None if volume == 0 or traded_value == 0 else traded_value
    )
    bars = read_price_bars(path, tickers=("1234",), start=window[0], end=as_of)["1234"]
    # Action survives independently of its contradictory close; raw yen values are never adjusted.
    assert (bars[0].price, bars[0].turnover_value) == (100, 123456)
    assert (event_day in {bar.traded_at for bar in bars}) is not exclude_close
    path_observation = observe_price_path(
        bars, calendar=calendar, day_states=states["1234"]
    ).payload["observations"]["R20"]
    assert path_observation["value"] == pytest.approx(0.1)  # Endpoints do not need the interior.
    assert path_observation["coverage"]["row_counts"]["invalid"] == 1
    assert path_observation["path_statistics"]["status"] == (
        "incomplete_price_window" if exclude_close else "available"
    )


def test_adjusted_volume_rounding_does_not_reject_a_trade(tmp_path):
    start, end = date(2026, 1, 5), date(2026, 1, 6)
    path = tmp_path / "prices.sqlite"
    project_price_records(
        path,
        [
            {
                "Code": "12340",
                "Date": day.isoformat(),
                **dict.fromkeys(("O", "H", "L", "C"), close),
                "Vo": 1,
                "Va": close,
                "AdjVo": adjusted_volume,
                "AdjFactor": factor,
                "ExRT": action,
            }
            for day, close, adjusted_volume, factor, action in (
                (start, 10, 0, 1, None),
                (end, 1000, 1, 100, "2"),
            )
        ],
    )
    # The first day's 1 / 100 rounds to 0.0 only in provider AdjVo, not raw Vo.
    bars = read_price_bars(path, start=start, end=end)["1234"]
    assert [(bar.traded_at, bar.price, bar.turnover_value) for bar in bars] == [
        (start, 1000.0, 10.0),
        (end, 1000.0, 1000.0),
    ]
