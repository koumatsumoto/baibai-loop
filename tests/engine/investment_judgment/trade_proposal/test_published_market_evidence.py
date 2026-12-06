"""現行V5の署名済み提案に紐づく市場判断は後日の判断に置換しない。"""

from contextlib import closing
from datetime import timedelta

import pytest
from tests.engine.investment_judgment.trade_proposal.test_saved_market_context import (
    _market_document,
)
from tests.helpers import proposal as helper
from tests.helpers.assessment_history import publish_at_declared_time

from baibai_engine.investment_judgment.market_assessment.projection import assessment_projection
from baibai_engine.investment_judgment.market_assessment.query import assessment_by_id
from baibai_engine.investment_judgment.trade_proposal.query import saved_proposal_market_context
from baibai_engine.investment_judgment.trade_proposal.service import TradeProposalService
from baibai_engine.investment_judgment.workflow.selection import saved_market_assessment
from baibai_engine.storage.sqlite.application.read import connect_read_only
from baibai_web.sources.proposal import read_proposal_views


def _case(tmp_path, monkeypatch, *, market=True):
    original = helper.seed_generated_selection

    def with_market(**kwargs):
        if not market:
            return original(**kwargs)
        document = _market_document()
        publish_at_declared_time(kwargs["db"], document, expected_head=None)
        selected = original(**kwargs)
        record = assessment_by_id(kwargs["db"], context_id=document.context_id)
        assert record is not None
        projection = assessment_projection(record, as_of=selected.research_as_of)
        return selected.model_copy(
            update={
                "inputs": selected.inputs.model_copy(
                    update={"saved_market_context_assessment": projection}
                )
            }
        )

    monkeypatch.setattr(helper, "seed_generated_selection", with_market)
    case = helper.backend_case(tmp_path)
    proposal = TradeProposalService(
        case.app,
        listing_reader=case.listing_reader,
        sqlite_path=case.market,
        clock=lambda: helper.PUBLISHED,
    ).publish(helper.reviewed_proposal(case))
    return case, proposal


@pytest.mark.parametrize("market", [False, True])
def test_published_market_evidence_stays_fixed_without_current_sources(
    tmp_path, monkeypatch, market
):
    case, proposal = _case(tmp_path, monkeypatch, market=market)
    expected = saved_market_assessment(case.selected)
    assert (expected is not None) is market
    publish_at_declared_time(
        case.app,
        _market_document(suffix="later", published_at=helper.PUBLISHED + timedelta(days=1)),
        expected_head=proposal.market_context_assessment_id,
    )
    case.runs.rename(tmp_path / "retained-runs.sqlite")
    case.market.rename(tmp_path / "retained-market.sqlite")
    before = case.app.read_bytes()
    with closing(connect_read_only(case.app)) as connection:
        result = saved_proposal_market_context(connection, proposal)
    assert result["status"] == ("retained" if market else "not_recorded")
    assert result["assessment"] == expected
    assert (
        helper.read_saved_proposal(proposal_id=proposal.proposal_id, db_path=case.app) == proposal
    )
    latest = read_proposal_views(case.app).latest
    assert latest.proposal.proposal_id == proposal.proposal_id
    assert latest.proposal.saved_market_context.assessment == expected
    assert case.app.read_bytes() == before


@pytest.mark.parametrize(
    ("mismatch", "reason"),
    [
        ("operation_id", "operation_not_found"),
        ("selection_sha256", "selection_hash_mismatch"),
        ("market_reference", "market_context_reference_mismatch"),
    ],
)
def test_published_market_evidence_requires_exact_proposal_scope_and_market_id(
    tmp_path, monkeypatch, mismatch, reason
):
    case, proposal = _case(tmp_path, monkeypatch)
    if mismatch == "market_reference":
        changed = proposal.model_copy(update={"market_context_assessment_id": "different-market"})
    else:
        changed = proposal.model_copy(
            update={
                "research_scope": proposal.research_scope.model_copy(update={mismatch: "f" * 64})
            }
        )
    before = case.app.read_bytes()
    with closing(connect_read_only(case.app)) as connection:
        result = saved_proposal_market_context(connection, changed)
    assert result["status"] == "unavailable"
    assert result["reason"] == reason
    assert result["assessment"] is None
    assert case.app.read_bytes() == before
