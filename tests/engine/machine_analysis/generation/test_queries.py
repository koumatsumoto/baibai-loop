"""Market Contextの現行分類、統計量・端点、保存読取とimportの境界。"""

import hashlib
import socket
import sqlite3
import subprocess
import sys
from datetime import UTC, date, datetime, time, timedelta
from functools import partial

import pytest
from tests.helpers.assessment_history import historical_context_payload, seed_history
from tests.helpers.market_context import fixture_market_master, security_context_from_store
from tests.helpers.master_calendar_native import pinned_jp_listing, seed_listing_session
from tests.helpers.screening_sqlite import insert_daily_bars_from_closes

from baibai_engine.data_collection.receipts.native_sources.store import initialize_database
from baibai_engine.investment_judgment.market_assessment.models import StoredAssessment
from baibai_engine.investment_judgment.market_assessment.query import (
    assessment_by_id,
    latest_assessment,
)
from baibai_engine.machine_analysis.generation.runners.market_reading import reading_snapshot
from baibai_engine.machine_analysis.generation.runners.market_snapshot import (
    build_market_snapshot,
    prepare_market_context_from_bars,
)
from baibai_engine.machine_analysis.generation.runners.security_context import (
    build_security_market_contexts,
)
from baibai_engine.machine_analysis.generation.runners.technical_analysis import technical_analysis
from baibai_engine.machine_analysis.models.market_context.snapshot import _Series
from baibai_engine.machine_analysis.models.technical_analysis.calculations import bollinger_20bar
from baibai_engine.machine_analysis.observations.prices.adjusted_prices import read_price_bars
from baibai_engine.machine_analysis.observations.prices.price_models import PriceBar
from baibai_engine.machine_analysis.observations.prices.price_observation import price_calendar
from baibai_engine.machine_analysis.observations.stocks.current_reader import read_current_jp_master
from baibai_engine.primitives.time import JST
from baibai_engine.storage.sqlite.source_cache.schema import open_connection

ASOF = date(2026, 5, 29)


def companies(memberships):
    return tuple(
        (ticker, ticker, "プライム", sector, "014" if sector == "その他" else "011")
        for ticker, sector in memberships.items()
    )


def current_reader(memberships, *, session=ASOF):
    section = pinned_jp_listing(as_of=session, companies=companies(memberships)).section
    evaluation_time = datetime.combine(session, time(17), tzinfo=JST)

    def read(_connection, as_of):
        return read_current_jp_master(
            section,
            as_of=as_of,
            evaluation_time=min(evaluation_time, datetime.combine(as_of, time(17), tzinfo=JST)),
        )

    return read


def bars(path, ticker, total_return, *, end=ASOF):
    insert_daily_bars_from_closes(
        path, ticker, [100] * 20 + [100 * (1 + total_return)], end_date=end
    )


def security(path, *, ticker="AAAA", as_of=ASOF, master=None):
    return security_context_from_store(path, ticker=ticker, as_of=as_of, master=master)


def test_current_peers_ignore_future_classification_and_prices(tmp_path):
    path = tmp_path / "market.sqlite"
    next_session = date(2026, 6, 1)
    for ticker, ret in (("1301", -0.1), ("1302", 0.2), ("1303", 0.4), ("1304", 1), ("1321", 0.1)):
        bars(path, ticker, ret)
    insert_daily_bars_from_closes(path, "1301", [999], end_date=next_session)
    insert_daily_bars_from_closes(path, "1321", [300], end_date=next_session)
    seed_listing_session(path, ASOF)
    seed_listing_session(path, next_session)
    current = {"1301": "機械", "1302": "機械", "1303": "機械", "1304": "小売業"}
    result = security(path, ticker="1301", master=fixture_market_master(ASOF, companies(current)))
    assert result["master"] == {
        "name": "1301",
        "market_segment": "プライム",
        "sector_33": "機械",
        "is_common_stock": True,
        "snapshot_date": ASOF.isoformat(),
    }
    assert result["price"]["close"] == pytest.approx(90)
    peer = result["relative"]["sector"]
    assert peer["peer_count"] == 2
    assert peer["peer_median_return_20d"] == pytest.approx(0.3)
    assert peer["relative_return_20d"] == pytest.approx(-0.4)
    assert peer["comparison_start_date"] < peer["comparison_end_date"] == ASOF.isoformat()
    assert result["relative"]["relative_20d"] == pytest.approx(-0.2)

    confirmed = build_market_snapshot(
        sqlite_path=path, asof_date=ASOF, read_current_master=current_reader(current)
    )
    assert confirmed["master_snapshot_date"] == ASOF.isoformat()
    future = current_reader({"1301": "小売業"}, session=next_session)
    too_early = build_market_snapshot(sqlite_path=path, asof_date=ASOF, read_current_master=future)
    assert too_early["master_snapshot_date"] is None
    assert too_early["sectors"] == []
    next_snapshot = build_market_snapshot(
        sqlite_path=path, asof_date=next_session, read_current_master=future
    )
    assert next_snapshot["master_snapshot_date"] == next_session.isoformat()
    assert [sector["sector_33"] for sector in next_snapshot["sectors"]] == ["小売業"]


