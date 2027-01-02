"""Fixed, synthetic US research comparisons; no private reports or live inputs."""

from datetime import timedelta
from decimal import Decimal
from fractions import Fraction

import pytest
from pydantic import ValidationError
from tests.engine.strategy_lab.test_artifact import review_for
from tests.engine.strategy_lab.test_source import PUBLISHED, bind, sample

from baibai_engine.primitives.json import encode_json
from baibai_engine.strategy_lab.artifact import (
    StrategyReviews,
    artifact_bytes,
    build_strategy_artifact,
    decode_artifact,
    decode_strategy_view,
    publish_strategy_view,
)
from baibai_engine.strategy_lab.comparison import StrategyCost, compare_strategy, display_return
from baibai_engine.strategy_lab.definition import current_strategy_map, initial_research_proposal
from baibai_engine.strategy_lab.yen_cash import YenCashAssumptions, YenCashInput, compare_yen_cash


def fixed_us(*, usual_terminal="118", cash="0.006", fee="0.01", fx_cost="1"):
    return YenCashInput(
        source=bind(*sample(market="US", usual_terminal=usual_terminal)),
        assumptions=YenCashAssumptions(
            cost=StrategyCost(buy_fraction=Decimal(fee), sell_fraction=Decimal(fee)),
            cash_annual_return=Decimal(cash),
            reference_jpy_per_usd=Decimal("100"),
            fx_cost_jpy_per_usd=Decimal(fx_cost),
            yen_strengthening_fraction=Decimal("0.1"),
        ),
    )


def test_fee_and_fx_converted_once_and_weak_role_is_not_guessed():
    fixed = fixed_us()
    result = compare_yen_cash(fixed)
    row, unknown = result.rows
    assert result.receipt == fixed.source.receipt
    assert result.input_seed_sha256 == fixed.seed_sha256
    assert result.period_days == (fixed.source.scope.horizon_end - fixed.source.scope.as_of).days
    assert result.cash_period_return == display_return(Fraction(6, 1000) * result.period_days / 365)
    assert result.neutral_fx_ratio == display_return(Fraction(99, 101))
    assert result.stressed_fx_ratio == display_return(Fraction(89, 101))
    # 118 USD terminal, five dollars of distributions expressly excluded.
    local_wealth = Fraction(118 * 99, 100 * 101)
    assert row.usual_usd_return == display_return(local_wealth - 1)
    assert row.usual_neutral_yen_return == display_return(local_wealth * Fraction(99, 101) - 1)
    assert row.usual_stressed_yen_return == display_return(local_wealth * Fraction(89, 101) - 1)
    assert result.neutral_cash_meets == 2
    assert result.stressed_cash_meets == 2
    assert row.recession_neutral_yen_return == display_return(
        Fraction(94 * 99, 100 * 101) * Fraction(99, 101) - 1
    )
    assert unknown.recession_neutral_yen_return is None
    assert unknown.recession_stressed_yen_return is None
    assert (
        unknown.recession_unavailable_reason
        == fixed.source.subjects[1].recession_unavailable_reason
    )


@pytest.mark.parametrize(
    ("terminal", "passes", "ceiling"), [("100", 2, "100.00"), ("0", 0, "0.00")]
)
def test_cash_exact_boundary_and_zero_terminal(terminal, passes, ceiling):
    fixed = fixed_us(usual_terminal=terminal, cash="0", fee="0", fx_cost="0")
    result = compare_yen_cash(fixed)
    assert result.neutral_cash_meets == passes
    assert result.stressed_cash_meets == 0
    assert result.rows[0].neutral_entry_bound.maximum_price == Decimal(ceiling)
    assert result.rows[0].usual_neutral_yen_return == Decimal("0" if passes else "-1")
    assert result.rows[0].usual_stressed_yen_return == Decimal("-0.1" if passes else "-1")


def test_trial_uses_an_independent_us_source_and_has_its_own_review():
    fx = fixed_us()
    jp = bind(*sample())
    old_result = compare_strategy(jp.subjects, initial_research_proposal(), jp.scope)
    map_ = current_strategy_map()
    old_reviews = StrategyReviews(
        policy=review_for(old_result), discovery=None, price_observation=None
    )
    previous = build_strategy_artifact(map_, old_result, jp, reviews=old_reviews)
    previous_bytes = artifact_bytes(previous)
    draft = build_strategy_artifact(map_, old_result, jp, yen_cash_input=fx, reviews=old_reviews)
    result = compare_yen_cash(fx)
    assert draft.yen_cash_comparison == result
    with pytest.raises(ValidationError, match="requires a review for each comparison"):
        publish_strategy_view(draft, now=PUBLISHED + timedelta(seconds=2))
    reviewed = old_reviews.model_copy(update={"yen_cash": review_for(result)})
    artifact = build_strategy_artifact(map_, old_result, jp, yen_cash_input=fx, reviews=reviewed)
    before = previous.model_dump(mode="json", exclude={"generation"})
    after = artifact.model_dump(
        mode="json", exclude={"generation", "yen_cash_input", "yen_cash_comparison"}
    )
    after["reviews"].pop("yen_cash")
    assert after == before
    assert artifact_bytes(previous) == previous_bytes
    assert artifact.generation != previous.generation
    # Isolate the US receipt clock from the earlier JP trial's validation.
    us_only = build_strategy_artifact(
        map_,
        None,
        None,
        yen_cash_input=fx,
        reviews=StrategyReviews(
            policy=None, discovery=None, price_observation=None, yen_cash=review_for(result)
        ),
    )
    with pytest.raises(ValidationError, match="precedes its fixed yen cash source"):
        publish_strategy_view(us_only, now=PUBLISHED)
    view = publish_strategy_view(artifact, now=PUBLISHED + timedelta(seconds=2))
    assert view.yen_cash_comparison == result
    assert view.reviews.yen_cash == review_for(result)
    assert b'"yen_cash_input"' not in artifact_bytes(view)
    assert b'"role_bindings"' not in artifact_bytes(view)
    assert decode_strategy_view(artifact_bytes(view)) == view
    assert decode_artifact(artifact_bytes(artifact)) == artifact
    payload = artifact.model_dump(mode="json")
    payload.pop("yen_cash_input")
    with pytest.raises(ValidationError, match="requires its fixed private input"):
        decode_artifact(encode_json(payload).encode())
    payload = artifact.model_dump(mode="json")
    payload["yen_cash_input"]["assumptions"]["cash_annual_return"] = "0.002"
    with pytest.raises(ValidationError, match="differs from its fixed-input comparison"):
        decode_artifact(encode_json(payload).encode())
    with pytest.raises(ValidationError, match="review differs from its exact comparison"):
        build_strategy_artifact(map_, old_result, jp, reviews=reviewed)
    with pytest.raises(ValidationError, match="fixed US source"):
        YenCashInput(source=jp, assumptions=fx.assumptions)


def test_invalid_fx_cost_cannot_leave_a_nonpositive_effective_ratio():
    assumptions = fixed_us().assumptions.model_dump(mode="json")
    assumptions["fx_cost_jpy_per_usd"] = "90"
    with pytest.raises(ValidationError, match="positive effective FX ratios"):
        YenCashAssumptions.model_validate(assumptions)
