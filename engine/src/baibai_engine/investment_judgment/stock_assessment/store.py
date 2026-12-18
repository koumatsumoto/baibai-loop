"""Appに残る旧式の銘柄評価と独立Reviewを、保存済みの一組として読む。"""

from __future__ import annotations

import sqlite3
from datetime import datetime
from functools import cache

from pydantic import TypeAdapter

from baibai_engine.investment_judgment.contracts import (
    AssessmentId,
)
from baibai_engine.investment_judgment.independent_review.contracts import (
    AssessmentReview,
)
from baibai_engine.investment_judgment.stock_assessment.document import (
    AssessmentRef,
    StockAssessmentDocument,
    evaluate_assessment,
    require_recorded_identity,
)
from baibai_engine.investment_judgment.stock_assessment.document import (
    ReviewedAssessment as ReviewedAssessment,
)


@cache
def _assessment_id_adapter() -> TypeAdapter[AssessmentId]:
    return TypeAdapter(AssessmentId)


class ResearchValidationError(ValueError):
    """The supplied pair cannot be used as a Reviewed Assessment."""


def latest_assessment_id(connection: sqlite3.Connection, ticker: str) -> str | None:
    """Select the head before inspecting its schema, stance or resolution."""
    rows = connection.execute(
        "SELECT assessment_id, published_at FROM stock_assessment WHERE ticker = ? "
        "AND as_of = (SELECT MAX(as_of) FROM stock_assessment WHERE ticker = ?)",
        (ticker, ticker),
    ).fetchall()
    headers: list[tuple[datetime, str]] = []
    for row in rows:
        try:
            instant = datetime.fromisoformat(str(row[1]))
            if instant.tzinfo is None or instant.utcoffset() is None:
                raise ValueError("stored publication time must include a timezone")
        except ValueError as error:
            raise ResearchValidationError(
                f"invalid Assessment revision header: {row[0]}"
            ) from error
        headers.append((instant, str(row[0])))
    # SQLite julianday loses sub-millisecond ordering. Compare the saved instants exactly.
    return max(headers)[1] if headers else None


def _read_fixed_pair(connection: sqlite3.Connection, assessment_id: str) -> ReviewedAssessment:
    """Read the published pair in one statement, without following its revision history."""
    rows = connection.execute(
        "SELECT a.ticker,a.as_of,a.stance,a.published_at,a.payload,a.core_sha256,"
        "r.review_id,r.payload,r.reviewed_at "
        "FROM stock_assessment a LEFT JOIN stock_assessment_review r USING (assessment_id) "
        "WHERE a.assessment_id=?",
        (assessment_id,),
    ).fetchall()
    if not rows:
        raise ResearchValidationError(f"unknown assessment: {assessment_id}")
    row = rows[0]
    if len(rows) != 1 or row[6] is None:
        raise ResearchValidationError("Reviewed Assessment requires exactly one Review")
    _assessment_id_adapter().validate_python(assessment_id)
    document = StockAssessmentDocument.model_validate_json(str(row[4]))
    identity = require_recorded_identity(row[5], assessment_id)
    review = AssessmentReview.model_validate_json(str(row[7]))
    published_at = datetime.fromisoformat(str(row[3]))
    if published_at.utcoffset() is None:
        raise ResearchValidationError("stored publication time must include a timezone")
    if (
        (str(row[0]), str(row[1]), str(row[2]))
        != (
            document.input_snapshot.ticker,
            document.input_snapshot.as_of.isoformat(),
            document.conclusion.stance,
        )
        or review.review_id != str(row[6])
        or review.reviewed_at != datetime.fromisoformat(str(row[8]))
    ):
        raise ResearchValidationError("Reviewed Assessment identity differs from stored content")
    evaluation = evaluate_assessment(document, review=review, identity=identity, now=published_at)
    if identity != evaluation.assessment_sha256:
        raise ResearchValidationError("Reviewed Assessment identity differs from stored content")
    if evaluation.errors:
        raise ResearchValidationError("; ".join(evaluation.errors))
    return ReviewedAssessment(
        assessment_id, document, review, identity, evaluation, published_at=published_at
    )


def load_reviewed_assessment(
    connection: sqlite3.Connection, assessment_id: str
) -> ReviewedAssessment:
    """Verify this published assessment and its own Review; no prior report is required."""
    try:
        pair = _read_fixed_pair(connection, assessment_id)
    except ValueError as error:
        raise ResearchValidationError(f"要再評価: {assessment_id}: {error}") from error
    return pair


def _match_assessment_ref(pair: ReviewedAssessment, reference: AssessmentRef) -> None:
    if pair.core_sha256 != reference.core_sha256 or pair.review.review_id != reference.review_id:
        raise ResearchValidationError("Assessment reference differs from stored pair")


def require_assessment_ref(
    connection: sqlite3.Connection, reference: AssessmentRef
) -> ReviewedAssessment:
    """Resolve an exact immutable publication and its independent Review."""
    pair = load_reviewed_assessment(connection, reference.assessment_id)
    _match_assessment_ref(pair, reference)
    return pair
