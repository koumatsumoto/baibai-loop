"""市場共通の指標と個社の観測を分け、訂正後も公開済みの値を保つ。"""

import json
import sqlite3
from contextlib import closing
from copy import deepcopy
from datetime import UTC, date, datetime, timedelta

import pytest
from tests.helpers.financial_native import fixed_empty_financial_input, seed_financial
from tests.helpers.lake_release import market_store
from tests.helpers.master_calendar_native import pinned_jp_listing, seed_listing_session
from tests.helpers.model_generation import materialize_generation, publish_generation
from tests.helpers.r2_store import MemoryR2Store

from baibai_engine.investment_judgment.workflow.generated_inputs import project_generated_inputs
from baibai_engine.machine_analysis.generation.contracts import GenerationMetadata
from baibai_engine.machine_analysis.generation.inputs import read_and_generate_models
from baibai_engine.machine_analysis.generation.query import (
    read_generation,
    read_model_inputs,
    read_research_model_inputs,
)
from baibai_engine.machine_analysis.models.company_financials.metrics.models import (
    DEFAULT_TTM_RULES,
)
from baibai_engine.machine_analysis.models.company_growth.models import InputRelease
from baibai_engine.machine_analysis.models.market_context import activity
from baibai_engine.machine_analysis.screening.policies.discovery import project_discovery_row
from baibai_engine.machine_analysis.screening.policies.technical_discovery import (
    evaluate_technical_strategy,
)
from baibai_engine.storage.snapshots.writer import sealed_sqlite_snapshot
from baibai_jobs.integration.financial_native import model_input

ASOF = date(2026, 10, 23)
AT = datetime(2026, 10, 24, tzinfo=UTC)
TICKERS = ("1001", "1002", "1003")


def source(tmp_path, benchmark_count):
    rows = [
        (ticker, (ASOF - timedelta(days=days)).isoformat(), 100.0, 1000.0)
        for ticker, count in (("1001", 300), ("1002", 5))
        for days in range(2, count + 2)
    ]
    rows.extend(
        ("1321", (ASOF - timedelta(days=days)).isoformat(), 200.0 if days == 230 else 100.0, 1000.0)
        for days in range(1, benchmark_count + 1)
    )
    # Future values cannot turn missing/short current history into a full benchmark.
    rows.append(("1321", (ASOF + timedelta(days=1)).isoformat(), 10000.0, 1000.0))
    path = market_store(tmp_path / "market.sqlite", daily_bars=rows)
    seed_listing_session(path, ASOF)
    return path


def generate(
    path, *, identity="shared", tickers=TICKERS, current_master=None, financial_input=None
):
    with sealed_sqlite_snapshot(sqlite_path=path, mirror_root=path.parent / "lake") as snapshot:
        stream = read_and_generate_models(
            generation_id=identity,
            financial_input=financial_input
            or fixed_empty_financial_input(path.parent / "financial-native", ASOF),
            current_master=current_master or pinned_jp_listing(as_of=ASOF, tickers=tickers),
            market_snapshot=snapshot,
            market_release=InputRelease(release_id="fixed", manifest_sha256="a" * 64),
            economic_input=None,
            as_of=ASOF,
            evaluation_time=AT,
            ttm_rules=DEFAULT_TTM_RULES,
            tickers=tickers,
        )
        return materialize_generation(stream)


@pytest.mark.parametrize("benchmark_count", [0, 5, 300])
def test_common_benchmark_keeps_missingness_dates_and_its_own_lookback(tmp_path, benchmark_count):
    path = source(tmp_path, benchmark_count)
    before = path.read_bytes()
    result = generate(path)
    shared = result.result("market_context", "market")
    benchmark = shared.payload["benchmark_trend"]
    assert shared.calculation_revision == "shared-market-context-v24-sector-member-observation-date"
    assert (
        result.result("market_context", TICKERS[0]).calculation_revision
        == "shared-market-context-v25-special-caution-designation"
    )
    if not benchmark_count:
        assert benchmark is None
    else:
        assert benchmark == {
            "as_of": ASOF.isoformat(),
            "benchmark_ticker": "1321",
            "observation_date": (ASOF - timedelta(days=1)).isoformat(),
            "benchmark_return_20d": None if benchmark_count == 5 else 0.0,
            "benchmark_return_60d": None if benchmark_count == 5 else 0.0,
            "benchmark_gap_from_high": 0.0 if benchmark_count == 5 else -0.5,
            "trend_state": "unknown" if benchmark_count == 5 else "neutral",
        }
    for ticker in TICKERS:
        assert "benchmark_trend" not in result.result("market_context", ticker).payload
    assert (
        result.result("market_context", "1001").payload["price"]["resolved_date"]
        == (ASOF - timedelta(days=2)).isoformat()
    )
    assert result.result("market_context", "1003").payload["price"] is None
    assert (
        generate(path, tickers=("1003",))
        .result("market_context", "market")
        .payload["benchmark_trend"]
        == benchmark
    )
    assert path.read_bytes() == before


