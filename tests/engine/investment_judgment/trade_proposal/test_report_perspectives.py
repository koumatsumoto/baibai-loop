from copy import deepcopy
from datetime import date, timedelta

import pytest

from baibai_engine.investment_judgment.trade_proposal.report_perspectives import (
    MODELS,
    estimate_missing,
)
from baibai_engine.machine_analysis.models.market_context.security import (
    calculate_security_market_context,
)
from baibai_engine.machine_analysis.models.technical_analysis.generation import (
    generate_technical_analysis,
)
from baibai_engine.machine_analysis.observations.prices.price_models import PriceBar
from baibai_engine.machine_analysis.observations.prices.price_observation import price_calendar

DAY = "2026-10-20"
CUT = DAY + "T15:00:00+09:00"
EARLIER = DAY + "T05:00:00Z"
LATE = DAY + "T06:00:01Z"
HASH = "a" * 64


def _sel(version=5):
    return {
        "schema_version": version,
        "targets": [{"ticker": "1234"}],
        "research_as_of": DAY,
        "input_known_at": CUT,
        "inputs": {
            "screening_published_at": EARLIER,
            "generation": {
                "as_of": DAY,
                "evaluation_time": EARLIER,
                "generation_id": "frozen",
                "subject_plan": {"1234": {"related_subjects": []}},
                "models": [],
            },
        },
    }


def _put(s, key, payload, subject="1234"):
    s["inputs"]["generation"]["models"].append(
        {"model_id": key, "subject": subject, "payload": payload}
    )


def _estimate(s, ticker="1234", recorded=frozenset()):
    result = estimate_missing(s, ticker=ticker, recorded=set(recorded), selection_sha256=HASH)
    return None if result is None else {r["model"]: r for r in result["rows"]}


def _external(*, when=EARLIER, ticker="1234", value=100.0):
    return {
        "ticker": ticker,
        "model_valuations": [
            {
                "inputs": {
                    "latest": {
                        "ticker": ticker,
                        "currency": "JPY",
                        "unit": "JPY/share",
                        "fetched_at_utc": when,
                        "snapshot_date": DAY,
                        "per_company_forecast": value,
                        "per_company_forecast_origin": "外部社モデル",
                        "source_url": "https://scouter.monex.co.jp/report/theoryDps/1234",
                    }
                }
            }
        ],
    }


def _technical(ticker="1234"):
    return {
        "ticker": ticker,
        "moving_averages": {
            "sma_20bar": {
                "status": "available",
                "window_end_date": "2026-10-19",
                "gap_ratio": -0.09,
            }
        },
        "price_momentum": {"status": "available", "end_date": "2026-09-17", "value": 0.115},
    }


def test_sparse_issuer_report_names_observed_closes_not_exchange_sessions():
    end = date.fromisoformat(DAY)
    days = [end - timedelta(weeks=offset) for offset in reversed(range(61))]
    bars = [PriceBar(day, 125.0 if day == end else 100.0, None) for day in days]
    s = _sel()
    market = calculate_security_market_context(
        ticker="1234",
        bars=bars,
        calendar=price_calendar({}, as_of=end),
        master=None,
        benchmark_ticker="1321",
        benchmark_prices={},
        peer_returns=(),
    )
    _put(s, "market_context", market)
    fallback = _estimate(s)["technical_analysis"]
    assert fallback["assessment"] == "supportive"
    assert "終値・20本前比 +25.0%" in fallback["summary"]
    assert "終値・60本前比 +25.0%" in fallback["summary"]

    technical = generate_technical_analysis(bars, ticker="1234", as_of=end, trading_dates=days)
    _put(s, "technical_analysis", technical)
    primary = _estimate(s)["technical_analysis"]
    assert primary["assessment"] == "supportive"
    assert "終値20本の移動平均からの乖離 +23.5%" in primary["summary"]


