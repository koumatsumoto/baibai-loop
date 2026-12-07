from datetime import date

import pytest
from tests.engine.investment_judgment.workflow.test_generated_research_inputs import AS_OF, NOW
from tests.helpers.generated_selection import seed_generated_selection
from tests.helpers.retained_model_generation import seed_generation

from baibai_engine.investment_judgment.cash_flow_use import cash_flow_limit
from baibai_engine.investment_judgment.workflow.generated_inputs import project_generated_inputs
from baibai_engine.investment_judgment.workflow.inputs import project_research_inputs
from baibai_engine.investment_judgment.workflow.selection import parse_selection, selection_sha256
from baibai_engine.machine_analysis.generation.query import read_model_inputs


@pytest.mark.parametrize(
    ("sector", "reason"),
    [
        ("銀行業", "bank_funding_flows"),
        ("保険業", "insurer_funding_flows"),
        ("証券･商品先物取引業", "financing_business_review"),
        ("その他金融業", "financing_business_review"),
        ("その他", "business_model_unverified"),
        (None, "business_model_unverified"),
        ("機械", None),
        ("情報･通信業", None),
    ],
)
def test_classification_is_instrument_and_evaluation_day_bound(sector, reason):
    master = {"snapshot_date": "2026-05-12", "sector_33": sector}
    sector_use = cash_flow_limit({"master": master}, ticker="1234", known_on=date(2026, 5, 12))
    assert (sector_use.reason if sector_use else None) == reason
    for data in [
        {"ticker": "5678", "master": master},
        {"master": {**master, "ticker": "5678"}},
        {"master": {**master, "snapshot_date": "2026-05-13"}},
        {"master": {"sector_33": sector}},
    ]:
        unknown = cash_flow_limit(data, ticker="1234", known_on=date(2026, 5, 12))
        assert unknown.reason == "business_model_unverified"
        assert unknown.sector is None


def test_current_v5_preserves_raw_and_keeps_zero_separate(tmp_path):
    path = tmp_path / "runs"
    seed_generation(path, now=NOW, as_of=AS_OF)
    saved = read_model_inputs("fixed-synthetic", subjects=("1234", "market"), path=path)
    payload = saved.result("company_financials", "1234").payload
    payload["financial"] = {
        "fcf_yield": 0.0,
        "ttm_quality_fcf_yield": "exact",
        "edinet_reported_flows": {"amounts": {"free_cash_flow": 0.0}},
        "ocf_yield": None,
        "pcfr": None,
    }
    market = saved.result("market_context", "1234").payload
    market["master"] = {"snapshot_date": AS_OF.isoformat(), "sector_33": "銀行業"}
    original = saved.model_dump_json()
    full = project_generated_inputs(saved)["securities"]["1234"]["company_financials"]["financial"]
    assert full["reported_cash_flow_basis"]["reported_cfo_less_capex_to_market_cap"] == 0
    assert full["reported_cash_flow_basis"]["reported_fcf_period_quality"] == "exact"
    assert full["reported_cash_flow_basis"]["reason"] == "bank_funding_flows"
    assert "fcf_yield" not in full
    assert "CET1" in full["reported_cash_flow_basis"]["interpretation"]
    assert full["edinet_reported_flows"] == payload["financial"]["edinet_reported_flows"]
    proposal = project_generated_inputs(saved, proposal_view=True)["securities"]["1234"]
    assert "company_financials" not in proposal
    assert proposal["reported_cash_flow_basis"]["reason"] == "bank_funding_flows"
    assert saved.model_dump_json() == original
    market["master"]["sector_33"] = "化学"
    assert (
        project_generated_inputs(saved)["securities"]["1234"]["company_financials"]["financial"]
        == payload["financial"]
    )
    market["master"]["sector_33"] = "銀行業"
    current = seed_generated_selection(
        runs=tmp_path / "current-runs", now=NOW, tickers=("1234",), models=saved.models
    )
    serialized = current.model_dump(mode="json")
    parsed = parse_selection(serialized)
    raw_hash = selection_sha256(parsed)
    cf = project_research_inputs(parsed)["securities"]["1234"]["company_financials"]["financial"]
    assert cf == full
    assert cf["edinet_reported_flows"]["amounts"]["free_cash_flow"] == 0
    assert cf["reported_cash_flow_basis"]["reported_cfo_to_market_cap"] is None
    assert cf["reported_cash_flow_basis"]["reported_market_cap_to_cfo"] is None
    assert "reported_pcfr_period_quality" not in cf["reported_cash_flow_basis"]
    assert "ocf_yield" not in cf
    assert parsed.inputs.generation.result("company_financials", "1234").payload == payload
    assert selection_sha256(parsed) == raw_hash == selection_sha256(current)
    assert parsed.model_dump(mode="json") == serialized

    market["ticker"] = "5678"
    mismatched = seed_generated_selection(
        runs=tmp_path / "mismatched-runs", now=NOW, tickers=("1234",), models=saved.models
    )
    context = project_research_inputs(mismatched)["securities"]["1234"]["company_financials"]
    assert context["financial"]["reported_cash_flow_basis"]["reason"] == "business_model_unverified"