def test_generation_excludes_unclassified_from_peers_but_not_market_breadth(tmp_path):
    scope = {
        "1001": ("その他", -0.18),
        "1002": ("その他", 0.45),
        "1003": ("その他製品", 0.06),
        "1004": ("その他製品", -0.04),
        "1005": ("その他金融業", -0.03),
        "1006": ("その他金融業", 0.12),
    }
    days = tuple(ASOF - timedelta(days=i) for i in reversed(range(43)))
    sessions = tuple(day for day in days if day.weekday() < 5)
    changes = {t: change for t, (_, change) in scope.items()} | {"1321": 0.08}
    path = market_store(
        tmp_path / "market.sqlite",
        daily_bars=[
            (t, day.isoformat(), 100 * (1 + change) if day == ASOF else 100, 1000)
            for t, change in changes.items()
            for day in sessions
        ],
    )
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.executemany(
            "INSERT INTO jquants_market_calendar VALUES (?,?)",
            [(d.isoformat(), "1" if d in sessions else "0") for d in days],
        )
        connection.execute(
            "UPDATE jquants_daily_bars SET open=close,high=close,low=close,turnover_value=close*volume"
        )
    pin = pinned_jp_listing(
        as_of=ASOF,
        companies=[(t, t, "プライム", label, "011") for t, (label, _) in scope.items()],
    )
    reported = date(2026, 5, 15)
    rows = [
        {
            "Code": ticker + "0",
            "DiscDate": reported.isoformat(),
            "DiscTime": "15:00:00",
            "DiscNo": f"20260515{ticker}",
            "DocType": "FYFinancialStatements_Consolidated_JP",
            "CurPerType": "FY",
            "CurPerSt": "2025-04-01",
            "CurPerEn": "2026-03-31",
            "CurFYSt": "2025-04-01",
            "CurFYEn": "2026-03-31",
            "Sales": 100,
            "OP": 25,
        }
        for ticker in ("1001", "1003", "1005")
    ]
    store = MemoryR2Store()
    owner = seed_financial(store, tmp_path / "financials", by_day={reported: rows}, received_at=AT)
    fixed = owner.fixed()
    financial = model_input(store, fixed, as_of=ASOF, evaluated_at=AT)
    publication = generate(
        path, tickers=tuple(scope), current_master=pin, financial_input=financial
    )
    assert owner.fixed() == fixed
    assert [json.loads(d.document_payload) for d in financial.documents] == rows
    for ticker, margin, reason in (
        ("1001", None, "sector_unverified"),
        ("1003", 0.25, None),
        ("1005", None, "not_applicable_to_financial_sector"),
    ):
        period = publication.result("company_growth", ticker).payload["periods"][0]
        metrics = next(
            o["metrics"] for o in period["observations"] if o["measurement"] == "reported"
        )
        assert (metrics["sales"]["value"], metrics["operating_profit"]["value"]) == (100, 25)
        assert (metrics["operating_margin"]["value"], metrics["operating_margin"]["reason"]) == (
            margin,
            reason,
        )
    unknown = publication.result("market_context", "1001").payload
    assert unknown["master"]["sector_33"] == "その他"
    assert unknown["relative"]["sector"] is None
    assert unknown["price"]["close"] == pytest.approx(82)
    assert unknown["price_path_relative"]["comparisons"]["R20"]["relative_return"] == pytest.approx(
        -0.26
    )
    for ticker, label, peer_return, gap in (
        ("1003", "その他製品", -0.04, 0.10),
        ("1005", "その他金融業", 0.12, -0.15),
    ):
        peer = publication.result("market_context", ticker).payload["relative"]["sector"]
        assert peer["sector_33"] == label
        assert peer["peer_count"] == 1
        assert peer["peer_median_return_20d"] == pytest.approx(peer_return)
        assert peer["relative_return_20d"] == pytest.approx(gap)
    market = publication.result("market_context", "market").payload["market"]
    assert {row["sector_33"] for row in market["sectors"]} == {"その他製品", "その他金融業"}
    assert all(row["ticker_count"] == 2 for row in market["sectors"])
    assert market["points"][-1]["breadth_sample_size"] == len(scope)