def test_only_one_missing_perspective_reads_its_model_once(monkeypatch):
    from baibai_engine.investment_judgment.trade_proposal import report_perspectives

    fixed = _sel()
    _put(fixed, "external_assessment", _external())
    reads = []
    model = report_perspectives._FixedTarget.model

    def observe(target, key, subject):
        reads.append((key, subject))
        return model(target, key, subject)

    monkeypatch.setattr(report_perspectives._FixedTarget, "model", observe)
    rows = _estimate(fixed, recorded=set(MODELS) - {"external_assessment"})
    assert set(rows) == {"external_assessment"}
    assert rows["external_assessment"]["assessment"] == "context_only"
    # The optional EPS note and the missing perspective share this one fixed input.
    assert reads == [("external_assessment", "1234")]


def test_exact_scope_clock_and_author_priority_without_a_latest_fallback():
    s = _sel()
    _put(s, "external_assessment", _external())
    _put(s, "technical_analysis", _technical())
    rows = _estimate(s, recorded={"company_growth"})
    assert set(rows) == {
        "company_financials",
        "market_context",
        "external_assessment",
        "technical_analysis",
    }
    assert rows["external_assessment"]["assessment"] == "context_only"
    assert rows["external_assessment"]["source_url"].startswith("https://scouter.monex.co.jp/")
    assert "外部試算（PER方式、利益は発行会社の予想）" in rows["external_assessment"]["summary"]
    assert rows["technical_analysis"]["assessment"] == "mixed"
    assert "2026-09-17" in rows["technical_analysis"]["summary"]
    assert _estimate(s, "0000") is None
    assert _estimate(s, recorded=set(MODELS)) is None
    for target, key in [
        (s["inputs"], "screening_published_at"),
        (s["inputs"]["generation"], "evaluation_time"),
    ]:
        previous = target[key]
        target[key] = LATE
        assert _estimate(s) is None
        target[key] = previous


@pytest.mark.parametrize(
    ("payload", "subject"),
    [
        (_external(when=LATE), "1234"),
        (_external(ticker="5678"), "1234"),
        (_external(), "5678"),
        (_external(value=True), "1234"),
        (_external(value=float("nan")), "1234"),
    ],
)
def test_other_subject_future_receipt_and_invalid_values_are_not_evidence(payload, subject):
    s = _sel()
    _put(s, "external_assessment", payload, subject)
    row = _estimate(s)["external_assessment"]
    assert row["assessment"] == "insufficient"
    assert row["observed_on"] is None


@pytest.mark.parametrize("version", [2, 3, 4])
def test_retired_selection_formats_do_not_decorate_reports(version):
    s = _sel(version)
    _put(s, "technical_analysis", _technical())
    _put(s, "external_assessment", _external())
    assert _estimate(s) is None


def test_quarter_growth_is_difference_not_ratio_recovery_and_no_cherry_picking():
    s = _sel()
    p = {
        "ticker": "1234",
        "metric_units": {"sales": "JPY", "operating_profit": "JPY"},
        "periods": [{"period_end": "2026-09-30"}],
        "changes": [],
    }
    for metric, prior, current in (("sales", 200e6, 100e6), ("operating_profit", -20e6, 60e6)):
        p["changes"].append(
            {
                "measurement": "quarter",
                "metric": metric,
                "comparison": "year_over_year",
                "to_end": "2026-09-30",
                "from_end": "2025-09-30",
                "to_value": current,
                "from_value": prior,
                "difference": current - prior,
                "reason": "nonpositive_base" if prior < 0 else None,
            }
        )
    _put(s, "company_growth", p)
    r = _estimate(s)["company_growth"]
    assert r["assessment"] == "mixed"
    assert "-0.20→0.60億円" in r["summary"]
    p["periods"].append({"period_end": "2026-10-10"})
    assert _estimate(s)["company_growth"]["assessment"] == "insufficient"


