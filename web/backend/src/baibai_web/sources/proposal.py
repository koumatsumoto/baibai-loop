"""One read-only App snapshot for the saved proposal views."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path

from baibai_engine.investment_judgment.trade_proposal.query import (
    ProposalRecordReader,
    load_proposal_with_assessments,
    saved_proposal_report_context,
)
from baibai_engine.primitives.time import JST
from baibai_engine.storage.sqlite.application.read import connect_read_only
from baibai_web.readmodel.builders.proposal import (
    project_saved_market_context,
    project_saved_proposal,
)
from baibai_web.readmodel.proposal_models import (
    EstimatedModelChartView,
    LatestProposalView,
    SavedProposalView,
)
from baibai_web.readmodel.us_proposal_models import LatestUSProposalView
from baibai_web.sources.us_proposal import (
    read_us_proposal_in_snapshot,
    unavailable_us_proposal,
)

_READ_ERRORS = (OSError, ValueError, RuntimeError, sqlite3.Error)


@contextmanager
def _proposal_snapshot(db_path: Path) -> Iterator[sqlite3.Connection]:
    with closing(connect_read_only(db_path)) as connection:
        connection.execute("BEGIN")
        yield connection


def read_latest_proposal(
    db_path: Path, *, generated_at: datetime | None = None
) -> LatestProposalView:
    """Project the current reviewed Japan proposal only."""
    try:
        with _proposal_snapshot(db_path) as connection:
            return _read_latest(connection, generated_at)
    except _READ_ERRORS:
        return _view(generated_at, unavailable=True)


def read_serving_proposal_views(
    db_path: Path, *, generated_at: datetime | None = None
) -> tuple[LatestProposalView, LatestUSProposalView]:
    """Project the current JP and US decisions from one read-only App snapshot."""
    try:
        with _proposal_snapshot(db_path) as connection:
            japan = _read_latest(connection, generated_at)
            return japan, read_us_proposal_in_snapshot(connection, generated_at=japan.generated_at)
    except _READ_ERRORS:
        japan = _view(generated_at, unavailable=True)
        return japan, unavailable_us_proposal(japan.generated_at)


def _read_latest(
    connection: sqlite3.Connection, generated_at: datetime | None
) -> LatestProposalView:
    try:
        records = ProposalRecordReader(connection)
        proposal_id = records.latest_id()
        proposal = (
            None
            if proposal_id is None
            else read_saved_proposal_view(connection, proposal_id, records)
        )
    except _READ_ERRORS:
        return _view(generated_at, unavailable=True)
    return _view(generated_at, proposal=proposal)


def _view(
    generated_at: datetime | None,
    *,
    proposal: SavedProposalView | None = None,
    unavailable: bool = False,
) -> LatestProposalView:
    # Stamp the projection after the first SQLite read pins the snapshot.
    return LatestProposalView(
        generated_at=generated_at if generated_at is not None else datetime.now(JST),
        status="unavailable" if unavailable else "empty" if proposal is None else "ready",
        error="保存済み提案を読み取れません。" if unavailable else None,
        proposal=proposal,
    )


def read_saved_proposal_view(
    connection: sqlite3.Connection, proposal_id: str, records: ProposalRecordReader
) -> SavedProposalView:
    proposal, pairs = load_proposal_with_assessments(connection, proposal_id)
    view = project_saved_proposal(proposal, pairs)
    view.corrections, view.human_reports = records.read(proposal)
    context = saved_proposal_report_context(connection, proposal, pairs)
    view.saved_market_context = project_saved_market_context(context.market)
    for item in view.items:
        assessment = item.assessment
        if assessment is not None and assessment.assessment_id in context.charts:
            item.assessment = assessment.model_copy(
                update={
                    "estimated_model_chart": EstimatedModelChartView.model_validate(
                        context.charts[assessment.assessment_id]
                    ),
                }
            )
    return view