def test_shared_benchmark_survives_correction_and_detached_l3_read(tmp_path):
    path = source(tmp_path, 300)
    current = generate(path)
    benchmark = current.result("market_context", "market").payload["benchmark_trend"]
    runs = tmp_path / "runs.sqlite"
    publish_generation(current, path=runs)
    assert read_generation(current.generation_id, path=runs) == current
    saved = read_research_model_inputs(current.generation_id, targets=("1001",), path=runs)
    encoded = saved.model_dump_json()
    projected = project_generated_inputs(saved)
    assert "benchmark_trend" not in projected["securities"]["1001"]["models"]["market_context"]
    assert (
        projected["shared_subjects"]["market"]["models"]["market_context"]["benchmark_trend"]
        == benchmark
    )
    # The literal subject reader must not silently supplement another subject or latest state.
    direct = read_model_inputs(current.generation_id, subjects=("1001",), path=runs)
    assert direct.result("market_context", "market") is None
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(
            "UPDATE jquants_daily_bars SET close=80 WHERE ticker='1321' AND traded_at=?",
            ((ASOF - timedelta(days=1)).isoformat(),),
        )
    corrected = generate(path, identity="corrected")
    changed = corrected.result("market_context", "market").payload["benchmark_trend"]
    assert changed["benchmark_return_20d"] == pytest.approx(-0.2)
    assert changed["benchmark_gap_from_high"] == pytest.approx(-0.6)
    publish_generation(corrected, path=runs)
    assert (
        read_research_model_inputs(
            current.generation_id, targets=("1001",), path=runs
        ).model_dump_json()
        == encoded
    )
    path.unlink()
    runs.unlink()
    assert project_generated_inputs(saved) == projected
    assert saved.model_dump_json() == encoded


def activity_source(tmp_path, tickers=("1001",)):
    calendar = {
        ASOF - timedelta(days=n): (ASOF - timedelta(days=n)).weekday() < 5 for n in range(100)
    }
    dates = sorted(day for day, business in calendar.items() if business)[-61:]
    rows = [
        (ticker, day.isoformat(), 98.0 if day == dates[-2] else 100.0, 1000.0)
        for ticker in (*tickers, "1321", "1306")
        for day in dates
    ]
    rows.append(("1001", (ASOF + timedelta(days=1)).isoformat(), 1e6, 1e6))
    path = market_store(tmp_path / "market.sqlite", daily_bars=rows)
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.executemany(
            "INSERT INTO jquants_market_calendar(day, holiday_division) VALUES (?,?)",
            [(day.isoformat(), "1" if business else "0") for day, business in calendar.items()],
        )
        connection.execute("UPDATE jquants_daily_bars SET turnover_value=100000")
        connection.execute(
            "UPDATE jquants_daily_bars SET turnover_value=1000000 WHERE ticker='1001' AND traded_at=?",
            (ASOF.isoformat(),),
        )
    return path, dates


