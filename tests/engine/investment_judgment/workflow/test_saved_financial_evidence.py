"""指定銘柄の原資料に記録された会計区分・原典・価格日をそのまま示す。"""

from copy import deepcopy

from tests.helpers.discovery_source_examples import BOOK, CASH_FLOW, FORECAST, NOTICE
from tests.helpers.model_generation import publish_generation
from tests.helpers.technical_financial import build_generation

from baibai_engine.investment_judgment.workflow.selection import ResearchRequest
from baibai_engine.investment_judgment.workflow.selection_query import (
    load_generated_selection_context,
)


def test_named_financial_evidence_keeps_source_scope_and_forecast_clock(tmp_path):
    source_path, app = tmp_path / "runs", tmp_path / "app"
    ticker = "1234"
    original = build_generation()
    fixed = original.model_copy(
        update={
            "models": tuple(
                m
                for m in original.models
                if m.model_id in {"technical_analysis", "company_financials"}
            ),
            "generation_id": "fixed-financial-evidence",
        }
    )
    model = fixed.result("company_financials", ticker)
    cash = {
        **deepcopy(CASH_FLOW),
        "edinet_reported_flows": {
            "consolidation_basis": "non_consolidated",
            "source_doc_id": "synthetic-edinet",
            "amounts": {
                "operating_cash_flow": -900,
                "free_cash_flow": None,
                "financing_lease_repayments_cash_effect": -12,
                "financing_noncontrolling_dividends_cash_effect": None,
            },
        },
        "edinet_failure_reasons": (
            "non_consolidated_fallback,metric_unavailable:capex,entity_scale_mismatch"
        ),
    }
    model.payload["financial"] = {**deepcopy(FORECAST), **cash, "book_equity": deepcopy(BOOK)}
    model.payload.setdefault("earnings_price", {})["accounting_disclosures"] = [deepcopy(NOTICE)]
    publish_generation(fixed, path=source_path)
    before = source_path.read_bytes()
    detail = load_generated_selection_context(
        request=ResearchRequest(
            text="指定銘柄のモデル観測を照合する",
            scope="specified_stocks",
            requested_tickers=(ticker,),
        ),
        generation_id=fixed.generation_id,
        screening_selection_id=None,
        research_as_of=fixed.as_of,
        known_at=fixed.evaluation_time,
        runs_path=source_path,
        db_path=app,
    )
    raw = detail["model_inputs"]["securities"][ticker]["models"]["company_financials"]
    assert raw["financial"]["forecast_eps_yen"] == FORECAST["forecast_eps_yen"]
    assert raw["financial"]["earnings_forecast_source"] == FORECAST["earnings_forecast_source"]
    assert raw["financial"]["book_equity"] == BOOK
    assert raw["financial"]["edinet_reported_flows"] == cash["edinet_reported_flows"]
    assert raw["financial"]["edinet_failure_reasons"] == cash["edinet_failure_reasons"]
    assert raw["earnings_price"]["accounting_disclosures"] == [NOTICE]
    # The time of the company forecast need not belong to the momentum window.
    momentum = detail["model_inputs"]["securities"][ticker]["models"]["technical_analysis"][
        "price_momentum"
    ]
    assert (
        momentum["end_date"]
        < FORECAST["earnings_forecast_source"]["disclosed_at"]
        < momentum["reference_date"]
    )
    assert source_path.read_bytes() == before
    assert not app.exists()
