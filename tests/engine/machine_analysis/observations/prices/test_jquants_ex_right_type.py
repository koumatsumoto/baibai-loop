"""Preserve price-adjustment event kinds instead of guessing share-unit changes."""

import sqlite3
from contextlib import closing
from datetime import date

import pyarrow.parquet as pq
import pytest
from tests.helpers.price_native import project_price_records, read_price_marks

from baibai_engine.machine_analysis.observations.jquants_decode import JQuantsProviderError
from baibai_engine.machine_analysis.observations.prices.adjusted_prices import read_price_bars
from baibai_engine.machine_analysis.observations.prices.price_basis import share_unit_factor
from baibai_engine.machine_analysis.observations.prices.price_models import (
    JQuantsAdjustmentFactorEvent,
    JQuantsDailyBar,
)
from baibai_engine.machine_analysis.observations.prices.price_reader import (
    read_adjustment_factor_bars,
)
from baibai_engine.machine_analysis.observations.prices.snapshot_contracts import (
    JQUANTS_DAILY_BARS,
)
from baibai_engine.storage.snapshots.writer import export_dataset_snapshot, sealed_sqlite_snapshot
from baibai_jobs.publication.datasets import LAKE_DATASETS


@pytest.mark.parametrize(("kind", "factor"), [("1", 0.5), ("2", 2.0), ("3", 0.8), ("3", 1.0)])
@pytest.mark.parametrize("close", [None, 100.0])
def test_ex_right_type_survives_source_and_sqlite_roundtrip(tmp_path, kind, factor, close):
    day = date(2026, 10, 14)
    raw = {
        **dict.fromkeys(("O", "H", "L", "C", "Vo", "Va")),
        "Code": "130A0",
        "Date": day.isoformat(),
        "C": close,
        "AdjFactor": factor,
        "ExRT": kind,
    }
    start = date(2026, 10, 13)
    prior = {"Code": "130A0", "Date": start.isoformat(), "C": 110.0, "AdjFactor": 1.0}
    database = tmp_path / "market.sqlite"
    project_price_records(database, [prior, raw])
    assert read_adjustment_factor_bars(database, start, day) == [
        JQuantsAdjustmentFactorEvent(
            ticker="130A", traded_at=day, adjustment_factor=factor, ex_right_type=kind
        )
    ]
    expected_bars = [
        JQuantsDailyBar(
            ticker="130A", traded_at=start, close=110.0, turnover_value=None, adjustment_factor=1.0
        )
    ]
    if close is not None:
        expected_bars.append(
            JQuantsDailyBar(
                ticker="130A",
                traded_at=day,
                close=close,
                turnover_value=None,
                adjustment_factor=factor,
                ex_right_type=kind,
            )
        )
    assert read_price_marks(database, {start: {"130A"}, day: {"130A"}}) == expected_bars
    assert JQUANTS_DAILY_BARS.contract_version == 2
    assert "ex_right_type" in JQUANTS_DAILY_BARS.arrow_schema_for("sqlite_snapshot").names


@pytest.mark.parametrize(
    ("raw_value", "expected"), [("54775.0", 54775.0), ("", None), (None, None)]
)
def test_provider_market_cap_survives_sqlite_and_lake_without_price(tmp_path, raw_value, expected):
    day = date(2026, 10, 14)
    database = tmp_path / "market.sqlite"
    raw = {
        "Date": day.isoformat(),
        "Code": "13010",
        "O": None,
        "H": None,
        "L": None,
        "C": None,
        "UL": "0",
        "LL": "0",
        "Vo": None,
        "Va": None,
        "AdjFactor": 1.0,
        "MktCap": raw_value,
        "ExRT": None,
    }
    project_price_records(database, [raw])
    with closing(sqlite3.connect(database)) as connection:
        assert connection.execute(
            "SELECT close, market_cap_million_yen FROM jquants_daily_bars"
        ).fetchone() == (None, expected)
    mirror = tmp_path / "lake"
    with sealed_sqlite_snapshot(sqlite_path=database, mirror_root=mirror) as snapshot:
        report = export_dataset_snapshot(
            dataset=LAKE_DATASETS["jquants.daily_bars"],
            mirror_root=mirror,
            source_snapshot=snapshot,
            producer_git_commit="a" * 40,
            build_id="market-cap-source",
        )
    obj = report.manifest.partitions[0].objects[0]
    rows = pq.ParquetFile(mirror / obj.key).read().to_pylist()
    assert len(rows) == 1
    assert rows[0]["market_cap_million_yen"] == expected
    assert rows[0]["close"] is None