@pytest.mark.parametrize(
    ("close", "excess", "match"), [(100.6, -0.001, False), (100.7, 0, False), (100.8, 0.001, True)]
)
def test_exact_benchmark_ties_do_not_create_a_technical_match(tmp_path, close, excess, match):
    path, _ = activity_source(tmp_path)
    ticker = "1001"
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("UPDATE jquants_daily_bars SET close=close*200 WHERE ticker='1321'")
        connection.executemany(
            "UPDATE jquants_daily_bars SET close=? WHERE ticker=? AND traded_at=?",
            [(close, ticker, ASOF.isoformat()), (20140, "1321", ASOF.isoformat())],
        )
        connection.execute(
            "UPDATE jquants_daily_bars SET open=close,high=close,low=close,turnover_value=100000"
        )
    result = generate(
        path,
        tickers=(ticker,),
        current_master=pinned_jp_listing(
            as_of=ASOF, companies=[(ticker, "Test", "プライム", "食料品", "011")]
        ),
    )
    market = result.result("market_context", ticker).payload
    comparison = market["price_path_relative"]["comparisons"]["R20"]
    assert comparison["status"] == "available"
    technical = result.result("technical_analysis", ticker).payload
    decision = evaluate_technical_strategy(technical, market, as_of=ASOF)
    assert decision.price_ready
    assert (decision.state == "matched") is match
    assert comparison["relative_return"] == pytest.approx(excess, abs=0 if excess == 0 else 1e-14)
    # 別の経路で常に候補になる例では、短期回復だけで候補を増やす誤りを検出できない。
    without_recovery = deepcopy(technical)
    short = without_recovery["price_path"]["observations"]["R20"]["path_statistics"]
    assert short["drawdown_episodes"]["latest_recovered"] is not None
    short["drawdown_episodes"]["latest_recovered"] = None
    assert evaluate_technical_strategy(without_recovery, market, as_of=ASOF) == decision


def test_market_directions_are_prepared_once_across_issuer_batches(tmp_path, mocker):
    tickers = tuple(str(i) for i in range(1001, 1066))
    path, dates = activity_source(tmp_path, tickers)
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(
            "UPDATE jquants_daily_bars SET open=102,high=102,low=102,close=102 "
            "WHERE ticker=? AND traded_at=?",
            (tickers[-1], dates[-2].isoformat()),
        )
    returns = mocker.spy(activity, "_returns")
    directions = mocker.spy(activity, "_Direction")
    result = generate(path, tickers=tickers)
    for ticker in (tickers[0], tickers[-1]):
        market = result.result("market_context", ticker).payload
        conditions = market["relative"]["market_conditioned_60d"]["benchmarks"]
        for key in ("1321", "1306"):
            expected = 1000000 if ticker == "1001" else 100000
            observed = conditions[key]
            assert observed["turnover"]["up"]["mean_yen"] == expected
            assert observed["flat_market_days"] == 58
            assert observed["down"]["benchmark_mean_return"] == -0.02
            assert observed["down"]["mean_excess_return"] == (0 if ticker == "1001" else 0.04)
            joint = observed["down_own_direction_turnover"]
            assert joint["own_up"]["days"] == (0 if ticker == "1001" else 1)
    assert returns.call_count == len(tickers) + 2
    assert directions.call_count == 4  # Two directions for each ETF, not each company.


