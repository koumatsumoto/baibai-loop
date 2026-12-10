"""要求収益率は評価ケースの入力であり、売買量・手持ち資金の条件ではない。"""

from decimal import Decimal

import pytest
from tests.helpers.assessment_v1 import pair_payload

from baibai_engine.investment_judgment.stock_assessment.document import (
    StockAssessmentDocument,
    assessment_core_hash,
)
from baibai_engine.investment_judgment.stock_assessment.scenario import maximum_entry_price


def _assessment(rate):
    data, _ = pair_payload()
    data["valuation"]["required_annual_return_pct"] = rate
    return StockAssessmentDocument.model_validate(data)


@pytest.mark.parametrize("rate", ["0.0001", "3", "5.9999", "6", "6.0001", "101"])
def test_a_case_rate_is_not_a_global_floor_or_capped_at_one_hundred(rate):
    document = _assessment(rate)
    assert document.valuation.required_annual_return_pct == Decimal(rate)


@pytest.mark.parametrize("rate", [0, "-0.0001", True, "NaN", "Infinity", "-Infinity", None])
def test_required_rate_must_be_positive_finite_and_explicit(rate):
    with pytest.raises(ValueError, match=r"finite|greater than 0|resolved valuation requires"):
        _assessment(rate)


def test_cash_independent_value_ceiling_does_not_change_the_original_assessment():
    document = _assessment("8.5")
    original = assessment_core_hash(document)
    value = document.valuation
    ceiling = maximum_entry_price(
        value.base,
        horizon_months=value.horizon_months,
        required_annual_return_pct=value.required_annual_return_pct,
    )
    assert ceiling.quantize(Decimal("0.0001")) == Decimal("1013.8249")
    assert assessment_core_hash(document) == original
