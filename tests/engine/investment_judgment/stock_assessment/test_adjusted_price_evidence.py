"""調整後の分析用観測を残し、価値計算に選ぶ未調整価格とは分ける。全て合成。"""

from contextlib import closing

import pytest
from tests.helpers.calculation_inputs import NOW, fixture_inputs

from baibai_engine.investment_judgment.company_research.document import ResearchDraft
from baibai_engine.investment_judgment.company_research.store import (
    ResearchStoreService,
    load_research,
)
from baibai_engine.investment_judgment.stock_assessment.calculation import (
    CalculationInput,
    calculate,
)
from baibai_engine.storage.sqlite.application.read import connect_read_only


def _inputs(*, unresolved=False):
    raw = fixture_inputs()
    if unresolved:
        raw["valuation"] = {
            "status": "unresolved",
            "market_price_fact_id": None,
            "horizon_months": None,
            "required_annual_return_pct": None,
            "base": None,
            "downside": None,
            "unresolved_reason": "調整後価格と未採択cash条件しかなく、価値・未調整価格は未確定。",
        }
    return raw


def _arithmetic(raw):
    return calculate(
        CalculationInput.model_validate(
            {"input_snapshot": raw["input_snapshot"], "valuation": raw["valuation"]}
        )
    )


def test_unresolved_assessment_keeps_adjusted_observation_without_price_adoption():
    raw = _inputs(unresolved=True)
    raw["input_snapshot"]["facts"][0]["price_basis"] = "last_close_adjusted"
    inputs = CalculationInput.model_validate(raw)
    assert inputs.input_snapshot.facts[0].price_basis == "last_close_adjusted"
    assert inputs.valuation.market_price_fact_id is None
    assert _arithmetic(raw)["projection_numbers"] is None


def test_context_adjusted_price_does_not_change_separately_selected_unadjusted_arithmetic():
    raw = _inputs()
    before = _arithmetic(raw)
    analytical = {**raw["input_snapshot"]["facts"][0], "fact_id": "analytical_close"}
    analytical.update(price_basis="last_close_adjusted", value=550)
    raw["input_snapshot"]["facts"].append(analytical)
    assert _arithmetic(raw) == before
    assert raw["valuation"]["market_price_fact_id"] == "close"


def test_selected_adjusted_price_still_cannot_be_a_valuation_price():
    raw = _inputs()
    raw["input_snapshot"]["facts"][0]["price_basis"] = "last_close_adjusted"
    with pytest.raises(ValueError, match="numeric unadjusted market_price"):
        _arithmetic(raw)


def test_saved_research_keeps_adjusted_basis_on_readback(tmp_path):
    raw = _inputs(unresolved=True)
    fact = {**raw["input_snapshot"]["facts"][0], "price_basis": "last_close_adjusted"}
    db = tmp_path / "app"
    research = ResearchStoreService(db, clock=lambda: NOW).save(
        ResearchDraft.model_validate(
            {
                "research_id": "synthetic-adjusted-price-context",
                "document": {
                    "ticker": "1234",
                    "as_of": NOW.date().isoformat(),
                    "investigated_scope": "合成分析用価格のbasis保持のみ。価格・価値採択なし。",
                    "sources": [raw["input_snapshot"]["sources"][1]],
                    "facts": [fact],
                    "unresolved_questions": ["同一起点の未調整価格と継続cashを確認できるか"],
                },
            }
        )
    )
    with closing(connect_read_only(db)) as connection:
        saved = load_research(connection, research.reference.research_id)
    (price,) = saved.document.facts
    assert price.price_basis == "last_close_adjusted"
    assert saved.document.facts[0].value == fact["value"]