def test_macro_and_peer_prices_remain_observations_without_filling_research_perspectives():
    s = _sel()
    p = {
        "master": {"sector_33": "合成業"},
        "relative": {
            "sector": {
                "sector_33": "合成業",
                "peer_count": 10,
                "peer_median_return_20d": 0,
                "comparison_start_date": "2026-09-17",
                "comparison_end_date": "2026-10-19",
            }
        },
    }
    _put(s, "market_context", p)
    m = {
        "series_id": "jp.cpi.core_yoy",
        "unit": "percent",
        "frequency": "monthly",
        "geography": "japan",
        "observed_at": "2026-08-01",
        "vintage_at": EARLIER,
        "latest_value": 3.0,
        "stale": False,
    }
    _put(
        s,
        "market_context",
        {
            "market": {
                "benchmark_ticker": "1321",
                "points": [
                    {
                        "observation_date": "2026-10-19",
                        "benchmark_return_20d": 0.0,
                        "benchmark_return_60d": 0.0,
                    }
                ],
            },
            "reading": {"series": [m]},
        },
        "market",
    )
    r = _estimate(s)
    assert r["market_context"]["assessment"] == "context_only"
    assert "1321の終値・20本前比 +0.0%" in r["market_context"]["summary"]
    assert "市場全体の方向" not in r["market_context"]["summary"]
    assert "2026年08月" in r["market_context"]["summary"]
    assert "3%" in r["market_context"]["summary"]
    assert "市場環境：reading.series / jp.cpi.core_yoy" in r["market_context"]["evidence"]
    assert r["market_context"]["observed_on"] == date(2026, 10, 19)  # Benchmark's date.
    assert r["technical_analysis"]["assessment"] == "context_only"  # Peers alone set no direction.
    assert "中央値 +0.0%" in r["technical_analysis"]["summary"]
    assert "ポイント" not in r["technical_analysis"]["summary"]
    assert not {"industry_trends", "social_trends"} & r.keys()
    # The financial/macro price inputs are retained; the projections cannot change the Selection.
    before = deepcopy(s)
    _put(s, "technical_analysis", _technical())
    with_own_price = deepcopy(s)
    r = _estimate(s)
    assert r["technical_analysis"]["assessment"] == "mixed"
    assert "2026-09-17〜2026-10-19" in r["technical_analysis"]["summary"]
    assert "直近1か月を除く12か月モメンタム" in r["technical_analysis"]["summary"]
    assert "売買" not in r["technical_analysis"]["summary"]
    assert s == with_own_price
    assert s["inputs"]["generation"]["models"][:-1] == before["inputs"]["generation"]["models"]
    # Recorded judgments are never supplemented, and the macro/peer measures cannot fill their gaps.
    r = _estimate(s, recorded={"market_context", "technical_analysis"})
    assert set(r) == {"company_financials", "company_growth", "external_assessment"}
    p["master"]["sector_33"] = "他業種"
    m["vintage_at"] = LATE
    r = _estimate(s)
    assert "2026年08月" not in r["market_context"]["summary"]
    assert "中央値" not in r["technical_analysis"]["summary"]
    assert not {"industry_trends", "social_trends"} & r.keys()
    assert _estimate(s, recorded=set(r)) is None


@pytest.mark.parametrize(("short", "long"), [(-0.025, -0.13), (0.023, -0.13), (0.0, 0.0)])
def test_market_proxy_keeps_fixed_values_without_a_second_judgment(short, long):
    s = _sel()
    point = {
        "observation_date": "2026-10-19",
        "benchmark_return_20d": short,
        "benchmark_return_60d": long,
    }
    later = {**point, "observation_date": "2026-10-21", "benchmark_return_20d": 0.95}
    _put(s, "market_context", {"market": {"benchmark_ticker": "another", "points": [later]}})
    records = [point, later, {**point, "date": "2026-10-21"}]
    _put(s, "market_context", {"market": {"benchmark_ticker": "1321", "points": records}}, "market")
    chart = estimate_missing(s, ticker="1234", recorded=set(), selection_sha256=HASH)
    row = next(row for row in chart["rows"] if row["model"] == "market_context")
    assert row == {
        "model": "market_context",
        "assessment": "context_only",
        "summary": (
            f"市場代理1321の終値・20本前比 {short:+.1%}、市場代理1321の終値・60本前比 {long:+.1%}。"
            "この代理の価格変化です。他の指数や個社が同じ方向・幅で動くとは限りません。"
        ),
        "evidence": "市場環境：market.points / benchmark_return_20d・60d",
        "observed_on": date(2026, 10, 19),
        "source_url": None,
    }
    assert chart["input_known_at"].isoformat() == CUT
    assert chart["selection_sha256"] == HASH
    assert chart["generation_id"] == "frozen"
    assert len(chart["rows"]) == 5
    assert _estimate(s, recorded={"market_context"}) == {
        r["model"]: r for r in chart["rows"] if r["model"] != "market_context"
    }
    # Equal-date ambiguity stays missing and is never turned into a neutral observer.
    records.append(dict(point))
    assert _estimate(s)["market_context"]["assessment"] == "insufficient"


