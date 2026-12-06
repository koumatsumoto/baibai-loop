"""A current V5 decision keeps its signed proposal and human record exactly as published."""

import json
from contextlib import closing
from datetime import timedelta

from tests.helpers.proposal import PUBLISHED, backend_case, read_saved_proposal, reviewed_proposal

from baibai_engine.investment_judgment.trade_proposal.contracts import proposal_draft_sha256
from baibai_engine.investment_judgment.trade_proposal.query import (
    load_latest_investment_proposal,
    proposal_records,
)
from baibai_engine.investment_judgment.trade_proposal.record_contracts import (
    HumanProposalReportDraft,
    ProposalCorrectionDraft,
    ProposalReference,
)
from baibai_engine.investment_judgment.trade_proposal.records import ProposalRecordService
from baibai_engine.investment_judgment.trade_proposal.service import TradeProposalService
from baibai_engine.investment_judgment.workflow.operation.progress import progress_binding
from baibai_engine.investment_judgment.workflow.selection import selection_sha256
from baibai_engine.storage.sqlite.application.read import connect_read_only


def _reference(proposal):
    return ProposalReference(
        proposal_id=proposal.proposal_id, draft_sha256=proposal_draft_sha256(proposal)
    )


def _raw_proposal(connection, proposal_id):
    row = connection.execute(
        "SELECT payload, draft_sha256 FROM investment_proposal WHERE proposal_id=?", (proposal_id,)
    ).fetchone()
    assert row is not None
    return tuple(row)


def test_v5_signed_raw_latest_and_human_report_remain_exact(tmp_path):
    case = backend_case(tmp_path)
    assert case.selected.schema_version == 5

    def publish(at, **fields):
        return TradeProposalService(
            case.app, listing_reader=case.listing_reader, sqlite_path=case.market, clock=lambda: at
        ).publish(reviewed_proposal(case, **fields))

    original = publish(PUBLISHED)
    assert original.research_scope.selection_sha256 == selection_sha256(case.selected)
    with closing(connect_read_only(case.app)) as connection:
        raw = _raw_proposal(connection, original.proposal_id)
    assert json.loads(raw[0]) == original.model_dump(mode="json")
    assert raw[1] == original.review.draft_sha256

    mistaken = publish(
        PUBLISHED + timedelta(minutes=1),
        action="no_action",
        proposal_id="investment-proposal-00000000-0000-4000-8000-000000000004",
    )
    recorded_at = PUBLISHED + timedelta(hours=1)
    records = ProposalRecordService(case.app, clock=lambda: recorded_at)
    records.correct(
        ProposalCorrectionDraft(
            correction_id="synthetic-correction",
            erroneous_ref=_reference(mistaken),
            replacement_ref=_reference(original),
            reason="架空の担当者の誤記録を訂正する",
        ),
        expected_latest_ref=_reference(mistaken),
    )
    records.report(
        HumanProposalReportDraft(
            report_id="synthetic-report",
            proposal_ref=_reference(original),
            outcome="not_purchased",
            statement="今回は買わなかった",
            reported_at=PUBLISHED + timedelta(minutes=10),
            reason_quote="様子を見る",
            context_summary="架空の文脈",
        )
    )
    operation = case.operations.complete(
        case.operation.operation_id,
        proposal_id=original.proposal_id,
        completed_at=recorded_at + timedelta(seconds=1),
        result="検討完了",
        next="本人の判断は別記録",
    )
    assert operation.status == "completed"
    assert progress_binding(operation.payload).proposal_ref.draft_sha256 == raw[1]
    case.runs.unlink()  # Exact publication reads don't reconstruct a selection from Runs.

    before = case.app.read_bytes()
    assert read_saved_proposal(proposal_id=original.proposal_id, db_path=case.app) == original
    with closing(connect_read_only(case.app)) as connection:
        connection.execute("BEGIN")
        assert _raw_proposal(connection, original.proposal_id) == raw
        saved = load_latest_investment_proposal(connection)
        assert saved == original
        (report,) = proposal_records(connection, saved)["human_reports"]
        assert report["proposal_ref"] == _reference(original).model_dump(mode="json")
        assert report["outcome"] == "not_purchased"
        assert report["reason_quote"] == "様子を見る"
    assert case.app.read_bytes() == before
