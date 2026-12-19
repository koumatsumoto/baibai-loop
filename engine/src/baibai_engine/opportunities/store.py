"""Current, independently reviewed opportunities; no App database is required."""

import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import date, datetime
from pathlib import Path

from .model import ReviewedOpportunity


@contextmanager
def _write_store(path: Path) -> Iterator[sqlite3.Connection]:
    if path == Path(":memory:"):
        raise ValueError("an opportunity store requires a file path; :memory: is not persistent")
    with closing(sqlite3.connect(path)) as db, db:
        # Serialize the compare and replace, including first use by parallel writers.
        db.execute("BEGIN IMMEDIATE")
        if not db.execute(
            "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'current_opportunities'"
        ).fetchone():
            if db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone():
                raise ValueError("not an opportunity store")
            db.execute(
                """CREATE TABLE current_opportunities (
                    market TEXT NOT NULL, ticker TEXT NOT NULL, share_class TEXT NOT NULL,
                    reviewed TEXT NOT NULL, PRIMARY KEY (market, ticker, share_class)
                ) WITHOUT ROWID"""
            )
        yield db


def initialize_store(path: Path) -> None:
    """Create an explicitly empty store; an absent file is never an empty edition."""
    with _write_store(path):
        pass


def _revision(reviewed: ReviewedOpportunity) -> tuple[date, datetime]:
    return reviewed.assessment.as_of, reviewed.review.reviewed_at


def accept_revision(previous: ReviewedOpportunity, incoming: ReviewedOpportunity) -> bool:
    """For one instrument, identical evidence is a no-op; ambiguous or older revisions fail."""
    if previous.assessment_id == incoming.assessment_id:
        return False
    previous_revision, incoming_revision = _revision(previous), _revision(incoming)
    if incoming_revision < previous_revision:
        raise ValueError("stale assessment cannot replace the current result")
    if incoming_revision == previous_revision:
        raise ValueError("conflicting assessments at the same revision")
    return True


def save_reviewed(path: Path, reviewed: ReviewedOpportunity) -> str:
    """Keep one reviewed result for this market, instrument and share class."""
    payload = reviewed.model_dump_json()
    reviewed = ReviewedOpportunity.model_validate_json(payload)
    assessment = reviewed.assessment
    key = (assessment.market, assessment.ticker, assessment.share_class)
    with _write_store(path) as db:
        row = db.execute(
            "SELECT reviewed FROM current_opportunities "
            "WHERE market = ? AND ticker = ? AND share_class = ?",
            key,
        ).fetchone()
        if row is not None:
            previous = ReviewedOpportunity.model_validate_json(row[0])
            if not accept_revision(previous, reviewed):
                return previous.assessment_id
        db.execute(
            "INSERT INTO current_opportunities (market, ticker, share_class, reviewed) "
            "VALUES (?, ?, ?, ?) ON CONFLICT (market, ticker, share_class) "
            "DO UPDATE SET reviewed = excluded.reviewed",
            (*key, payload),
        )
    return reviewed.assessment_id


def read_current(path: Path, market: str | None = None) -> tuple[ReviewedOpportunity, ...]:
    """Read each current reviewed result from the same SQLite snapshot."""
    if not path.exists():
        raise FileNotFoundError(path)
    if market is not None and market not in {"JP", "US"}:
        raise ValueError("market must be JP or US")
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as db:
        if market is None:
            rows = db.execute(
                "SELECT reviewed FROM current_opportunities ORDER BY market, ticker, share_class"
            )
        else:
            rows = db.execute(
                "SELECT reviewed FROM current_opportunities "
                "WHERE market = ? ORDER BY market, ticker, share_class",
                (market,),
            )
        return tuple(ReviewedOpportunity.model_validate_json(row[0]) for row in rows)
