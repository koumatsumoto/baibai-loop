from decimal import Decimal

import pytest

from baibai_engine.investment_judgment.trade_proposal.contracts import (
    HoldItem,
    PositionInput,
    RemainingReward,
)


def position(**overrides):
    return PositionInput(
        **dict(
            ticker="1234",
            sector="情報・通信業",
            common_factors=(),
            quantity=200,
            cost_yen=Decimal(200000),
            quantity_basis_confirmed=True,
            original_investment_reason="合成事業の継続収益を確認",
        )
        | overrides
    )


def reward(status):
    return RemainingReward(status=status, reason="合成の残存見返りを内容 Review で確認")


def test_hold_contract_rejects_known_insufficient_and_never_accepts_order_terms():
    from baibai_engine.investment_judgment.stock_assessment.document import AssessmentRef

    values = dict(
        ticker="1234",
        action="hold",
        assessment_ref=AssessmentRef(
            assessment_id="stock-assessment-00000000-0000-4000-8000-000000000001",
            core_sha256="a" * 64,
            review_id="assessment-review-00000000-0000-4000-8000-000000000002",
        ),
        position=position(),
        holding_basis="investment_case_intact",
        case_reassessment_reason="本日の反証を再確認",
        rationale="仮説が維持されている",
        review_conditions=("仮説の反証時に再確認",),
    )
    with pytest.raises(ValueError, match="insufficient"):
        HoldItem(**values, remaining_reward=reward("insufficient"))
    with pytest.raises(ValueError, match="Extra inputs"):
        HoldItem(**values, terms=None)