@pytest.mark.parametrize(("excess", "shown"), [(0.0, "+0.0"), (-0.016, "-1.6")])
def test_sector_gap_uses_its_recorded_endpoints_not_the_market_calendar(excess, shown):
    s = _sel()
    # A thinly traded company's 20 observed price differences can span much longer.
    _put(
        s,
        "market_context",
        {
            "master": {"sector_33": "その他製品"},
            "price_path_relative": {
                "comparisons": {"R20": {"comparison_start_date": "2026-09-17", "own_return": 0.5}}
            },
            "relative": {
                "sector": {
                    "sector_33": "その他製品",
                    "peer_count": 3,
                    "peer_median_return_20d": -0.02,
                    "relative_return_20d": excess,
                    "comparison_start_date": "2026-08-17",
                    "comparison_end_date": "2026-10-19",
                }
            },
        },
    )
    row = _estimate(s)["technical_analysis"]
    assert row["assessment"] == "context_only"
    assert "2026-08-17〜2026-10-19" in row["summary"]
    assert "20立会" not in row["summary"]
    assert "市場で見るその他製品" in row["summary"]
    assert "自社を除く3社" in row["summary"]
    assert "中央値 -2.0%" in row["summary"]
    assert f"（自社の騰落−同業中央値）は{shown}ポイント" in row["summary"]


@pytest.mark.parametrize("sector", ["その他", "0"])
def test_unclassified_saved_sector_is_not_same_industry_evidence(sector):
    s = _sel()
    _put(s, "technical_analysis", _technical())
    before = _estimate(s)["technical_analysis"]
    assert before["assessment"] == "mixed"
    _put(
        s,
        "market_context",
        {
            "master": {"sector_33": sector},
            "relative": {
                "sector": {
                    "sector_33": sector,
                    "peer_count": 3,
                    "peer_median_return_20d": 0.2,
                    "relative_return_20d": -0.2,
                    "comparison_start_date": "2026-08-17",
                    "comparison_end_date": "2026-10-19",
                }
            },
        },
    )
    saved_selection = deepcopy(s)
    assert _estimate(s)["technical_analysis"] == before
    assert s == saved_selection


def test_current_report_uses_only_current_financial_model_without_summing_duplicates():
    s = _sel()
    fin = {
        "earnings_price": {
            "price_date": "2026-10-19",
            "profit_ttm_yen": -25e6,
            "earnings_yield": -0.05,
        }
    }
    _put(s, "company_valuation", fin)
    assert _estimate(s)["company_financials"]["assessment"] == "insufficient"
    _put(s, "company_financials", fin)
    assert _estimate(s)["company_financials"]["assessment"] == "adverse"
    _put(s, "company_financials", fin)
    assert _estimate(s)["company_financials"]["assessment"] == "insufficient"


@pytest.mark.parametrize(
    ("statement", "basis", "label", "allocation"),
    [
        ("consolidated", "reported_profit_before_common_share_allocations", "親会社帰属利益", True),
        ("nonconsolidated", "reported_profit_before_common_share_allocations", "単体純利益", True),
        ("consolidated", None, "親会社帰属利益", False),
        (None, None, "報告純利益", False),
    ],
)
def test_price_ratio_names_the_saved_profit_not_a_common_share_return(
    statement, basis, label, allocation
):
    s = _sel()
    ep = {"price_date": DAY, "profit_ttm_yen": 1e8, "earnings_yield": 0.05}
    if statement is not None:
        ep["statement_basis"] = statement
    f = {"earnings_price": ep}
    if basis is not None:
        f["earnings_basis"] = basis
    _put(s, "company_financials", f)
    row = _estimate(s)["company_financials"]
    assert row["assessment"] == "supportive"
    assert label in row["summary"]
    assert "時価総額比5.0%" in row["summary"]
    assert ("普通株への配分前" in row["summary"]) is allocation
    assert "EPS" not in row["summary"]