def test_exact_peer_window_is_shared_but_never_reused_for_a_different_end(tmp_path, monkeypatch):
    path = tmp_path / "market.sqlite"
    tickers = tuple(f"1{i:03}" for i in range(7))
    current = fixture_market_master(ASOF, companies(dict.fromkeys(tickers, "機械")))
    for ticker, end_price in zip(tickers, (75, 100, 100, 125, 150, 125, 200), strict=True):
        end = ASOF - timedelta(days=ticker == tickers[5])
        insert_daily_bars_from_closes(path, ticker, [100] * 21 + [end_price], end_date=end)
    prices = read_price_bars(path, start=date.min, end=ASOF)
    args = dict(sqlite_path=path, asof_date=ASOF)
    prepared = prepare_market_context_from_bars(
        **args,
        master=current,
        bars_by_ticker=prices.items(),
        subjects=tickers,
    )
    calls = 0
    lookup = _Series.price_on

    def tracked(self, day):
        nonlocal calls
        calls += 1
        return lookup(self, day)

    monkeypatch.setattr(_Series, "price_on", tracked)
    contexts = build_security_market_contexts(
        **args,
        tickers=tickers,
        price_bars_by_ticker=prices,
        prepared=prepared,
        calendar=price_calendar({}, as_of=ASOF),
    )
    peers = [contexts[t]["relative"]["sector"] for t in tickers]
    # Exclude only this company, not other members with equal returns. For the
    # earlier endpoint all six peers still had flat prices. No price is carried forward.
    assert [(p["peer_count"], p["peer_median_return_20d"]) for p in peers] == [
        (5, 0.25),
        (5, 0.25),
        (5, 0.25),
        (5, 0),
        (5, 0),
        (6, 0),
        (5, 0),
    ]
    assert peers[5]["comparison_end_date"] == (ASOF - timedelta(days=1)).isoformat()
    assert peers[6]["comparison_end_date"] == ASOF.isoformat()
    assert calls <= 3 * 2 * len(tickers)  # regular → earlier → regular; no per-company read


def test_pinned_current_snapshot_does_not_restore_removed_members(tmp_path):
    path = tmp_path / "market.sqlite"
    bars(path, "1301", 0.1)
    previous_session = ASOF - timedelta(days=1)
    seed_listing_session(path, previous_session)
    seed_listing_session(path, ASOF)
    current = {"1302": "機械"}
    result = security(path, ticker="1301", master=fixture_market_master(ASOF, companies(current)))
    assert result["master"] is None
    assert result["price"]["close"] == pytest.approx(110)
    assert result["relative"]["sector"] is None
    past = build_market_snapshot(
        sqlite_path=path, asof_date=previous_session, read_current_master=current_reader(current)
    )
    assert past["master_snapshot_date"] is None
    assert past["sectors"] == []