def test_fixed_prices_feed_activity_and_recovery_and_survive_detached_l3_read(tmp_path):
    path, dates = activity_source(tmp_path)
    before = path.read_bytes()
    result = generate(path, tickers=("1001",))
    market = result.result("market_context", "1001").payload
    conditional = market["relative"]["market_conditioned_60d"]
    assert conditional["window_end_date"] == ASOF.isoformat()
    for ticker in ("1321", "1306"):
        comparison = conditional["benchmarks"][ticker]
        assert comparison["status"] == "available"
        assert comparison["down"]["days"] == 1
        assert comparison["down"]["mean_excess_return"] == 0
        turnover = comparison["turnover"]
        assert turnover["market_direction_status"] == "available"
        assert turnover["down"]["days"] == turnover["down"]["valid_turnover_days"] == 1
        assert turnover["down"]["mean_yen"] == turnover["down"]["median_yen"] == 100000
        assert turnover["up"]["mean_yen"] == turnover["up"]["median_yen"] == 1000000
        joint = comparison["down_own_direction_turnover"]
        assert joint["own_up"]["days"] == 0
        assert joint["own_nonpositive"]["mean_yen"] == 100000
    assert market["price"]["turnover_activity_20d"]["current_to_prior_mean_ratio"] == 10
    technical = result.result("technical_analysis", "1001").payload
    episodes = technical["price_path"]["observations"]["G60"]["path_statistics"][
        "drawdown_episodes"
    ]
    assert episodes["current"] is None
    assert episodes["latest_recovered"]["peak_date"] == dates[-3].isoformat()
    assert episodes["latest_recovered"]["trough_date"] == dates[-2].isoformat()
    assert episodes["latest_recovered"]["recovery_date"] == ASOF.isoformat()
    short = technical["price_path"]["observations"]["R20"]["path_statistics"]
    assert short["status"] == "available"
    assert short["drawdown_episodes"]["latest_recovered"]["recovery_date"] == ASOF.isoformat()
    assert short["drawdown_episodes"]["latest_recovered"]["trough_date"] == dates[-2].isoformat()
    assert path.read_bytes() == before
    runs = tmp_path / "runs.sqlite"
    publish_generation(result, path=runs)
    fixed = read_research_model_inputs(result.generation_id, targets=("1001",), path=runs)
    encoded = fixed.model_dump_json()
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("UPDATE jquants_daily_bars SET close=100 WHERE ticker='1001'")
    corrected = generate(path, identity="corrected", tickers=("1001",))
    observations = corrected.result("technical_analysis", "1001").payload["price_path"][
        "observations"
    ]
    for key in ("R20", "G60"):
        assert observations[key]["path_statistics"]["drawdown_episodes"] == {
            "current": None,
            "latest_recovered": None,
        }
    # 回復過程は調査の材料であり、他の観測が同じなら探索候補は変わらない。
    changed = deepcopy(technical)
    changed["price_path"]["observations"]["R20"]["path_statistics"] = observations["R20"][
        "path_statistics"
    ]
    metadata = GenerationMetadata.model_validate(result.model_dump(exclude={"models"}))
    models = tuple(m for m in result.models if m.subject == "1001")
    changed_models = tuple(
        m.model_copy(update={"payload": changed}) if m.model_id == "technical_analysis" else m
        for m in models
    )
    assert project_discovery_row("1001", models=models, metadata=metadata) == project_discovery_row(
        "1001", models=changed_models, metadata=metadata
    )
    assert (
        read_research_model_inputs(
            result.generation_id, targets=("1001",), path=runs
        ).model_dump_json()
        == encoded
    )
    path.unlink()
    runs.unlink()
    projected = project_generated_inputs(fixed)["securities"]["1001"]["models"]
    assert projected["market_context"] == market
    assert projected["technical_analysis"] == technical
    assert fixed.model_dump_json() == encoded


@pytest.mark.parametrize("missing_close", ["previous", "current", "all"])
@pytest.mark.parametrize("turnover", [0.0, 100000.0])
def test_generation_keeps_valid_turnover_independent_of_missing_own_closes(
    tmp_path, missing_close, turnover
):
    path, dates = activity_source(tmp_path)
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(
            "UPDATE jquants_daily_bars SET turnover_value=? WHERE ticker='1001'", (turnover,)
        )
        if missing_close == "all":
            connection.execute("UPDATE jquants_daily_bars SET close=NULL WHERE ticker='1001'")
        else:
            connection.execute(
                "UPDATE jquants_daily_bars SET close=NULL WHERE ticker='1001' AND traded_at=?",
                ((dates[-2] if missing_close == "previous" else dates[-1]).isoformat(),),
            )
    result = generate(path, tickers=("1001",))
    market = result.result("market_context", "1001").payload
    observed_value = None if turnover == 0 else turnover
    for benchmark in market["relative"]["market_conditioned_60d"]["benchmarks"].values():
        assert benchmark["unavailable_reason"] == "incomplete_price_window"
        for direction in ("up", "down"):
            observed = benchmark["turnover"][direction]
            assert observed["status"] == ("unavailable" if observed_value is None else "available")
            assert observed["days"] == 1
            assert observed["valid_turnover_days"] == (0 if observed_value is None else 1)
            assert observed["mean_yen"] == observed["median_yen"] == observed_value
    activity = market["price"]["turnover_activity_20d"]
    assert activity["prior_valid_days"] == (0 if observed_value is None else 20)
    assert activity["current_yen"] == activity["prior_mean_yen"] == observed_value
    assert activity["unavailable_reason"] == (
        "incomplete_turnover_window" if observed_value is None else None
    )
    if missing_close == "all" or observed_value is None:
        assert set(market["price"]) == {"turnover_activity_20d"}
        assert set(market["relative"]) == {"market_conditioned_60d"}
        assert result.result("technical_analysis", "1001").payload["history_end_date"] is None