def _annual_profit_and_cash(
    *,
    profit=20e6,
    cf=-50e6,
    disclosed_at="2026-10-19",
    cash_disclosed_time="14:00:00",
):
    component = {
        "coefficient": 1,
        "amount_yen": profit,
        "period_start": "2025-10-01",
        "period_end": "2026-09-30",
        "disclosed_at": disclosed_at,
        "disclosed_time": "14:00:00",
        "disclosure_number": "financial-disclosure",
        "document_type": "FYFinancialStatements_Consolidated_JP",
    }
    basis = {"accounting_standard": "JP", "statement_basis": "consolidated"}
    return {
        "earnings_price": {
            "as_of": DAY,
            "price_date": "2026-10-19",
            "price_yen": 100.0,
            "shares_ex_treasury": 2e7,
            "market_cap_yen": 2e9,
            "profit_ttm_yen": profit,
            "earnings_yield": profit / 2e9,
            "unavailable_reason": None,
            "profit_components": [component],
            **basis,
        },
        "financial": {
            "ocf_ttm": cf,
            "ocf_ttm_period": {
                "start": component["period_start"],
                "end": component["period_end"],
                "method": "reported_annual",
                "components": [
                    {**component, "amount_yen": cf, "disclosed_time": cash_disclosed_time},
                ],
                **basis,
            },
        },
    }


@pytest.mark.parametrize(
    ("cash_start", "cash_end", "paired"),
    [
        ("2025-10-01", "2026-09-30", True),
        ("2025-10-01", "2026-03-31", False),
        ("2025-09-30", "2026-09-30", False),
        (None, "2026-09-30", False),
    ],
)
def test_cash_opposite_to_profit_only_when_full_windows_and_accounting_basis_agree(
    cash_start, cash_end, paired
):
    s = _sel()
    _put(s, "market_context", {"master": {"sector_33": "機械", "snapshot_date": DAY}})
    f = _annual_profit_and_cash()
    cash_period = f["financial"]["ocf_ttm_period"]
    cash_period.update(start=cash_start, end=cash_end)
    cash_period["components"][0].update(period_start=cash_start, period_end=cash_end)
    _put(s, "company_financials", f)
    row = _estimate(s)["company_financials"]
    assert row["assessment"] == ("mixed" if paired else "supportive")
    assert "2026-09-30までの12か月" in row["summary"]
    assert "2026-10-19の時価総額比" in row["summary"]
    assert ("営業CF" in row["summary"]) is paired
    assert ("ocf_ttm" in row["evidence"]) is paired

    # Old partial observations still display the profit without inferring its period.
    del f["earnings_price"]["profit_components"]
    old = _estimate(s)["company_financials"]
    assert "実績期末未記録" in old["summary"]
    assert "営業CF" not in old["summary"]


