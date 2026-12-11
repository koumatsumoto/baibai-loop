"""一株評価の算術は保存や更新とは独立し、元資料の価格・期間を使う。"""

from copy import deepcopy
from datetime import datetime

import pytest
from tests.helpers.assessment_v1 import pair_payload

from baibai_engine.investment_judgment.independent_review.contracts import (
    AssessmentReview,
)
from baibai_engine.investment_judgment.stock_assessment.document import (
    StockAssessmentDocument,
    UnpublishedAssessment,
    assessment_core_hash,
    assessment_valuation_context,
    evaluate_assessment,
)

NOW = datetime.fromisoformat("2026-09-07T18:00:00+09:00")


def diagnostic_pair():
    assessment, review = pair_payload(as_of="2026-09-07", quote_as_of="2026-09-04")
    assessment["input_snapshot"]["facts"][0]["value"] = 1000
    assessment["valuation"]["required_annual_return_pct"] = 8.5
    for name, terminal, cash in (("base", 1270, 30), ("downside", 680, 20)):
        assessment["valuation"][name].update(
            terminal_value_per_share_yen=terminal, cash_distribution_per_share_yen=cash
        )
        next(item for item in review["recalculated_projections"] if item["name"] == name).update(
            terminal_value_per_share_yen=terminal, cash_distribution_per_share_yen=cash
        )
    review["reviewed_assessment_sha256"] = assessment_core_hash(
        StockAssessmentDocument.model_validate(assessment)
    )
    return assessment, review


def valuation_context(assessment, review):
    document = StockAssessmentDocument.model_validate(assessment)
    evaluated = evaluate_assessment(
        document,
        review=AssessmentReview.model_validate(review),
        identity=UnpublishedAssessment.DRAFT,
        now=NOW,
    )
    return assessment_valuation_context(document, evaluated)


def test_base_and_downside_use_the_same_dated_price_and_horizon():
    context = valuation_context(*diagnostic_pair())
    assert context == {
        "price_context": "assessment_snapshot",
        "valuation_as_of": "2026-09-07",
        "price_as_of": "2026-09-04",
        "price_observed_at": "2026-09-04T15:30:00+09:00",
        "price_basis": "last_close_unadjusted",
        "price_yen": 1000,
        "horizon_months": 12,
        "required_annual_return_pct": 8.5,
        "return_basis": "conditional_pretax_without_reinvestment",
        "required_total_value_yen": 1085,
        "base": {
            "terminal_value_per_share_yen": 1270,
            "cash_distribution_per_share_yen": 30,
            "total_value_yen": 1300,
            "total_return_pct": 30,
            "annualized_return_pct": 30,
            "required_terminal_value_per_share_yen": 1055,
            "total_value_surplus_yen": 215,
        },
        "downside": {
            "terminal_value_per_share_yen": 680,
            "cash_distribution_per_share_yen": 20,
            "total_value_yen": 700,
            "total_return_pct": -30,
            "annualized_return_pct": -30,
            "required_terminal_value_per_share_yen": 1065,
            "total_value_surplus_yen": -385,
        },
        "fixed_value_delay": {
            "additional_months": 12,
            "horizon_months": 24,
            "assumption": "terminal_and_cumulative_cash_unchanged",
            "base_annualized_return_pct": 14.0175,
            "downside_annualized_return_pct": -16.334,
        },
    }


@pytest.mark.parametrize(
    ("basis", "observed_at"),
    [
        ("realtime", "2025-09-04T09:10:00+09:00"),
        ("realtime", "2025-09-04T00:10:00Z"),
        ("last_close_unadjusted", None),
    ],
)
def test_diagnostic_uses_the_dated_referenced_price(basis, observed_at):
    assessment, review = pair_payload(as_of="2025-09-07", quote_as_of="2025-09-04")
    assessment["input_snapshot"]["facts"][0]["value"] = 1000
    assessment["valuation"]["horizon_months"] = 6
    assessment["valuation"]["required_annual_return_pct"] = 21
    other = deepcopy(assessment["input_snapshot"]["facts"][0])
    other.update(fact_id="other-price", value=2000)
    assessment["input_snapshot"]["facts"].insert(0, other)
    assessment["input_snapshot"]["facts"][1].update(price_basis=basis, observed_at=observed_at)
    review["reviewed_assessment_sha256"] = assessment_core_hash(
        StockAssessmentDocument.model_validate(assessment)
    )
    context = valuation_context(assessment, review)
    assert context["valuation_as_of"] == "2025-09-07"
    assert context["price_as_of"] == "2025-09-04"
    assert context["price_basis"] == basis
    assert context["price_observed_at"] == (
        datetime.fromisoformat(observed_at).isoformat() if observed_at is not None else None
    )
    assert context["price_yen"] == 1000
    assert context["horizon_months"] == 6
    assert context["required_annual_return_pct"] == 21
    assert context["fixed_value_delay"]["horizon_months"] == 18


def test_context_does_not_mutate_document_hash_or_review_binding():
    assessment, review = diagnostic_pair()
    document, review_document = (
        StockAssessmentDocument.model_validate(assessment),
        AssessmentReview.model_validate(review),
    )
    before = document.model_dump(mode="json"), review_document.model_dump(mode="json")
    evaluation = evaluate_assessment(
        document, review=review_document, identity=UnpublishedAssessment.DRAFT, now=NOW
    )
    assert assessment_valuation_context(document, evaluation) is not None
    assert (document.model_dump(mode="json"), review_document.model_dump(mode="json")) == before
    assert assessment_core_hash(document) == review_document.reviewed_assessment_sha256
    assert (
        evaluate_assessment(
            document, review=review_document, identity=UnpublishedAssessment.DRAFT, now=NOW
        )
        == evaluation
    )