@pytest.mark.parametrize("turnover", [None, -1.0, float("inf"), "absent"])
def test_generation_does_not_fill_missing_turnover_or_erase_independent_prices(tmp_path, turnover):
    path, dates = activity_source(tmp_path)
    with closing(sqlite3.connect(path)) as connection, connection:
        if turnover == "absent":
            connection.execute(
                "DELETE FROM jquants_daily_bars WHERE ticker='1001' AND traded_at=?",
                (dates[-2].isoformat(),),
            )
        else:
            connection.execute(
                "UPDATE jquants_daily_bars SET turnover_value=? WHERE ticker='1001' AND traded_at=?",
                (turnover, dates[-2].isoformat()),
            )
    result = generate(path, tickers=("1001",))
    market = result.result("market_context", "1001").payload
    for benchmark in market["relative"]["market_conditioned_60d"]["benchmarks"].values():
        assert benchmark["status"] == ("unavailable" if turnover == "absent" else "available")
        down = benchmark["turnover"]["down"]
        assert down["unavailable_reason"] == "missing_or_invalid_turnover"
        assert down["valid_turnover_days"] == 0
        assert down["mean_yen"] is down["median_yen"] is None
        assert benchmark["turnover"]["up"]["mean_yen"] == 1000000
    activity = market["price"]["turnover_activity_20d"]
    assert activity["prior_valid_days"] == 19
    assert activity["unavailable_reason"] == "incomplete_turnover_window"
    assert activity["current_yen"] == 1000000


def test_turnover_uses_the_sealed_source_and_not_future_values_or_live_corrections(tmp_path):
    path, dates = activity_source(tmp_path)
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(
            "UPDATE jquants_daily_bars SET close=NULL WHERE ticker='1001' AND traded_at=?",
            (dates[-2].isoformat(),),
        )
        connection.execute(
            "UPDATE jquants_daily_bars SET turnover_value=1e12 WHERE traded_at>?",
            (ASOF.isoformat(),),
        )
    with sealed_sqlite_snapshot(sqlite_path=path, mirror_root=tmp_path / "lake") as snapshot:
        with closing(sqlite3.connect(path)) as connection, connection:
            connection.execute("UPDATE jquants_daily_bars SET turnover_value=777000")
        result = materialize_generation(
            read_and_generate_models(
                generation_id="sealed",
                current_master=pinned_jp_listing(as_of=ASOF, tickers=("1001",)),
                financial_input=fixed_empty_financial_input(tmp_path / "financial-native", ASOF),
                market_snapshot=snapshot,
                market_release=InputRelease(release_id="fixed", manifest_sha256="a" * 64),
                economic_input=None,
                as_of=ASOF,
                evaluation_time=AT,
                ttm_rules=DEFAULT_TTM_RULES,
                tickers=("1001",),
            )
        )
    market = result.result("market_context", "1001").payload
    assert (
        market["relative"]["market_conditioned_60d"]["benchmarks"]["1321"]["turnover"]["down"][
            "mean_yen"
        ]
        == 100000
    )
    assert market["price"]["turnover_activity_20d"]["current_to_prior_mean_ratio"] == 10
    assert market["price"]["turnover_activity_20d"]["current_date"] == ASOF.isoformat()
    corrected = generate(path, identity="corrected", tickers=("1001",))
    assert (
        corrected.result("market_context", "1001").payload["price"]["turnover_activity_20d"][
            "current_to_prior_mean_ratio"
        ]
        == 1
    )


def test_turnover_alone_survives_detached_read_without_inventing_a_price(tmp_path):
    path, _ = activity_source(tmp_path)
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("UPDATE jquants_daily_bars SET close=NULL WHERE ticker='1001'")
    current = generate(path, tickers=("1001",))
    runs = tmp_path / "runs.sqlite"
    publish_generation(current, path=runs)
    saved = read_research_model_inputs(current.generation_id, targets=("1001",), path=runs)
    encoded = saved.model_dump_json()
    path.unlink()
    runs.unlink()
    market = project_generated_inputs(saved)["securities"]["1001"]["models"]["market_context"]
    assert set(market["price"]) == {"turnover_activity_20d"}
    assert market["price"]["turnover_activity_20d"]["current_to_prior_mean_ratio"] == 10
    assert set(market["relative"]) == {"market_conditioned_60d"}
    assert saved.model_dump_json() == encoded