@pytest.mark.parametrize(
    ("cash_case", "sector", "expect_cash", "direction"),
    [
        ("known", "機械", True, "mixed"),
        ("known", "銀行業", True, "supportive"),
        ("late", "機械", False, "supportive"),
        ("period_mismatch", "機械", False, "supportive"),
        ("disclosure_unknown", "機械", False, "supportive"),
        ("scope_mismatch", "機械", False, "supportive"),
        ("cash_clock_unknown_today", "機械", False, "supportive"),
        ("profit_clock_unknown_today", "機械", False, "supportive"),
        ("prior_day_without_clock", "機械", True, "mixed"),
        ("unknown_standard", "機械", False, "supportive"),
        ("unexpected_price_date", "機械", False, "supportive"),
        ("unexpected_price_yen", "機械", False, "supportive"),
        ("unexpected_market_cap_yen", "機械", False, "supportive"),
        ("unexpected_earnings_yield", "機械", False, "supportive"),
    ],
)
def test_missing_quote_does_not_suppress_known_cash_opposite_to_profit(
    cash_case, sector, expect_cash, direction
):
    s = _sel()
    _put(s, "market_context", {"master": {"sector_33": sector, "snapshot_date": DAY}})
    observed = _annual_profit_and_cash()
    observed["earnings_price"].update(
        price_date=None,
        price_yen=None,
        market_cap_yen=None,
        earnings_yield=None,
        unavailable_reason="missing_price",
    )
    financial = observed["financial"]
    financial.update(operating_profit_ttm=30e6, latest_financial_disclosure_date="2026-10-19")
    basis = financial["ocf_ttm_period"]
    component = basis["components"][0]
    component["disclosed_at"] = DAY
    if cash_case == "late":
        component["disclosed_time"] = "14:00:01"
    elif cash_case == "period_mismatch":
        basis["start"] = component["period_start"] = "2025-09-30"
    elif cash_case == "disclosure_unknown":
        component.update(disclosed_at=None, disclosed_time=None)
    elif cash_case == "scope_mismatch":
        basis["statement_basis"] = "nonconsolidated"
    elif cash_case == "cash_clock_unknown_today":
        component["disclosed_time"] = None
    elif cash_case == "profit_clock_unknown_today":
        observed["earnings_price"]["profit_components"][0].update(
            disclosed_at=DAY, disclosed_time=None
        )
    elif cash_case == "prior_day_without_clock":
        component.update(disclosed_at="2026-10-19", disclosed_time=None)
        observed["earnings_price"]["profit_components"][0]["disclosed_time"] = None
    elif cash_case == "unknown_standard":
        observed["earnings_price"]["accounting_standard"] = basis["accounting_standard"] = "unknown"
    elif cash_case.startswith("unexpected_"):
        field = cash_case.removeprefix("unexpected_")
        observed["earnings_price"][field] = "2026-10-19" if field == "price_date" else 1.0
    _put(s, "company_financials", observed)
    row = _estimate(s)["company_financials"]
    assert row["assessment"] == direction
    assert ("営業CF -0.50億円" in row["summary"]) is expect_cash
    assert "時価総額比" not in row["summary"]
    assert "earnings_yield" not in row["evidence"]
    if expect_cash:
        assert "親会社帰属利益" in row["summary"]
        assert row["observed_on"] == (
            date(2026, 10, 19)
            if cash_case == "prior_day_without_clock"
            else date.fromisoformat(DAY)
        )
        assert ("は参考" in row["summary"]) == (sector == "銀行業")
    else:
        assert "営業利益 +0.30億円" in row["summary"]
        assert row["observed_on"] == date(2026, 10, 19)


def test_known_monetary_fact_not_its_future_plan_or_other_issuer_claim():
    s = _sel()

    def observation(day, status, rate):
        return {
            "claim": {
                "domain": "social",
                "kind": "reported_fact",
                "status": status,
                "occurred_on": day,
                "negated": False,
                "predicate": "overnight_call_rate_target",
                "attribution": "日本銀行",
                "scope": {
                    "scope_id": "jp-monetary-policy",
                    "target": "uncollateralized_overnight_call_rate",
                },
                "quantity": {"unit": "percent", "value": rate, "approximate": True},
            },
            "evidence": {"received_at": EARLIER, "observation_sha256": HASH},
            "exact_evidence": {
                "observation_sha256": HASH,
                "original_url": "https://www.boj.or.jp/",
            },
        }

    p = {
        "observations": [
            observation("2026-09-18", "decided", "1.25"),
            observation("2026-10-19", "scheduled", "9.99"),
        ]
    }
    _put(s, "social_trends", p, "market:global")
    readings = _estimate(s)
    assert "social_trends" not in readings
    r = readings["market_context"]
    assert r["assessment"] == "context_only"
    assert "2026-09-18" in r["summary"]
    assert "1.25%" in r["summary"]
    assert "9.99" not in r["summary"]
    assert r["source_url"] == "https://www.boj.or.jp/"
    assert r["observed_on"] == date(2026, 9, 18)
    p["observations"][0]["evidence"]["received_at"] = LATE
    readings = _estimate(s)
    assert "social_trends" not in readings
    assert readings["market_context"]["assessment"] == "insufficient"