def test_snapshot_sector_median_and_self_excluded_peer_median_remain_distinct(tmp_path):
    path = tmp_path / "market.sqlite"
    returns = {"1301": 0.0, "1302": 0.0, "1303": 0.9, "1304": 0.1}
    sectors = {"1301": "機械", "1302": "機械", "1303": "機械", "1304": "小売業"}
    for ticker, ret in returns.items():
        bars(path, ticker, ret)
    seed_listing_session(path, ASOF)
    snapshot = build_market_snapshot(
        sqlite_path=path,
        asof_date=ASOF,
        history_weeks=1,
        read_current_master=current_reader(sectors),
    )
    row = next(item for item in snapshot["sectors"] if item["sector_33"] == "機械")
    assert row["median_return_20d"] == 0.0
    assert row["pct_above_ma20"] == pytest.approx(1 / 3)
    # Own-vs-peers excludes the subject rather than using the whole-sector median.
    own = security(path, ticker="1301", master=fixture_market_master(ASOF, companies(sectors)))
    assert own["relative"]["sector"]["relative_return_20d"] == pytest.approx(-0.45)


def test_null_close_split_factor_adjusts_past_prices_without_future_events(tmp_path):
    path = tmp_path / "market.sqlite"
    bars(path, "1321", 0.0)
    connection = open_connection(path)
    try:
        days = [
            row[0]
            for row in connection.execute(
                "SELECT traded_at FROM jquants_daily_bars ORDER BY traded_at"
            )
        ]
        event = days[-2]
        connection.execute("UPDATE jquants_daily_bars SET close=200 WHERE traded_at < ?", (event,))
        connection.execute(
            "UPDATE jquants_daily_bars SET close=NULL,adjustment_factor=0.5 WHERE traded_at=?",
            (event,),
        )
        connection.commit()
    finally:
        connection.close()
    series = read_price_bars(path, start=ASOF - timedelta(days=90), end=ASOF)["1321"]
    assert [bar.price for bar in series] == [100.0] * 20
    benchmark = prepare_market_context_from_bars(
        sqlite_path=path,
        asof_date=ASOF,
        master=None,
        bars_by_ticker=read_price_bars(path, start=date.min, end=ASOF).items(),
        subjects=("1321",),
    ).benchmark_trend.to_dict()
    assert benchmark["benchmark_return_20d"] is None  # null close isn't a bar
    assert benchmark["benchmark_gap_from_high"] == 0
    assert (
        build_market_snapshot(sqlite_path=path, asof_date=ASOF)["points"][-1][
            "benchmark_return_20d"
        ]
        is None
    )
    price = security(path, ticker="1321")["price"]
    assert price["gap_from_52w_high"] == 0
    assert price["high_low_window"] == {
        "start_date": series[0].traded_at.isoformat(),
        "bar_count": 20,
    }
    assert price["resolved_date"] == ASOF.isoformat()
    assert technical_analysis(path, ticker="1321", as_of=ASOF)["bollinger_20bar"] == {
        "status": "zero_variance",
        "middle_band": 100.0,
        "sigma": 0.0,
        "upper_band": 100.0,
        "lower_band": 100.0,
        "bandwidth": 0.0,
        "percent_b": None,
        "window_bars": 20,
        "window_start_date": days[0],
        "window_end_date": ASOF.isoformat(),
        "z_score": None,
        "position": None,
    }
    earlier = read_price_bars(
        path, start=ASOF - timedelta(days=90), end=date.fromisoformat(days[-3])
    )["1321"]
    assert all(bar.price == 200 for bar in earlier)


@pytest.mark.parametrize(
    ("closes", "status", "z_score", "position"),
    [
        ([], "insufficient_history", None, None),
        ([100] * 19, "insufficient_history", None, None),
        ([100] * 20, "zero_variance", None, None),
        ([100] * 19 + [120], "available", 19**0.5, "above_upper"),
        ([100] * 19 + [80], "available", -(19**0.5), "below_lower"),
        ([100] * 16 + [110] * 4, "available", 2, "within_bands"),
        ([100] * 16 + [90] * 4, "available", -2, "within_bands"),
        ([100] * 19 + [0], "invalid_price", None, None),
        ([100] * 19 + [-1], "invalid_price", None, None),
        ([float("inf")] + [100] * 19, "invalid_price", None, None),
        ([float("nan")] + [100] * 19, "invalid_price", None, None),
    ],
)
def test_bollinger_observed_window_arithmetic(closes, status, z_score, position):
    observed = [
        PriceBar(ASOF - timedelta(days=3 * (len(closes) - i - 1)), value, None)
        for i, value in enumerate(closes)
    ]
    result = bollinger_20bar(observed)
    assert result["status"] == status
    assert result["position"] == position
    assert result["z_score"] == (pytest.approx(z_score) if z_score is not None else None)
    assert result["window_bars"] == len(closes)
    assert result["window_start_date"] == (observed[0].traded_at.isoformat() if observed else None)
    assert result["window_end_date"] == (ASOF.isoformat() if observed else None)