def test_sma75_fixed_generation_survives_correction(tmp_path):
    path = source(tmp_path, 300)
    current = generate(path, tickers=("1001",))
    technical = current.result("technical_analysis", "1001")
    revision = "sma20-50-75-200-bb20-wilder-rsi14-price-path-v6"
    assert technical.calculation_revision == technical.payload["calculation_revision"] == revision
    assert technical.payload["moving_averages"]["sma_75bar"] == {
        "status": "available",
        "window_bars": 75,
        "window_start_date": (ASOF - timedelta(days=76)).isoformat(),
        "window_end_date": (ASOF - timedelta(days=2)).isoformat(),
        "value": 100.0,
        "gap_ratio": 0.0,
    }
    runs = tmp_path / "runs.sqlite"
    publish_generation(current, path=runs)
    fixed = read_research_model_inputs(current.generation_id, targets=("1001",), path=runs)
    encoded = fixed.model_dump_json()
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(
            "UPDATE jquants_daily_bars SET close=80 WHERE ticker='1001' AND traded_at=?",
            ((ASOF - timedelta(days=2)).isoformat(),),
        )
    corrected = generate(path, identity="corrected", tickers=("1001",))
    assert corrected.result("technical_analysis", "1001").payload["moving_averages"]["sma_75bar"][
        "value"
    ] == pytest.approx((74 * 100 + 80) / 75)
    assert (
        read_research_model_inputs(
            current.generation_id, targets=("1001",), path=runs
        ).model_dump_json()
        == encoded
    )
    path.unlink()
    runs.unlink()
    projected = project_generated_inputs(fixed)["securities"]["1001"]
    assert projected["calculation_revisions"]["technical_analysis"] == revision
    assert projected["models"]["technical_analysis"] == technical.payload
    assert fixed.model_dump_json() == encoded


def test_calendar_volatility_keeps_observed_and_missing_closes_distinct_after_correction(tmp_path):
    path, dates = activity_source(tmp_path)
    complete = generate(path, identity="complete", tickers=("1001",))
    complete_price = complete.result("market_context", "1001").payload["price"]
    assert complete_price["realized_vol_20d"] > 0
    assert complete_price["realized_vol_20d_context"]["window_start_date"] == dates[-21].isoformat()
    assert complete_price["realized_vol_20d_context"]["valid_close_count"] == 21
    # Twenty observed returns still exist, but one common session has no close.
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(
            "UPDATE jquants_daily_bars SET close=NULL WHERE ticker='1001' AND traded_at=?",
            (dates[-2].isoformat(),),
        )
    current = generate(path, identity="current", tickers=("1001",))
    price = current.result("market_context", "1001").payload["price"]
    assert price["realized_vol_20d"] is None
    assert price["realized_vol_20d_context"]["unavailable_reason"] == "incomplete_close_window"
    assert price["realized_vol_20d_context"]["valid_close_count"] == 20
    assert price["return_20d"] == 0.0
    runs = tmp_path / "runs.sqlite"
    fixed = []
    for result in (complete, current):
        publish_generation(result, path=runs)
        assert read_generation(result.generation_id, path=runs) == result
        fixed.append(read_research_model_inputs(result.generation_id, targets=("1001",), path=runs))
    encoded = [item.model_dump_json() for item in fixed]
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("UPDATE jquants_daily_bars SET close=100 WHERE ticker='1001'")
    correction = generate(path, identity="corrected", tickers=("1001",))
    assert correction.result("market_context", "1001").payload["price"]["realized_vol_20d"] == 0.0
    publish_generation(correction, path=runs)
    for item, before in zip(fixed, encoded, strict=True):
        assert (
            read_research_model_inputs(
                item.generation_id, targets=("1001",), path=runs
            ).model_dump_json()
            == before
        )
    path.unlink()
    runs.unlink()
    shown = [
        project_generated_inputs(item)["securities"]["1001"]["models"]["market_context"]["price"]
        for item in fixed
    ]
    assert shown == [complete_price, price]
    assert [item.model_dump_json() for item in fixed] == encoded
