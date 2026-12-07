import json
import sqlite3
from contextlib import closing
from datetime import timedelta

import pytest
from tests.helpers.proposal import PUBLISHED
from tests.helpers.proposal_records import records_case as records_case
from tests.helpers.proposal_records import ref
from tests.helpers.serving import read_latest_proposal

from baibai_engine.investment_judgment.trade_proposal.contracts import (
    TradeProposal,
    load_proposal_draft,
    proposal_draft_sha256,
)
from baibai_engine.storage.paths import APPLICATION_DB_PATH
from baibai_web.materialize import export_read_models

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
    assert read_latest_proposal(case.app).proposal.proposal_id == C
    with closing(sqlite3.connect(case.app)) as c, c:
        # Post-cutover reproduction: App has unrelated historical body now using retired format,
        # and a correction originally linked to it. No production DB/schema is touched.
        c.execute("DROP TRIGGER investment_proposal_immutable")
        c.execute(
            "UPDATE investment_proposal SET payload=json_set(payload,'$.schema_version',2) WHERE proposal_id=?",
            (previous.proposal_id,),
        )
    before = case.app.read_bytes()
    views = read_latest_proposal(case.app)
    assert views.status == "ready"
    assert views.proposal.proposal_id == C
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
    latest = read_latest_proposal(case.app)
    assert latest.status == "ready"
    assert latest.proposal.proposal_id == C
    assert latest.proposal.corrections == [saved]


@pytest.mark.parametrize("retire_current", [False, True], ids=["withdrawn-body", "current-body"])
def test_corrected_current_serving_uses_only_its_own_body(records_case, tmp_path, retire_current):
    case, _, previous, service, correction = records_case
    current = _newer_proposal(case, previous, C, 2)
    withdrawn = _newer_proposal(case, previous, C[:-1] + "6", 3)
    saved = service.correct(
        correction.model_copy(
            update={"erroneous_ref": ref(withdrawn), "replacement_ref": ref(current)}
        ),
        expected_latest_ref=ref(withdrawn),
    )
    app = tmp_path / APPLICATION_DB_PATH
    app.parent.mkdir(parents=True, exist_ok=True)
    case.app.rename(app)
    # Model a retired body in the synthetic App, without altering its receipt or the correction.
    with closing(sqlite3.connect(app)) as db, db:
        db.execute("DROP TRIGGER investment_proposal_immutable")
        db.execute(
            "UPDATE investment_proposal SET payload=json_set(payload,'$.schema_version',2) "
            "WHERE proposal_id=?",
            (current.proposal_id if retire_current else withdrawn.proposal_id,),
        )

    out = tmp_path / "serving"
    export_read_models(tmp_path, out)
    view = json.loads((out / "views/latest-proposal.json").read_text())
    if retire_current:
        # The still-readable unrelated original is not a fallback for the named current report.
        assert view["status"] == "unavailable"
        assert view["proposal"] is None
    else:
        assert view["status"] == "ready"
        assert view["error"] is None
        report = view["proposal"]
        assert report["proposal_id"] == current.proposal_id
        assert [item["ticker"] for item in report["items"]] == [
            item.ticker for item in current.items
        ]
        assert report["corrections"] == [saved.model_dump(mode="json")]
