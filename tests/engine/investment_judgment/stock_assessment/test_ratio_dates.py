"""Ratio dates cannot precede independently observed operands."""

from copy import deepcopy

import pytest
from tests.engine.investment_judgment.stock_assessment.test_research_calculation import (
    inputs_payload,
)

from baibai_engine.investment_judgment.stock_assessment.calculation import (
    CalculationInput,
    calculate,
)


@pytest.mark.parametrize("fact_id", ["numerator", "denominator"])
def test_new_ratio_rejects_a_date_before_either_operand(fact_id):
    inputs = inputs_payload(numerator=120_000_000, denominator=1_000_000, denominator_unit="shares")
    next(fact for fact in inputs["input_snapshot"]["facts"] if fact["fact_id"] == fact_id)[
        "as_of"
    ] = "2026-09-05"
    error = f"metric ratio predates input fact {fact_id}"
    with pytest.raises(ValueError, match=error):
        calculate(CalculationInput.model_validate(inputs))


@pytest.mark.parametrize("metric_date", ["2026-09-04", "2026-09-07"])
def test_different_operand_dates_need_not_match_the_ratio_date(metric_date):
    inputs = inputs_payload()
    inputs["input_snapshot"]["facts"][-2]["as_of"] = "2026-09-03"
    inputs["derived"]["metrics"][0]["as_of"] = metric_date
    result = calculate(CalculationInput.model_validate(inputs))
    assert result["derived"]["metrics"][0]["as_of"] == metric_date
    assert result["derived"]["metrics"][0]["value"] == 1 / 3


def test_snapshot_ratio_cannot_use_tomorrows_share_count():
    inputs = inputs_payload(numerator=120_000_000, denominator=1_000_000, denominator_unit="shares")
    shares = inputs["input_snapshot"]["facts"][-1]
    shares["fact_kind"] = "shares_outstanding"
    metric = inputs["derived"]["metrics"][0]
    metric["as_of"] = inputs["input_snapshot"]["as_of"]
    moved = deepcopy(shares)
    moved.update(fact_id="post_split", as_of="2026-09-08", value=2_000_000)
    inputs["input_snapshot"]["facts"].append(moved)

    # An unused subsequent fact need not block calculating the original 120 yen per share.
    assert (
        calculate(CalculationInput.model_validate(inputs))["derived"]["metrics"][0]["value"] == 120
    )
    metric.update(as_of="2026-09-08", input_fact_ids=["numerator", "post_split"])
    with pytest.raises(ValueError, match="metric ratio follows the assessment date"):
        calculate(CalculationInput.model_validate(inputs))