def test_bollinger_uses_last_twenty_observed_bars_and_preserves_stale_dates(tmp_path):
    path = tmp_path / "market.sqlite"
    insert_daily_bars_from_closes(path, "AAAA", [1000] + [100] * 19 + [120], end_date=ASOF)
    original = technical_analysis(path, ticker="AAAA", as_of=ASOF)["bollinger_20bar"]
    assert original["z_score"] == pytest.approx(19**0.5)
    assert original["window_bars"] == 20
    assert original["window_start_date"] == (ASOF - timedelta(days=19)).isoformat()
    assert (
        technical_analysis(path, ticker="AAAA", as_of=ASOF + timedelta(days=2))["bollinger_20bar"]
        == original
    )
    assert (
        technical_analysis(path, ticker="AAAA", as_of=ASOF + timedelta(days=30))["bollinger_20bar"]
        == original
    )
    connection = open_connection(path)
    try:
        connection.execute(
            "INSERT INTO jquants_daily_bars (ticker, traded_at, close, adjustment_factor) "
            "VALUES ('AAAA', ?, 9999, 0.5)",
            ((ASOF + timedelta(days=31)).isoformat(),),
        )
        connection.commit()
    finally:
        connection.close()
    price = security(path)["price"]
    assert technical_analysis(path, ticker="AAAA", as_of=ASOF)["bollinger_20bar"] == original
    assert price["close"] == 120


