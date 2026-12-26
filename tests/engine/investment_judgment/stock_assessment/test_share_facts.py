"""Current ratio input treats share counts as nonnegative share-unit facts."""

import pytest
from tests.helpers.calculation_inputs import fixture_inputs

from baibai_engine.investment_judgment.stock_assessment.calculation import (
    CalculationInput,
    calculate,
)


def ratio_inputs():
    inputs = fixture_inputs()
    inputs["input_snapshot"]["facts"].extend(
        [
            dict(
                fact_id="income",
                fact_kind="other",
                value=120_000_000,
                unit="JPY",
                as_of="2026-10-14",
                source_ids=["annual"],
            ),
            dict(
                fact_id="shares",
                fact_kind="shares_outstanding",
                value=1_000_000,
                unit="shares",
                as_of="2026-10-14",
                source_ids=["annual"],
            ),
        ]
    )
    inputs["derived"] = {
        "metrics": [
            dict(
                metric_id="eps",
                unit="JPY_per_share",
                as_of="2026-10-14",
                input_fact_ids=["income", "shares"],
                assumption="自己株を除いた株数",
                source_ids=["annual"],
            )
        ]
    }
    return inputs


@pytest.mark.parametrize(
    ("value", "unit"),
    [(-1_000_000, "shares"), (1_000_000, "JPY"), (True, "shares"), ("未確認", "shares")],
)
def test_calculation_rejects_invalid_explicit_share_counts(value, unit):
    inputs = ratio_inputs()
    inputs["input_snapshot"]["facts"][-1].update(value=value, unit=unit)
    if value == -1_000_000:
        inputs["input_snapshot"]["facts"][-2]["value"] = -120_000_000
    message = (
        "metric eps input facts must be numeric"
        if isinstance(value, bool | str)
        else "metric eps shares_outstanding input shares must be non-negative and measured in shares"
    )
    with pytest.raises(ValueError, match=message):
        calculate(CalculationInput.model_validate(inputs))


@pytest.mark.parametrize("kind", ["shares_outstanding", "other"])
def test_negative_profit_and_signed_general_ratios_are_not_a_buy_gate(kind):
    inputs = ratio_inputs()
    inputs["input_snapshot"]["facts"][-2]["value"] = -120_000_000
    shares = inputs["input_snapshot"]["facts"][-1]
    shares["fact_kind"] = kind
    if kind == "other":
        shares["value"] = -1_000_000
    result = calculate(CalculationInput.model_validate(inputs))
    assert result["derived"]["metrics"][0]["value"] == (
        -120 if kind == "shares_outstanding" else 120
    )


def test_zero_count_can_be_a_fact_but_cannot_be_a_ratio_denominator():
    inputs = ratio_inputs()
    inputs["input_snapshot"]["facts"][-1]["value"] = 0
    with pytest.raises(ValueError, match="metric eps ratio denominator cannot be zero"):
        calculate(CalculationInput.model_validate(inputs))
    inputs["derived"]["metrics"] = []
    assert calculate(CalculationInput.model_validate(inputs))["derived"]["metrics"] == []


@pytest.mark.parametrize(("value", "unit"), [("未確認", "shares"), (1000, "thousand_shares")])
def test_unresolved_calculation_keeps_unused_unknown_or_original_unit(value, unit):
    inputs = ratio_inputs()
    inputs["input_snapshot"]["facts"][-1].update(value=value, unit=unit)
    inputs["derived"]["metrics"] = []
    inputs["valuation"].update(
        status="unresolved",
        market_price_fact_id=None,
        horizon_months=None,
        required_annual_return_pct=None,
        base=None,
        downside=None,
        unresolved_reason="株数基準の原典照合なし",
    )
    typed = CalculationInput.model_validate(inputs)
    assert calculate(typed)["derived"]["metrics"] == []
    assert typed.input_snapshot.facts[-1].value == value
