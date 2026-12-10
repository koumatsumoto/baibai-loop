"""Research dates use the Tokyo calendar date, regardless of timestamp offset."""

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
    evaluate_assessment,
)

JST_MORNING = "2026-10-14T08:30:00+09:00"
UTC_MORNING = "2026-10-13T23:30:00Z"


def _assessment_pair():
    assessment, review = pair_payload(as_of="2026-10-14", quote_as_of="2026-10-14")
    for source in assessment["input_snapshot"]["sources"]:
        source.update(as_of="2026-10-14", retrieved_at=JST_MORNING)
    assessment["input_snapshot"]["facts"][0]["observed_at"] = JST_MORNING
    assessment["input_snapshot"]["facts"][0]["price_basis"] = "realtime"
    assessment["conclusion"]["assessed_at"] = "2026-10-14T09:00:00+09:00"
    review["reviewed_at"] = "2026-10-14T09:15:00+09:00"
    return assessment, review


def _evaluate(assessment, review, *, now="2026-10-14T10:00:00+09:00"):
    document = StockAssessmentDocument.model_validate(assessment)
    review = deepcopy(review)
    review["reviewed_assessment_sha256"] = assessment_core_hash(document)
    return evaluate_assessment(
        document,
        identity=UnpublishedAssessment.DRAFT,
        review=AssessmentReview.model_validate(review),
        now=datetime.fromisoformat(now),
    )


def test_assessment_business_day_is_invariant_to_timestamp_offset():
    assert datetime.fromisoformat(JST_MORNING) == datetime.fromisoformat(UTC_MORNING)
    assessment, review = _assessment_pair()
    for field in ("source", "fact"):
        for stamp in (JST_MORNING, UTC_MORNING):
            candidate = deepcopy(assessment)
            if field == "source":
                candidate["input_snapshot"]["sources"][0]["retrieved_at"] = stamp
            else:
                candidate["input_snapshot"]["facts"][0]["observed_at"] = stamp
            assert _evaluate(candidate, review).errors == ()

    for source in assessment["input_snapshot"]["sources"]:
        source["retrieved_at"] = "2026-10-14T08:00:00+09:00"
    assessment["input_snapshot"]["facts"][0]["observed_at"] = "2026-10-14T08:00:00+09:00"
    for stamp in (JST_MORNING, UTC_MORNING):
        proposal = deepcopy(assessment)
        proposal["conclusion"]["assessed_at"] = stamp
        assert _evaluate(proposal, review).errors == ()

    assessment["conclusion"]["assessed_at"] = "2026-10-14T08:05:00+09:00"
    review["reviewed_at"] = "2026-10-14T08:10:00+09:00"
    for stamp in (JST_MORNING, UTC_MORNING):
        assert _evaluate(assessment, review, now=stamp).errors == ()


def test_assessment_same_calendar_day_outside_utc_midnight_window():
    assessment, review = _assessment_pair()
    assessment["conclusion"]["assessed_at"] = "2026-10-14T22:00:00+09:00"
    review["reviewed_at"] = "2026-10-14T22:15:00+09:00"
    for stamp in ("2026-10-14T21:00:00+09:00", "2026-10-14T12:00:00Z"):
        candidate = deepcopy(assessment)
        next(
            source
            for source in candidate["input_snapshot"]["sources"]
            if source["source_id"] == "price"
        )["retrieved_at"] = stamp
        candidate["input_snapshot"]["facts"][0]["observed_at"] = stamp
        assert _evaluate(candidate, review, now="2026-10-14T23:00:00+09:00").errors == ()


@pytest.mark.parametrize(
    ("field", "stamp", "error"),
    [
        ("source", "2026-10-13T23:30:00+09:00", "source annual has invalid time"),
        ("fact", "2026-10-13T23:30:00+09:00", "market_price observation time mismatch"),
        ("source", "2026-10-14T09:30:00+09:00", "source annual has invalid time"),
        ("fact", "2026-10-14T09:30:00+09:00", "market_price observation time mismatch"),
    ],
)
def test_assessment_still_rejects_wrong_business_day_or_future_input(field, stamp, error):
    assessment, review = _assessment_pair()
    if field == "source":
        assessment["input_snapshot"]["sources"][0]["retrieved_at"] = stamp
    else:
        assessment["input_snapshot"]["facts"][0]["observed_at"] = stamp
    assert error in _evaluate(assessment, review).errors


def test_assessment_still_rejects_future_proposal_and_previous_business_day_now():
    assessment, review = _assessment_pair()
    assert (
        "invalid assessment/as_of time"
        in _evaluate(assessment, review, now="2026-10-13T23:30:00+09:00").errors
    )
    assessment["conclusion"]["assessed_at"] = "2026-10-14T10:30:00+09:00"
    assert "invalid assessment/as_of time" in _evaluate(assessment, review).errors


def test_assessment_rejects_utc_date_that_is_next_day_in_tokyo():
    assessment, review = _assessment_pair()
    assessment["conclusion"]["assessed_at"] = "2026-10-15T09:00:00+09:00"
    review["reviewed_at"] = "2026-10-15T09:15:00+09:00"
    assessment["input_snapshot"]["facts"][0]["observed_at"] = "2026-10-14T15:30:00Z"
    assert (
        "market_price observation time mismatch"
        in _evaluate(assessment, review, now="2026-10-15T10:00:00+09:00").errors
    )


def test_daily_close_needs_its_native_date_not_an_invented_clock():
    assessment, review = pair_payload(as_of="2026-10-14", quote_as_of="2026-10-14")
    price = assessment["input_snapshot"]["facts"][0]
    price.pop("observed_at", None)
    assert price["price_basis"] == "last_close_unadjusted"
    assert _evaluate(assessment, review, now="2026-10-14T18:00:00+09:00").errors == ()


def test_realtime_price_still_requires_a_source_observation_time():
    from pydantic import ValidationError

    assessment, _ = pair_payload()
    price = assessment["input_snapshot"]["facts"][0]
    price["price_basis"] = "realtime"
    price.pop("observed_at", None)
    with pytest.raises(ValidationError, match="requires observed_at"):
        StockAssessmentDocument.model_validate(assessment)


def test_date_only_close_cannot_claim_the_unfinished_session():
    assessment, review = _assessment_pair()
    price = assessment["input_snapshot"]["facts"][0]
    price["price_basis"] = "last_close_unadjusted"
    price.pop("observed_at", None)
    assert (
        "market_price close date follows the available session"
        in _evaluate(assessment, review).errors
    )