@pytest.mark.parametrize("kind", ["1", "2", "3", "unknown-future-kind"])
@pytest.mark.parametrize("close", [None, 100.0])
def test_missing_reported_factor_limits_adjusted_history_to_the_ex_date(tmp_path, kind, close):
    start, action, end = date(2026, 10, 13), date(2026, 10, 14), date(2026, 10, 15)
    database = tmp_path / "market.sqlite"
    rows = [
        {"Code": "13010", "Date": start.isoformat(), "C": 200.0, "AdjFactor": 1.0},
        {
            **dict.fromkeys(("O", "H", "L", "C", "Vo", "Va")),
            "Code": "13010",
            "Date": action.isoformat(),
            "C": close,
            "AdjFactor": None,
            "ExRT": kind,
        },
        {"Code": "13010", "Date": end.isoformat(), "C": 100.0, "AdjFactor": 1.0},
    ]
    project_price_records(database, rows)
    before = database.read_bytes()
    (event,) = read_adjustment_factor_bars(database, start, end)
    assert (event.traded_at, event.ex_right_type, event.adjustment_factor) == (action, kind, None)
    assert share_unit_factor(event) == (1.0 if kind == "3" else None)
    assert read_adjustment_factor_bars(database, start, start) == []
    before_action = read_price_bars(database, tickers=("1301",), start=start, end=start)["1301"]
    assert [(bar.traded_at, bar.price) for bar in before_action] == [(start, 200.0)]
    post_action = ([] if close is None else [(action, close)]) + [(end, 100.0)]
    adjusted = read_price_bars(database, tickers=("1301",), start=start, end=end)["1301"]
    assert [(bar.traded_at, bar.price) for bar in adjusted] == post_action
    raw = read_price_marks(database, {day: {"1301"} for day in (start, action, end)})
    assert [(bar.traded_at, bar.close) for bar in raw] == [(start, 200.0), *post_action]
    assert database.read_bytes() == before


def test_adjusted_readers_keep_ordinary_null_factor_and_zero_change(tmp_path):
    start, end = date(2026, 10, 13), date(2026, 10, 14)
    database = tmp_path / "market.sqlite"
    project_price_records(
        database,
        [
            {"Code": "13010", "Date": day.isoformat(), "C": 100.0, "AdjFactor": None}
            for day in (start, end)
        ],
    )
    assert [bar.price for bar in read_price_bars(database, start=start, end=end)["1301"]] == [
        100.0,
        100.0,
    ]
    assert read_adjustment_factor_bars(database, start, end) == []


@pytest.mark.parametrize("factor", [0.0, -1.0])
@pytest.mark.parametrize("close", [None, 100.0])
def test_invalid_factor_is_retained_but_not_hidden_from_calculation(tmp_path, factor, close):
    start, day = date(2026, 10, 13), date(2026, 10, 14)
    prior = {"Code": "13010", "Date": start.isoformat(), "C": 110.0, "AdjFactor": 1.0}
    raw = {
        **dict.fromkeys(("O", "H", "L", "C", "Vo", "Va")),
        "Code": "13010",
        "Date": day.isoformat(),
        "C": close,
        "AdjFactor": factor,
    }
    database = tmp_path / "market.sqlite"
    project_price_records(database, [prior, raw])
    with closing(sqlite3.connect(database)) as connection:
        assert connection.execute(
            "SELECT adjustment_factor FROM jquants_daily_bars WHERE traded_at = ?",
            (day.isoformat(),),
        ).fetchone() == (factor,)
    with pytest.raises(JQuantsProviderError, match="positive"):
        read_adjustment_factor_bars(database, start, day)
    with pytest.raises(ValueError, match="positive"):
        read_price_bars(database, tickers=("1301",), start=start, end=day)


@pytest.mark.parametrize(
    ("source_date", "adjusted_close"),
    [("2023-12-27", 500.0), ("2023-12-27T00:00:00", None)],
)
def test_native_null_close_keeps_adjustment_event_without_inventing_price(
    tmp_path, source_date, adjusted_close
):
    day = date(2023, 12, 27)
    raw = {
        **dict.fromkeys(("O", "H", "L", "C", "Vo", "Va")),
        "Code": "67310",
        "Date": source_date,
        "AdjC": adjusted_close,
        "AdjFactor": 100.0,
    }
    database = tmp_path / "market.sqlite"
    project_price_records(database, [raw])
    assert read_price_marks(database, {day: {"6731"}}) == []
    assert read_adjustment_factor_bars(database, day, day) == [
        JQuantsAdjustmentFactorEvent(ticker="6731", traded_at=day, adjustment_factor=100.0)
    ]


@pytest.mark.parametrize("value", [False, True])
@pytest.mark.parametrize("kind", [None, "1"])
def test_boolean_factor_is_not_a_numeric_action_or_market_cap(tmp_path, value, kind):
    day = date(2026, 10, 14)
    database = tmp_path / "market.sqlite"
    raw = {
        "Code": "13010",
        "Date": day.isoformat(),
        "C": 100.0,
        "AdjFactor": value,
        "ExRT": kind,
        "MktCap": value,
    }
    project_price_records(database, [raw])
    with closing(sqlite3.connect(database)) as connection:
        assert connection.execute(
            "SELECT close, adjustment_factor, market_cap_million_yen FROM jquants_daily_bars"
        ).fetchone() == (100.0, None, None)
    if kind is not None:
        (event,) = read_adjustment_factor_bars(database, day, day)
        assert (event.ex_right_type, event.adjustment_factor) == (kind, None)
    else:
        assert read_adjustment_factor_bars(database, day, day) == []
    assert read_price_bars(database, start=day, end=day)["1301"][0].price == 100.0