def test_industry_claim_itself_must_belong_to_the_fixed_subject_and_sample():
    s = _sel()
    g = s["inputs"]["generation"]
    g["subject_plan"]["1234"]["related_subjects"] = ["industry:example"]
    claim = {
        "domain": "industry",
        "kind": "reported_fact",
        "status": "reported",
        "negated": False,
        "scope": {
            "scope_id": "different",
            "period_end": "2026-03-31",
            "label": "合成業",
            "population_size": 21,
        },
        "attribution": "業種調査",
        "predicate": "profitable_company_share",
        "quantity": {"unit": "percent", "value": "75"},
    }
    p = {
        "observations": [
            {
                "claim": claim,
                "evidence": {"received_at": EARLIER, "observation_sha256": HASH},
                "exact_evidence": {"observation_sha256": HASH},
            }
        ]
    }
    _put(s, "industry_trends", p, "industry:example")
    assert "industry_trends" not in _estimate(s)
    claim["scope"]["scope_id"] = "example"
    r = _estimate(s)["industry_trends"]
    assert r["assessment"] == "context_only"
    assert "21社" in r["summary"]
    assert "industry_trends" not in _estimate(s, recorded={"industry_trends"})


def test_consensus_target_is_not_attributed_to_the_company_profit_forecast():
    s = _sel()
    e = _external(value=100.0)
    obs = e["model_valuations"][0]["inputs"]["latest"]
    obs.update(consensus_target=120.0, consensus_target_origin="IFIS")
    _put(s, "external_assessment", e)
    r = _estimate(s)["external_assessment"]
    assert r["assessment"] == "context_only"
    assert "IFISのコンセンサス目標 120円/株" in r["summary"]
    assert "発行会社の予想" not in r["summary"]


def test_only_external_pbr_model_is_a_per_share_estimate_not_a_multiple():
    s = _sel()
    e = _external(value=None)
    obs = e["model_valuations"][0]["inputs"]["latest"]
    obs.update(pbr=18.0, pbr_origin="外部提供社", share_basis=None)
    _put(s, "external_assessment", e)
    r = _estimate(s)["external_assessment"]
    assert r["assessment"] == "context_only"
    assert "18円/株" in r["summary"]
    assert "PBR倍率ではなく" in r["summary"]
    assert "株数基準未確認" in r["summary"]
    obs["unit"] = "multiple"
    assert _estimate(s)["external_assessment"]["assessment"] == "insufficient"


@pytest.mark.parametrize(
    ("end", "disclosed", "clock", "accepted"),
    [
        ("2026-10-21", "2026-11-01", None, False),
        ("2026-09-30", "2026-11-01", None, False),
        ("2026-09-30", DAY, "15:00:01", False),
        ("2026-09-30", DAY, "14:00:01", False),
        ("2026-09-30", DAY, "14:00:00", True),
        ("2026-09-30", "2026-10-19", None, True),
    ],
)
def test_future_account_is_not_a_missing_vintage_or_a_known_profit(end, disclosed, clock, accepted):
    s = _sel()
    f = {
        "earnings_price": {
            "price_date": "2026-10-19",
            "earnings_yield": 0.05,
            "profit_ttm_yen": 900e6,
            "profit_components": [
                {"period_end": end, "disclosed_at": disclosed, "disclosed_time": clock}
            ],
        }
    }
    _put(s, "company_financials", f)
    assert _estimate(s)["company_financials"]["assessment"] == (
        "supportive" if accepted else "insufficient"
    )
    if not accepted:
        f["financial"] = {"latest_financial_disclosure_date": "2026-09-01", "equity_ratio": 0.45}
        row = _estimate(s)["company_financials"]
        assert row["assessment"] == "context_only"
        assert "45.0%" in row["summary"]
        assert "9.00億円" not in row["summary"]


