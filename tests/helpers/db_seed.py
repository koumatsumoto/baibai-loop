"""Test-only database seed helpers; production exposes no bulk-import writer."""

from __future__ import annotations

from contextlib import closing
from pathlib import Path

from baibai_engine.portfolio.ledger.events import PortfolioLedgerDocument
from baibai_engine.portfolio.ledger.read import LedgerConflictError
from baibai_engine.portfolio.ledger.store import LedgerStoreService, _event_values
from baibai_engine.primitives.json import canonical_json
from baibai_engine.storage.sqlite.application.write import connect_rw, initialize_database


def seed_ledger(path: Path, document: PortfolioLedgerDocument) -> None:
    initialize_database(path)
    if not document.events:
        raise LedgerConflictError("test ledger requires an opening event")
    initial = document.model_copy(update={"events": (document.events[0],)})
    payload = canonical_json(initial.model_dump(mode="json"))
    with closing(connect_rw(path)) as connection:
        if connection.execute("SELECT 1 FROM ledger_meta WHERE singleton = 1").fetchone():
            if LedgerStoreService(path).load() != document:
                raise LedgerConflictError("test ledger seed differs from existing state")
            return
        connection.execute(
            """
            INSERT INTO ledger_meta(
                singleton, schema_version, portfolio_scope, as_of,
                estimated_exit_tax_rate_bps, estimated_exit_tax_basis, payload
            ) VALUES (1, ?, ?, ?, ?, ?, ?)
            """,
            (
                initial.schema_version,
                initial.portfolio_scope,
                initial.as_of.isoformat(),
                initial.estimated_exit_tax_rate_bps,
                initial.estimated_exit_tax_basis,
                payload,
            ),
        )
        connection.execute(
            """
            INSERT INTO ledger_event(
                append_seq, event_id, occurred_at, same_instant_order,
                event_type, ticker, decision_reference, payload
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            _event_values(1, document.events[0], 0),
        )
    LedgerStoreService(path).apply_document(
        expected_head=1,
        expected_document=initial,
        replacement=document,
    )


def seed_historical_assessment(path, publication, published_at):
    """Restore an exact archived pair, without calling an authoring writer."""
    initialize_database(path)
    with closing(connect_rw(path)) as conn, conn:
        insert_historical_assessment(
            conn,
            publication["assessment_id"],
            publication["document"],
            publication["review"],
            published_at=published_at,
        )


def insert_historical_assessment(
    conn, identity, document, review, *, published_at, supersedes_id=None
):
    """Seed test data without assigning publication eligibility or running a writer."""
    from baibai_engine.investment_judgment.independent_review.contracts import AssessmentReview
    from baibai_engine.investment_judgment.stock_assessment.document import (
        StockAssessmentDocument,
        assessment_core_hash,
    )

    doc = StockAssessmentDocument.model_validate(document)
    review = AssessmentReview.model_validate(review)
    conn.execute(
        "INSERT INTO stock_assessment VALUES(?,?,?,?,?,?,?,?)",
        (
            identity,
            doc.input_snapshot.ticker,
            doc.input_snapshot.as_of.isoformat(),
            doc.conclusion.stance,
            published_at.isoformat(),
            supersedes_id,
            canonical_json(doc.model_dump(mode="json")),
            assessment_core_hash(doc),
        ),
    )
    conn.execute(
        "INSERT INTO stock_assessment_review VALUES(?,?,?,?)",
        (
            review.review_id,
            identity,
            review.reviewed_at.isoformat(),
            canonical_json(review.model_dump(mode="json")),
        ),
    )