@pytest.mark.parametrize(
    ("sector", "reason"),
    [("機械", None), ("銀行業", "bank_funding_flows"), (None, "business_model_unverified")],
)
def test_author_inputs_use_current_sector_for_both_directions_of_the_operating_cash_ratio(
    tmp_path, sector, reason
):
    path = tmp_path / "runs"
    seed_generation(path, now=NOW, as_of=AS_OF)
    saved = read_model_inputs("fixed-synthetic", subjects=("1234", "market"), path=path)
    payload = saved.result("company_financials", "1234").payload
    payload["financial"] = {
        "fcf_yield": 0.12,
        "ttm_quality_fcf_yield": "exact",
        "ocf_yield": 0.2,
        "ttm_quality_ocf_yield": "exact",
        "pcfr": 5.0,
        "ttm_quality_pcfr": "exact",
    }
    market = saved.result("market_context", "1234").payload
    market["master"] = {"snapshot_date": "2026-10-24", "sector_33": sector}
    current = seed_generated_selection(
        runs=tmp_path / "current-runs", now=NOW, tickers=("1234",), models=saved.models
    )
    before = current.model_dump_json()
    projected = project_research_inputs(current)["securities"]["1234"]["company_financials"][
        "financial"
    ]
    # Generation as of Oct 23, sector received Oct 24, author evaluates Oct 25.
    assert (
        project_generated_inputs(saved)["securities"]["1234"]["company_financials"]["financial"]
        == projected
    )
    assert current.model_dump_json() == before
    if reason is None:
        assert projected == payload["financial"]
        return
    assert payload["financial"].keys().isdisjoint(projected)
    basis = projected["reported_cash_flow_basis"]
    assert basis["reason"] == reason
    assert basis["reported_cfo_less_capex_to_market_cap"] == 0.12
    assert basis["reported_market_cap_to_cfo"] == 1 / basis["reported_cfo_to_market_cap"] == 5.0
    assert basis["reported_pcfr_period_quality"] == basis["reported_ocf_period_quality"] == "exact"


@pytest.mark.parametrize("sector", ["情報・通信業", "銀行業"])
@pytest.mark.parametrize("reported_yield", [0.0, 0.07701720942384685])
def test_research_labels_latest_annual_fcf_without_promoting_it_to_ttm(
    tmp_path, sector, reported_yield
):
    path = tmp_path / "runs"
    seed_generation(path, now=NOW, as_of=AS_OF)
    saved = read_model_inputs("fixed-synthetic", subjects=("1234", "market"), path=path)
    payload = saved.result("company_financials", "1234").payload
    # Shape from the 3836 current run: real annual FCF and a newer independent
    # OCF TTM, with no comparably reported capex for that TTM in the model.
    annual_period = {"start": "2025-07-01", "end": "2026-06-30"}
    payload["financial"] = {
        "fcf_yield": reported_yield,
        "ttm_quality_fcf_yield": "exact",
        "ocf_ttm": 3_427_140_000,
        "ocf_ttm_period": {"start": "2025-10-01", "end": "2026-09-30"},
        "edinet_reported_flows": {
            "period_kind": "annual",
            "filing_fiscal_period": annual_period,
            "measurement_period": {"start": None, "end": None, "reason": "fact_dates_not_retained"},
            "amounts": {"free_cash_flow": 0 if reported_yield == 0 else 3_121_934_000},
        },
    }
    saved.result("market_context", "1234").payload["master"] = {
        "snapshot_date": AS_OF.isoformat(),
        "sector_33": sector,
    }
    original = saved.model_dump_json()
    projected = project_generated_inputs(saved)["securities"]["1234"]["company_financials"][
        "financial"
    ]
    assert "fcf_yield" not in projected
    assert "ttm_quality_fcf_yield" not in projected
    basis = projected["reported_cash_flow_basis"] if sector == "銀行業" else projected
    assert "reported_cfo_less_capex_to_market_cap" not in basis
    assert basis["reported_annual_fcf_yield"] == {
        "value": reported_yield,
        "filing_fiscal_period": annual_period,
        "reported_period_quality": "exact",
    }
    assert projected["ocf_ttm_period"]["end"] == "2026-09-30"
    assert projected["edinet_reported_flows"]["measurement_period"]["end"] is None
    assert saved.model_dump_json() == original
