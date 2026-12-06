"""Economic direction can be saved before an order session, never as order terms."""

import sqlite3
from contextlib import closing
from datetime import timedelta

import pytest
import yaml
from tests.helpers.assessment_v1 import assessment_id, pair_payload, update_review_hash
from tests.helpers.proposal import PREPARED, PUBLISHED, backend_case, bind_review, reviewed_proposal

from baibai_engine.cli.investment_judgment import main
from baibai_engine.investment_judgment.stock_assessment.store import AssessmentStoreService
from baibai_engine.investment_judgment.trade_proposal.contracts import proposal_draft_sha256
from baibai_engine.investment_judgment.trade_proposal.preview import preview_current_terms
from baibai_web.sources.proposal import read_latest_proposal


def _author(tmp_path, *, gap="session", ceiling="1000"):
    case = backend_case(tmp_path)
    if gap == "rights":
        document, review = pair_payload(review_number=91)
        final_day = "2026-10-16"
        document["input_snapshot"]["facts"].append(
            {
                "fact_id": "eligible-trade-date",
                "fact_kind": "last_eligible_trade_date",
                "value": final_day,
                "unit": "date",
                "as_of": "2026-10-14",
                "source_ids": ["annual"],
            }
        )
        document["price_value_case"]["value_fact_ids"].append("eligible-trade-date")
        document["price_value_case"]["acquisition_limit"] = {
            "value_fact_id": "eligible-trade-date",
            "last_eligible_trade_date": final_day,
        }
        update_review_hash(document, review)
        case.pair = AssessmentStoreService(
            case.app, clock=lambda: PREPARED
        ).publish_reviewed_assessment(
            assessment_id(91), document, review, supersedes_id=case.pair.assessment_id
        )
        case.operations.record_assessment(
            case.operation.operation_id, case.pair.assessment_id, now=PREPARED
        )
    concrete = reviewed_proposal(case)
    raw = concrete.payload()
    with closing(sqlite3.connect(case.market)) as db, db:
        if gap != "none":
            db.execute("DELETE FROM jquants_market_calendar WHERE day > '2026-10-14'")
        if gap == "quote":
            db.execute("DELETE FROM jquants_daily_bars WHERE ticker='1234'")
            raw["inputs"]["quotes"] = []
    if gap == "classification":
        case.listing_path.unlink()
        raw["inputs"]["security_classification"] = []
    raw["items"][0].update(
        terms=None,
        proposed_limit_yen=ceiling,
        terms_unavailable_reasons=[
            {"code": "order_session_unknown", "message": "次の立会はまだ確認できない。"}
        ],
        economic_decision="price_conditional_allocation",
        rationale="成長仮定の確信度は低いが、1株価値に見合う条件でだけ買いを検討する。注文はしない。",
    )
    draft = bind_review(raw, {case.pair.assessment_id: case.pair.document})
    path = tmp_path / "advisory.yml"
    path.write_text(yaml.safe_dump(draft.payload(), allow_unicode=True), encoding="utf-8")
    return case, draft, path


def _args(cmd, path, case):
    return [
        cmd,
        str(path),
        "--db",
        str(case.app),
        "--sqlite-path",
        str(case.market),
        *case.listing_args,
    ]


def _ledger_bytes(db):
    with closing(sqlite3.connect(db)) as connection:
        return connection.execute("SELECT * FROM ledger_event ORDER BY rowid").fetchall()


def test_reviewed_economic_advice_can_publish_without_generating_an_order(tmp_path, capsys):
    case, draft, path = _author(tmp_path)
    stored_ledger = _ledger_bytes(case.app)
    assert main(_args("trade-proposal-check", path, case), now=PUBLISHED) == 0
    checked = yaml.safe_load(capsys.readouterr().out)
    assert checked["review_binding"] == "match"
    assert checked["calculations"]["1234"]["quantity"] == 0
    assert checked["calculations"]["1234"]["maximum_quantity"] is None
    assert main(_args("trade-proposal-publish", path, case), now=PUBLISHED) == 0
    saved = yaml.safe_load(capsys.readouterr().out)
    assert saved["items"][0]["action"] == "buy"
    assert saved["items"][0]["terms"] is None
    assert saved["review"]["draft_sha256"] == proposal_draft_sha256(draft)
    with closing(sqlite3.connect(case.app)) as db:
        assert not db.execute(
            "SELECT 1 FROM position_decision_reference WHERE proposal_id=?", (draft.proposal_id,)
        ).fetchone()
    operation = case.operations.complete(
        case.operation.operation_id,
        proposal_id=draft.proposal_id,
        result="経済比較は完了。次立会未確認で注文なし。",
        next="注文条件が必要なら現状を再確認し、別の提案と独立査読を用意する。",
        completed_at=PUBLISHED + timedelta(seconds=1),
    )
    assert operation.status == "completed"
    view = read_latest_proposal(case.app, generated_at=PUBLISHED)
    assert view.status == "ready"
    [item] = view.proposal.items
    assert [reason.code for reason in item.terms_unavailable_reasons] == ["order_session_unknown"]
    assert item.saved_buy_comparison is None
    assert item.economic_decision == "price_conditional_allocation"
    assert item.terms is None
    # A subsequently available session does not turn the saved advice into permission.
    with closing(sqlite3.connect(case.market)) as db, db:
        db.execute("INSERT INTO jquants_market_calendar VALUES ('2026-10-15',1)")
    preview = preview_current_terms(
        db_path=case.app,
        listing_reader=case.listing_reader,
        sqlite_path=case.market,
        proposal_id=draft.proposal_id,
        now=PUBLISHED + timedelta(seconds=2),
    )
    [row] = preview.items
    assert preview.status == "blocked"
    assert row["saved_terms"] is None
    assert row["saved_ceiling_calculation"]["quantity"] == 0
    assert {b["code"] for b in row["blockers"]} == {"order_terms_unconfirmed"}
    assert _ledger_bytes(case.app) == stored_ledger


@pytest.mark.parametrize(
    ("gap", "ceiling", "code"),
    [
        ("session", "1099", "limit_above_pmax"),
        ("quote", "1000", "quote_missing_or_stale"),
        ("rights", "1000", "right_acquisition_unconfirmed"),
        ("classification", "1000", "terms_unavailable_reasons_differ"),
        ("none", "1000", "terms_unavailable_reasons_differ"),
    ],
)
def test_advice_cannot_skip_other_price_or_order_evidence(tmp_path, capsys, gap, ceiling, code):
    case, _, path = _author(tmp_path, gap=gap, ceiling=ceiling)
    before = case.app.read_bytes()
    assert main(_args("trade-proposal-check", path, case), now=PUBLISHED) == 3
    check = yaml.safe_load(capsys.readouterr().out)
    assert code in {b["code"] for b in check["blockers"]}
    assert main(_args("trade-proposal-publish", path, case), now=PUBLISHED) == 3
    assert case.app.read_bytes() == before


def test_concrete_terms_stay_unpublishable_without_a_confirmed_session(tmp_path, capsys):
    case, _, path = _author(tmp_path)
    concrete = reviewed_proposal(case)
    path.write_text(yaml.safe_dump(concrete.payload(), allow_unicode=True), encoding="utf-8")
    assert main(_args("trade-proposal-check", path, case), now=PUBLISHED) == 3
    check = yaml.safe_load(capsys.readouterr().out)
    assert "order_session_unknown" in {b["code"] for b in check["blockers"]}
