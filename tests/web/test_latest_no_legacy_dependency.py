import json
import sqlite3
from contextlib import closing
from datetime import timedelta

from tests.helpers.proposal import PUBLISHED
from tests.helpers.proposal_records import records_case as records_case
from tests.helpers.proposal_records import ref

from baibai_engine.investment_judgment.trade_proposal.contracts import (
    TradeProposal,
    load_proposal_draft,
    proposal_draft_sha256,
)
from baibai_web.sources.proposal import read_proposal_views

C = "investment-proposal-00000000-0000-4000-8000-000000000005"


def _newer_proposal(case, previous, proposal_id, minute):
    raw = previous.model_dump(mode="json")
    raw["proposal_id"] = proposal_id
    raw["published_at"] = (PUBLISHED + timedelta(minutes=minute)).isoformat()
    raw["review"]["draft_sha256"] = proposal_draft_sha256(load_proposal_draft(raw))
    current = TradeProposal.model_validate(raw)
    with closing(sqlite3.connect(case.app)) as c, c:
        c.execute(
            "INSERT INTO investment_proposal VALUES (?,?,?,?,?,?,?)",
            (
                proposal_id,
                current.as_of.isoformat(),
                current.prepared_at.isoformat(),
                current.published_at.isoformat(),
                current.request_scope,
                json.dumps(current.payload()),
                proposal_draft_sha256(current),
            ),
        )
        for index, item in enumerate(current.items):
            c.execute(
                "INSERT INTO investment_proposal_item VALUES (?,?,?,?,?)",
                (proposal_id, index, item.ticker, item.action, item.assessment_ref.assessment_id),
            )
    return current


def test_unrelated_unsupported_old_correction_does_not_disable_latest_v3(records_case):
    case, _, previous, service, draft = records_case
    current = _newer_proposal(case, previous, C, 3)
    service.correct(draft, expected_latest_ref=ref(current))
    assert read_proposal_views(case.app).latest.proposal.proposal_id == C
    with closing(sqlite3.connect(case.app)) as c, c:
        # Post-cutover reproduction: App has unrelated historical body now using retired format,
        # and a correction originally linked to it. No production DB/schema is touched.
        c.execute("DROP TRIGGER investment_proposal_immutable")
        c.execute(
            "UPDATE investment_proposal SET payload=json_set(payload,'$.schema_version',2) WHERE proposal_id=?",
            (previous.proposal_id,),
        )
    before = case.app.read_bytes()
    views = read_proposal_views(case.app)
    assert views.latest.status == "ready"
    assert views.latest.proposal.proposal_id == C
    assert views.history.status == "partial"
    assert previous.proposal_id in views.history.unavailable_proposal_ids
    assert case.app.read_bytes() == before

    # A new valid correction is not prevented by that unrelated unsupported group.
    newer = _newer_proposal(case, previous, C[:-1] + "6", 4)
    new_draft = draft.model_copy(
        update={
            "correction_id": "current-correction",
            "erroneous_ref": ref(newer),
            "replacement_ref": ref(current),
        }
    )
    saved = service.correct(new_draft, expected_latest_ref=ref(newer))
    assert service.correct(new_draft, expected_latest_ref=ref(current)) == saved
    latest = read_proposal_views(case.app).latest
    assert latest.status == "ready"
    assert latest.proposal.proposal_id == C
    assert latest.proposal.corrections == [saved]
