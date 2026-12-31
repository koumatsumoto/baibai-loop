"""保有評価が使う市場終値と株式数basisの読取境界を検証する。

市場storeのschema、営業日、安定したSQLite snapshotを直接検証する。
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest
from tests.helpers.screening_sqlite import add_source_coverage, seed_daily_bars

from baibai_engine.portfolio.holdings.market_observations import (
    UnadjustedCloseObservation,
    market_basis_is_confirmed,
    read_unadjusted_close,
    read_unadjusted_closes,
)
from baibai_engine.primitives.time import JST
from baibai_engine.storage.sqlite.source_cache.schema import (
    SQLITE_SCHEMA_VERSION,
    SQLiteSchemaError,
    open_connection,
)


def _seed_basis_calendar(path: Path, start: date, end: date) -> None:
    """各日を営業日と宣言する合成calendarを、barsとは別に保存する。"""
    days = [start + timedelta(days=index) for index in range((end - start).days + 1)]
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.executemany(
            "INSERT INTO jquants_market_calendar(day, holiday_division) VALUES (?, '1')",
            [(day.isoformat(),) for day in days],
        )
        add_source_coverage(
            connection,
            source="jquants_market_calendar",
            coverage_key="synthetic-basis-calendar",
            min_date=start.isoformat(),
            max_date=end.isoformat(),
            record_count=len(days),
        )


def test_market_close_source_reports_schema_version_mismatch(tmp_path: Path) -> None:
    sqlite_path = tmp_path / "market.sqlite"
    seed_daily_bars(sqlite_path, [("2331", "2026-07-10", 1000.0, 1.0)])
    conn = sqlite3.connect(sqlite_path)
    try:
        conn.execute(f"PRAGMA user_version = {SQLITE_SCHEMA_VERSION + 999}")
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(SQLiteSchemaError):
        read_unadjusted_close(
            sqlite_path=sqlite_path, ticker="2331", at=datetime(2026, 7, 13, 9, tzinfo=JST)
        )


def test_market_close_source_uses_latest_eligible_bar_per_ticker(
    tmp_path: Path,
) -> None:
    sqlite_path = tmp_path / "market.sqlite"
    seed_daily_bars(
        sqlite_path,
        [
            ("2331", "2026-07-09", 990.0, 1.0),
            ("9999", "2026-07-10", 500.0, 1.0),
        ],
    )

    resolved = read_unadjusted_close(
        sqlite_path=sqlite_path, ticker="2331", at=datetime(2026, 7, 13, 9, tzinfo=JST)
    )

    assert resolved == UnadjustedCloseObservation(990.0, date(2026, 7, 9))


def test_bulk_market_close_is_exact_and_uses_one_snapshot_across_chunks(tmp_path):
    sqlite_path = tmp_path / "market.sqlite"
    day = date(2026, 7, 13)
    tickers = tuple(str(number) for number in range(5000, 5501))
    seed_daily_bars(
        sqlite_path,
        [
            *((ticker, day.isoformat(), 1000.0, 1.0) for ticker in tickers),
            ("12340", day.isoformat(), 700.0, 1.0),
            ("2331", "2026-07-10", 900.0, 1.0),
            ("2331", day.isoformat(), None, 1.0),
            ("2332", "2026-07-10", 800.0, 1.0),
            ("2335", "2026-07-09", 700.0, 1.0),
            ("2335", "2026-07-10", 0.0, 1.0),
            ("2335", day.isoformat(), None, 1.0),
            ("2336", day.isoformat(), None, 1.0),
            ("2333", day.isoformat(), 0.0, 1.0),
            ("2334", day.isoformat(), float("inf"), 1.0),
            ("5000", "2026-07-14", 9999.0, 1.0),
        ],
    )
    statements: list[str] = []
    with closing(sqlite3.connect(sqlite_path)) as reader:
        reader.execute("BEGIN")
        reader.set_trace_callback(statements.append)
        quotes = read_unadjusted_closes(
            sqlite_path=sqlite_path,
            tickers=("1234", "2331", "2332", "2333", "2334", "2335", "2336", *tickers, "5000"),
            at=datetime(2026, 7, 13, 15, 30, tzinfo=JST),
            connection=reader,
        )
        assert reader.in_transaction

    assert quotes == {
        **{ticker: UnadjustedCloseObservation(1000.0, day) for ticker in tickers},
        "2331": UnadjustedCloseObservation(900.0, date(2026, 7, 10)),
        "2332": UnadjustedCloseObservation(800.0, date(2026, 7, 10)),
    }
    assert len(statements) == 4
    assert statements[0] == "PRAGMA user_version"
    assert "FROM source_coverage" in statements[1]
    assert all(
        statement.startswith("WITH requested(ticker)") and "FROM jquants_daily_bars" in statement
        for statement in statements[2:]
    )


@pytest.mark.parametrize(
    ("fields", "expected_state", "expected"),
    [
        ((None,) * 6, "no_trade", UnadjustedCloseObservation(900.0, date(2026, 7, 9))),
        ((None, None, None, None, 0, None), "invalid", None),
        ((None, None, None, None, 10, None), "mixed", None),
        ((1000, 900, 800, 1000, 10, 10000), "invalid", None),
    ],
)
def test_only_explicit_no_trade_rows_leave_the_previous_close(
    tmp_path, fields, expected_state, expected
):
    from baibai_engine.machine_analysis.observations.prices.price_observation import (
        classify_price_day,
    )

    path = tmp_path / "market.sqlite"
    seed_daily_bars(path, [("2331", "2026-07-09", 900.0, 1.0)])
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(
            "INSERT INTO jquants_daily_bars(ticker,traded_at,open,high,low,close,volume,"
            "turnover_value,adjustment_factor) VALUES(?,?,?,?,?,?,?,?,1.0)",
            ("2331", "2026-07-10", *fields),
        )
        # A later no-trade row cannot hide a prior malformed price observation.
        conn.execute(
            "INSERT INTO jquants_daily_bars(ticker,traded_at,adjustment_factor) "
            "VALUES('2331','2026-07-13',1.0)"
        )
    assert classify_price_day(fields) == expected_state
    assert (
        read_unadjusted_close(
            sqlite_path=path, ticker="2331", at=datetime(2026, 7, 13, 15, 30, tzinfo=JST)
        )
        == expected
    )


@pytest.mark.parametrize("factor", [None, 0.0, 0.5, 1.0, 2.0])
def test_raw_close_is_available_independently_of_adjustment_metadata(
    tmp_path: Path, factor
) -> None:
    sqlite_path = tmp_path / "market.sqlite"
    seed_daily_bars(sqlite_path, [("2331", "2026-07-10", 1000.0, factor)])

    resolved = read_unadjusted_close(
        sqlite_path=sqlite_path, ticker="2331", at=datetime(2026, 7, 13, 9, tzinfo=JST)
    )

    assert resolved is not None
    assert resolved.close_yen == 1000.0
    assert resolved.price_as_of == date(2026, 7, 10)


def test_market_close_source_reuses_one_stable_market_snapshot(tmp_path: Path) -> None:
    sqlite_path = tmp_path / "market.sqlite"
    seed_daily_bars(sqlite_path, [("2331", "2026-07-10", 1000.0, 1.0)])
    with closing(sqlite3.connect(sqlite_path)) as writer, writer:
        writer.execute("PRAGMA journal_mode = WAL")

    reader = sqlite3.connect(f"file:{sqlite_path}?mode=ro", uri=True)
    try:
        reader.execute("BEGIN")
        first = read_unadjusted_close(
            sqlite_path=sqlite_path,
            ticker="2331",
            at=datetime(2026, 7, 13, 9, tzinfo=JST),
            connection=reader,
        )
        with closing(sqlite3.connect(sqlite_path)) as writer, writer:
            writer.execute("UPDATE jquants_daily_bars SET close = 1200 WHERE ticker = '2331'")
        second = read_unadjusted_close(
            sqlite_path=sqlite_path,
            ticker="2331",
            at=datetime(2026, 7, 13, 9, tzinfo=JST),
            connection=reader,
        )
    finally:
        reader.close()

    current = read_unadjusted_close(
        sqlite_path=sqlite_path, ticker="2331", at=datetime(2026, 7, 13, 9, tzinfo=JST)
    )
    assert first is not None
    assert second is not None
    assert current is not None
    assert first.close_yen == second.close_yen == 1000.0
    assert current.close_yen == 1200.0


@pytest.mark.parametrize(
    ("intermediate_close", "intermediate_factor"),
    [(None, 1.0), (995.0, None), (995.0, 0.5)],
    ids=("missing-bar", "missing-factor", "non-unit-factor"),
)
def test_quantity_basis_rejects_an_incomplete_adjustment_chain(
    tmp_path: Path,
    intermediate_close: float | None,
    intermediate_factor: float | None,
) -> None:
    sqlite_path = tmp_path / "market.sqlite"
    rows: list[tuple[str, str, float | None, float | None]] = [
        ("2331", "2026-07-08", 990.0, 1.0),
        ("2331", "2026-07-10", 1000.0, 1.0),
    ]
    if intermediate_close is None:
        rows.append(("9999", "2026-07-09", 500.0, 1.0))
    else:
        rows.append(("2331", "2026-07-09", intermediate_close, intermediate_factor))
    seed_daily_bars(sqlite_path, rows)
    _seed_basis_calendar(sqlite_path, date(2026, 7, 8), date(2026, 7, 10))

    resolved = market_basis_is_confirmed(
        basis="shares",
        sqlite_path=sqlite_path,
        ticker="2331",
        from_date=date(2026, 7, 8),
        through_date=date(2026, 7, 10),
    )

    assert resolved is False


def test_holding_close_uses_exact_basis_after_complete_raw_chain(tmp_path: Path) -> None:
    sqlite_path = tmp_path / "market.sqlite"
    seed_daily_bars(
        sqlite_path,
        [
            ("2331", "2026-07-09", 990.0, 1.0),
            ("2331", "2026-07-10", 1000.0, 1.0),
        ],
    )
    _seed_basis_calendar(sqlite_path, date(2026, 7, 9), date(2026, 7, 10))

    resolved = market_basis_is_confirmed(
        basis="shares",
        sqlite_path=sqlite_path,
        ticker="2331",
        from_date=date(2026, 7, 9),
        through_date=date(2026, 7, 10),
    )

    assert resolved is True


@pytest.mark.parametrize("close", [None, 0, -1, "bad", float("inf"), float("-inf")])
@pytest.mark.parametrize("factor", [None, 0.5, 1.0, "bad", float("inf")])
def test_quantity_basis_depends_on_adjustment_factor_not_price(tmp_path, close, factor):
    path = tmp_path / "market.sqlite"
    seed_daily_bars(path, [("2331", "2026-07-09", 990.0, 1.0), ("2331", "2026-07-10", 1000.0, 1.0)])
    _seed_basis_calendar(path, date(2026, 7, 9), date(2026, 7, 10))
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(
            "UPDATE jquants_daily_bars SET close = ?, adjustment_factor = ? WHERE traded_at = ?",
            (close, factor, "2026-07-10"),
        )
    assert market_basis_is_confirmed(
        basis="shares",
        sqlite_path=path,
        ticker="2331",
        from_date=date(2026, 7, 9),
        through_date=date(2026, 7, 10),
    ) is (factor == 1.0)


@pytest.mark.parametrize("count", [1, 252])
def test_quantity_basis_keeps_the_callers_connection(tmp_path, count):
    path = tmp_path / "market.sqlite"
    start = date(2025, 1, 1)
    end = start + timedelta(days=count - 1)
    seed_daily_bars(
        path,
        [("2331", (start + timedelta(days=i)).isoformat(), 1000.0 + i, 1.0) for i in range(count)],
    )
    _seed_basis_calendar(path, start, end)
    with closing(sqlite3.connect(path)) as conn, conn:
        result = market_basis_is_confirmed(
            basis="shares",
            sqlite_path=path,
            ticker="2331",
            from_date=start,
            through_date=end,
            connection=conn,
        )
        assert result is True
        assert conn.execute("SELECT 1").fetchone() == (1,)


@pytest.mark.parametrize("operation", ["close", "quantity"])
@pytest.mark.parametrize("state", ["absent", "corrupt", "obsolete", "missing_table"])
def test_market_read_failure_is_not_normal_missing_data(tmp_path, operation, state):
    path = tmp_path / "market.sqlite"
    if state == "corrupt":
        path.write_bytes(b"not SQLite")
    elif state != "absent":
        with closing(open_connection(path)) as connection, connection:
            if state == "obsolete":
                connection.execute(f"PRAGMA user_version = {SQLITE_SCHEMA_VERSION - 1}")
            else:
                connection.execute("DROP TABLE jquants_daily_bars")

    def read():
        if operation == "close":
            return read_unadjusted_close(
                sqlite_path=path, ticker="2331", at=datetime(2026, 7, 13, 9, tzinfo=JST)
            )
        return market_basis_is_confirmed(
            basis="shares",
            sqlite_path=path,
            ticker="2331",
            from_date=date(2026, 7, 9),
            through_date=date(2026, 7, 10),
        )

    if state == "absent":
        assert read() is (False if operation == "quantity" else None)
        assert not path.exists()
    else:
        before = path.read_bytes()
        with pytest.raises((sqlite3.DatabaseError, SQLiteSchemaError)):
            read()
        assert path.read_bytes() == before


@pytest.mark.parametrize(
    ("kind", "factor", "shares_unchanged", "price_unchanged"),
    [
        (None, 1.0, True, True),
        ("3", 0.8, True, False),
        ("1", 0.5, False, False),
        ("2", 2.0, False, False),
        (None, 0.8, False, False),
        ("unknown", 0.8, False, False),
        ("unknown", 1.0, False, True),
        ("unknown", None, False, False),
        ("3", None, False, False),
    ],
)
def test_position_share_units_and_price_comparison_have_distinct_basis(
    tmp_path, kind, factor, shares_unchanged, price_unchanged
):
    path = tmp_path / "market.sqlite"
    seed_daily_bars(
        path,
        [
            ("2331", "2026-07-09", 1000.0, 1.0),
            ("2331", "2026-07-10", 800.0, factor),
        ],
    )
    _seed_basis_calendar(path, date(2026, 7, 9), date(2026, 7, 10))
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(
            "UPDATE jquants_daily_bars SET ex_right_type = ? WHERE traded_at = ?",
            (kind, "2026-07-10"),
        )
    for basis, expected in (("shares", shares_unchanged), ("price", price_unchanged)):
        assert (
            market_basis_is_confirmed(
                sqlite_path=path,
                ticker="2331",
                basis=basis,
                from_date=date(2026, 7, 9),
                through_date=date(2026, 7, 10),
            )
            is expected
        )


@pytest.mark.parametrize("basis", ["price", "shares"])
@pytest.mark.parametrize("factor", [None, 0.5, 2.0])
def test_comparison_excludes_the_starting_sessions_adjustment(tmp_path, basis, factor):
    path = tmp_path / "market.sqlite"
    start, end = date(2026, 7, 9), date(2026, 7, 10)
    seed_daily_bars(
        path, [("2331", start.isoformat(), 1000.0, factor), ("2331", end.isoformat(), 1010.0, 1.0)]
    )
    _seed_basis_calendar(path, start, end)
    assert market_basis_is_confirmed(
        basis=basis, sqlite_path=path, ticker="2331", from_date=start, through_date=start
    )
    assert market_basis_is_confirmed(
        basis=basis, sqlite_path=path, ticker="2331", from_date=start, through_date=end
    )
