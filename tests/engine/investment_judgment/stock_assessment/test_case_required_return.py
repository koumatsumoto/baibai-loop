"""要求収益率は評価ケースの入力であり、売買量・手持ち資金の条件ではない。"""

from decimal import Decimal

import pytest
from tests.helpers.calculation_inputs import fixture_inputs

from baibai_engine.investment_judgment.stock_assessment.scenario import maximum_entry_price
from baibai_engine.investment_judgment.stock_assessment.valuation import Valuation


def _valuation(rate):
    data = fixture_inputs()["valuation"]
    data["required_annual_return_pct"] = rate
    return Valuation.model_validate(data)


@pytest.mark.parametrize("rate", ["0.0001", "3", "5.9999", "6", "6.0001", "101"])
def test_a_case_rate_is_not_a_global_floor_or_capped_at_one_hundred(rate):
    value = _valuation(rate)
    assert value.required_annual_return_pct == Decimal(rate)


@pytest.mark.parametrize("rate", [0, "-0.0001", True, "NaN", "Infinity", "-Infinity", None])
def test_required_rate_must_be_positive_finite_and_explicit(rate):
    with pytest.raises(ValueError, match=r"finite|greater than 0|resolved valuation requires"):
        _valuation(rate)


def test_cash_independent_value_ceiling_does_not_change_the_original_valuation():
    value = _valuation("8.5")
    original = value.model_dump()
    ceiling = maximum_entry_price(
        value.base,
        horizon_months=value.horizon_months,
        required_annual_return_pct=value.required_annual_return_pct,
    )
    assert ceiling.quantize(Decimal("0.0001")) == Decimal("1013.8249")
    assert value.model_dump() == original