def test_assessment_cutoff_and_domain_import_do_not_reach_research_or_writers(tmp_path):
    path = tmp_path / "app.sqlite"
    for day, prior in (("2026-07-19", None), ("2026-07-20", "macro-context-2026-07-19-past")):
        identifier = f"macro-context-{day}-" + ("past" if prior is None else "future")
        seed_history(
            path,
            (
                StoredAssessment.from_payload(
                    historical_context_payload(
                        context_id=identifier,
                        as_of=day,
                        published_at=f"{day}T12:00:00+09:00",
                    )
                )
            ).document,
            supersedes=prior,
        )
    selected = latest_assessment(
        path, as_of=date(2026, 7, 19), known_at=datetime(2026, 7, 21, tzinfo=UTC)
    )
    assert selected is not None
    assert selected.document["context_id"] == "macro-context-2026-07-19-past"
    assert (
        assessment_by_id(path, context_id="macro-context-2026-07-20-future").document["as_of"]
        == "2026-07-20"
    )
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import sys
from baibai_engine.machine_analysis.generation.runners.market_reading import reading_snapshot
from baibai_engine.machine_analysis.generation.runners.security_context import build_security_market_contexts
assert not any(name.startswith(("baibai_engine.investment_judgment", "baibai_engine.machine_analysis.screening", "baibai_engine.portfolio", "baibai_engine.data_collection.transport", "baibai_engine.data_collection.acquisition", "baibai_engine.data_collection.providers.jquants.http", "baibai_engine.data_collection.providers.edinet.http", "baibai_engine.data_collection.providers.jpx.http")) for name in sys.modules)
assert "baibai_engine.storage.sqlite.application.write" not in sys.modules
assert "baibai_engine.investment_judgment.market_assessment.service" not in sys.modules
""",
        ],
        check=True,
    )


def test_domain_reads_have_no_network_or_writes_and_missing_stores_stay_absent(
    tmp_path, monkeypatch
):
    market_path, indicators_path, app_path = (
        tmp_path / name for name in ("market.sqlite", "indicators.sqlite", "app.sqlite")
    )
    bars(market_path, "1301", 0.1)
    seed_listing_session(market_path, ASOF)
    connection = initialize_database(indicators_path)
    connection.commit()
    connection.close()
    seed_history(
        app_path,
        (StoredAssessment.from_payload(historical_context_payload())).document,
        supersedes=None,
    )
    paths = (market_path, indicators_path, app_path)
    before = [hashlib.sha256(path.read_bytes()).hexdigest() for path in paths]
    original = sqlite3.connect

    def connect(database, *args, **kwargs):
        memory = database == ":memory:"  # First use builds the schema reference in memory.
        assert memory or "mode=ro" in database
        connection = original(database, *args, **kwargs)

        def authorize(action, _a, _b, _db, _trigger):
            assert action != sqlite3.SQLITE_ATTACH
            assert memory or action not in {
                sqlite3.SQLITE_INSERT,
                sqlite3.SQLITE_UPDATE,
                sqlite3.SQLITE_DELETE,
                sqlite3.SQLITE_CREATE_TABLE,
                sqlite3.SQLITE_DROP_TABLE,
            }
            return sqlite3.SQLITE_OK

        connection.set_authorizer(authorize)
        return connection

    def forbidden(*_args, **_kwargs):
        pytest.fail("Market Context read attempted network I/O")

    monkeypatch.setattr(sqlite3, "connect", connect)
    monkeypatch.setattr(socket, "socket", forbidden)
    assert security(market_path, ticker="1301")["price"] is not None
    snapshot = build_market_snapshot(
        sqlite_path=market_path,
        asof_date=ASOF,
        read_current_master=current_reader({"1301": "機械"}),
    )
    assert snapshot["sectors"]
    assert reading_snapshot(indicators_path, asof=ASOF)["asof"] == ASOF.isoformat()
    selected = latest_assessment(
        app_path, as_of=date(2026, 7, 19), known_at=datetime(2026, 7, 21, tzinfo=UTC)
    )
    assert selected is not None
    assert selected.document["context_id"]
    assert before == [hashlib.sha256(path.read_bytes()).hexdigest() for path in paths]
    missing = tmp_path / "absent.sqlite"
    assert security(missing)["price"] is None
    assert reading_snapshot(missing, asof=ASOF) is None
    assert (
        latest_assessment(missing, as_of=ASOF, known_at=datetime(2026, 7, 21, tzinfo=UTC)) is None
    )
    assert not missing.exists()


def test_security_price_basis_includes_rights_price_adjustments(tmp_path):
    path = tmp_path / "market.sqlite"
    bars(path, "AAAA", 0.0)
    connection = open_connection(path)
    try:
        connection.execute(
            "UPDATE jquants_daily_bars SET close=80,adjustment_factor=0.8,ex_right_type='3' "
            "WHERE ticker='AAAA' AND traded_at=?",
            (ASOF.isoformat(),),
        )
        connection.commit()
    finally:
        connection.close()
    price = security(path)["price"]
    assert price["price_basis"] == "price_adjusted_close"
    assert price["close"] == 80
    assert price["return_20d"] == pytest.approx(0.0)


@pytest.mark.parametrize("reader", ["prices", "snapshot"])
def test_market_context_readers_reject_obsolete_market_schema(tmp_path, reader):
    from baibai_engine.storage.sqlite.source_cache.schema import (
        SQLITE_SCHEMA_VERSION,
        SQLiteSchemaError,
    )

    path = tmp_path / "market.sqlite"
    bars(path, "AAAA", 0.1)
    connection = sqlite3.connect(path)
    try:
        connection.execute(f"PRAGMA user_version = {SQLITE_SCHEMA_VERSION - 1}")
        connection.commit()
    finally:
        connection.close()

    def unexpected_reader(*_args):
        pytest.fail("obsolete store should fail before resolving pinned classification")

    read = (
        partial(read_price_bars, path, start=ASOF - timedelta(days=90), end=ASOF)
        if reader == "prices"
        else partial(
            build_market_snapshot,
            sqlite_path=path,
            asof_date=ASOF,
            read_current_master=unexpected_reader,
        )
    )
    with pytest.raises(SQLiteSchemaError, match="obsolete market SQLite schema"):
        read()