@pytest.mark.parametrize("sector", ["銀行業", "保険業", "その他金融業", None, "機械"])
@pytest.mark.parametrize("cf", [-1e8, 0.0, 1e8])
def test_cf_direction_is_not_a_financial_institution_owner_return(sector, cf):
    s = _sel()
    f = {"financial": {"edinet_ocf_ttm": cf, "edinet_source_period_end": "2026-03-31"}}
    _put(s, "company_financials", f)
    _put(s, "market_context", {"master": {"sector_33": sector, "snapshot_date": DAY}})
    original = deepcopy(s)
    row = _estimate(s)["company_financials"]
    assert row["assessment"] == (
        ("supportive" if cf > 0 else "adverse" if cf < 0 else "neutral")
        if sector == "機械"
        else "context_only"
    )
    assert f"{cf / 1e8:+,.2f}" in row["summary"]
    assert s == original
    assert "company_financials" not in _estimate(s, recorded={"company_financials"})
    if sector == "銀行業":
        assert "CET1" in row["summary"]
    matched = _annual_profit_and_cash(profit=-100e6, cf=cf)
    f["earnings_price"] = matched["earnings_price"]
    f["financial"].update(matched["financial"])
    joined = _estimate(s)["company_financials"]
    assert joined["assessment"] == ("mixed" if sector == "機械" and cf > 0 else "adverse")
    assert "営業CF" in joined["summary"]


@pytest.mark.parametrize(
    ("sector", "observed"), [("銀行業", "context_only"), ("機械", "supportive")]
)
@pytest.mark.parametrize(
    ("clocks", "known"),
    [
        ({}, True),  # Earlier snapshots may not have carried either clock.
        ({"edinet_source_submit_datetime": DAY + " 14:00"}, True),
        ({"edinet_source_submit_datetime": DAY + " 14:01"}, False),
        ({"edinet_source_submit_datetime": DAY + "T06:00:01Z"}, False),
        ({"edinet_source_submit_datetime": DAY}, False),
        ({"edinet_snapshot_recorded_at_utc": EARLIER}, True),
        ({"edinet_snapshot_recorded_at_utc": DAY + "T05:00:01Z"}, False),
        ({"edinet_snapshot_recorded_at_utc": DAY + " 04:00"}, False),
        (
            {
                "edinet_source_submit_datetime": DAY + " 14:00",
                "edinet_snapshot_recorded_at_utc": DAY + "T04:59:59Z",
            },
            False,
        ),
        ({"edinet_snapshot_asof": "2026-10-21"}, False),
    ],
)
def test_explicit_edinet_clocks_must_fit_the_financial_receipt(sector, observed, clocks, known):
    s = _sel()
    financial = {"edinet_source_period_end": "2026-03-31", "edinet_ocf_ttm": 1e8, **clocks}
    market = {"master": {"sector_33": sector, "snapshot_date": DAY}}
    _put(s, "company_financials", {"financial": financial})
    _put(s, "market_context", market)
    row = _estimate(s)["company_financials"]
    assert row["assessment"] == (observed if known else "insufficient")
    assert ("1.00億円" in row["summary"]) is known
    if not known:
        financial.update({"fin_latest_disclosed_date": DAY, "equity_ratio": 0.21})
        equity = _estimate(s)["company_financials"]
        assert equity["assessment"] == "context_only"
        assert "21.0%" in equity["summary"]


@pytest.mark.parametrize("sector", ["銀行業", "機械"])
def test_later_cash_component_cannot_qualify_earlier_reported_profit(sector):
    s = _sel()
    _put(s, "market_context", {"master": {"sector_33": sector, "snapshot_date": DAY}})
    _put(
        s,
        "company_financials",
        _annual_profit_and_cash(
            profit=100e6,
            cf=-100e6,
            disclosed_at=DAY,
            cash_disclosed_time="14:00:01",  # generation < release < research
        ),
    )
    row = _estimate(s)["company_financials"]
    assert row["assessment"] == "supportive"
    assert "-1.00億円" not in row["summary"]
    assert "ocf_ttm" not in row["evidence"]


def test_operating_cash_sector_is_not_cut_off_by_older_prices():
    selection = _sel()
    selection["inputs"]["generation"]["as_of"] = "2026-10-19"
    _put(
        selection,
        "company_financials",
        {"financial": {"edinet_ocf_ttm": 1e8, "edinet_source_period_end": "2026-03-31"}},
    )
    master = {"snapshot_date": DAY, "name": "当日の社名", "sector_33": "機械"}
    _put(selection, "market_context", {"master": master})
    assert _estimate(selection)["company_financials"]["assessment"] == "supportive"
    master["snapshot_date"] = "2026-10-21"  # Future even at actual generation clock.
    assert _estimate(selection)["company_financials"]["assessment"] == "context_only"
