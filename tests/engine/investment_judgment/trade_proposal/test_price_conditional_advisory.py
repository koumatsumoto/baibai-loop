"""Economic direction can be saved without authoring order terms."""

import sqlite3
from contextlib import closing
from datetime import date, timedelta

import pytest
import yaml
from tests.helpers.assessment_v1 import assessment_id, pair_payload, update_review_hash
from tests.helpers.proposal import PREPARED, PUBLISHED, backend_case, bind_review, reviewed_proposal
from tests.helpers.serving import read_latest_proposal

from baibai_engine.cli.investment_judgment import main
from baibai_engine.investment_judgment.stock_assessment.store import AssessmentStoreService
from baibai_engine.investment_judgment.trade_proposal.contracts import proposal_draft_sha256
from baibai_engine.investment_judgment.trade_proposal.preview import preview_current_terms
from baibai_engine.portfolio.holdings.market_observations import read_order_session_bounds


def _author(
    tmp_path,
    *,
    gap="session",
    ceiling="1000",
    report_session_gap=True,
    price_only=False,
    cash_yen=300000,
):
    case = backend_case(tmp_path, cash_yen=cash_yen)
    if gap in {"rights", "rights_expired"} or price_only:
        document, review = pair_payload(
            review_number=91,
            price_case="not_supported_at_quote" if price_only else "supported_at_quote",
        )
        if price_only:
            document["price_value_case"]["price_only_condition"] = {
                "ceiling_yen": "1000",
                "explanation": "同じ事業・一株の権利を買う場合に限り1000円まで比較できる。",
            }
    if gap in {"rights", "rights_expired"}:
        final_day = "2026-10-14" if gap == "rights_expired" else "2026-10-16"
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
    if gap in {"rights", "rights_expired"} or price_only:
        update_review_hash(document, review)
        case.pair = AssessmentStoreService(
            case.app, clock=lambda: PREPARED
        ).publish_reviewed_assessment(
            assessment_id(91), document, review, supersedes_id=case.pair.assessment_id
        )
        case.operations.record_assessment(
            case.operation.operation_id, case.pair.assessment_id, now=PREPARED
        )
    raw = reviewed_proposal(case, action="defer").payload()
    with closing(sqlite3.connect(case.market)) as db, db:
        if gap in {"session", "quote", "rights", "classification"}:
            db.execute("DELETE FROM jquants_market_calendar WHERE day > '2026-10-14'")
        if gap in {"quote", "quote_only"}:
            db.execute("DELETE FROM jquants_daily_bars WHERE ticker='1234'")
            raw["inputs"]["quotes"] = []
    if gap in {"classification", "classification_only"}:
        case.listing_path.unlink()
        raw["inputs"]["security_classification"] = []
    item = raw["items"][0]
    del item["blockers"], item["resume_conditions"]
    item.update(
        action="buy",
        timing="wait_limit",
        terms=None,
        proposed_limit_yen=ceiling,
        terms_unavailable_reasons=[
            {"code": "order_session_unknown", "message": "次の立会はまだ確認できない。"}
        ]
        if report_session_gap
        else [],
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


@pytest.mark.parametrize(
    ("session_confirmed", "cash_yen"), [(True, 300000), (False, 300000), (True, 95000)]
)
def test_reviewed_economic_advice_can_publish_without_generating_an_order(
    tmp_path, capsys, session_confirmed, cash_yen
):
    case, draft, path = _author(
        tmp_path,
        gap="none" if session_confirmed else "session",
        report_session_gap=not session_confirmed,
        price_only=session_confirmed,
        cash_yen=cash_yen,
    )
    bounds = read_order_session_bounds(sqlite_path=case.market, now=PUBLISHED)
    assert bounds.confirmed_session == (date(2026, 10, 15) if session_confirmed else None)
    stored_ledger = _ledger_bytes(case.app)
    assert main(_args("trade-proposal-check", path, case), now=PUBLISHED) == 0
    checked = yaml.safe_load(capsys.readouterr().out)
    assert checked["review_binding"] == "match"
    assert checked["blockers"] == []
    calculation = checked["calculations"]["1234"]
    assert calculation["quantity"] == 0
    assert calculation["maximum_quantity"] is None
    assert calculation["capital_comparison"] is None
    assert calculation["maximum_price_yen"] is not None
    funds_blockers = {"available_cash_below_board_lot"} if cash_yen < 100000 else set()
    if session_confirmed:
        assert {b["code"] for b in calculation["hard_blockers"]} == funds_blockers
        assert calculation["current_price_above_maximum"] is True
    assert main(_args("trade-proposal-publish", path, case), now=PUBLISHED) == 0
    saved = yaml.safe_load(capsys.readouterr().out)
    assert saved["items"][0]["action"] == "buy"
    assert saved["items"][0]["terms"] is None
    assert saved["items"][0]["timing"] == "wait_limit"
    assert saved["review"]["draft_sha256"] == proposal_draft_sha256(draft)
    with closing(sqlite3.connect(case.app)) as db:
        assert not db.execute(
            "SELECT 1 FROM position_decision_reference WHERE proposal_id=?", (draft.proposal_id,)
        ).fetchone()
    operation = case.operations.complete(
        case.operation.operation_id,
        proposal_id=draft.proposal_id,
        result="経済比較は完了。注文条件の作成なし。",
        next="注文条件が必要なら現状を再確認し、別の提案と独立査読を用意する。",
        completed_at=PUBLISHED + timedelta(seconds=1),
    )
    assert operation.status == "completed"
    view = read_latest_proposal(case.app, generated_at=PUBLISHED)
    assert view.status == "ready"
    [item] = view.proposal.items
    expected_reasons = [] if session_confirmed else ["order_session_unknown"]
    assert [reason.code for reason in item.terms_unavailable_reasons] == expected_reasons
    assert item.saved_buy_comparison is None
    assert item.economic_decision == "price_conditional_allocation"
    assert item.terms is None
    # A subsequently available session does not turn the saved advice into permission.
    if not session_confirmed:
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
    for preview_calculation in ("saved_ceiling_calculation", "current_quote_calculation"):
        assert row[preview_calculation]["quantity"] == 0
        assert row[preview_calculation]["maximum_quantity"] is None
        assert row[preview_calculation]["capital_comparison"] is None
    assert row["saved_limit_revalidation"] is None
    assert {b["code"] for b in row["blockers"]} == {"order_terms_unconfirmed"} | funds_blockers
    assert _ledger_bytes(case.app) == stored_ledger


@pytest.mark.parametrize(
    ("gap", "ceiling", "report_session_gap", "code"),
    [
        ("session", "1099", True, "limit_above_pmax"),
        ("quote", "1000", True, "quote_missing_or_stale"),
        ("rights", "1000", True, "right_acquisition_unconfirmed"),
        ("classification", "1000", True, "terms_unavailable_reasons_differ"),
        ("none", "1000", True, "terms_unavailable_reasons_differ"),
        ("none", "1099", False, "limit_above_pmax"),
        ("quote_only", "1000", False, "quote_missing_or_stale"),
        ("rights_expired", "1000", False, "right_acquisition_expired"),
        ("classification_only", "1000", False, "terms_unavailable_reasons_differ"),
        ("session", "1000", False, "terms_unavailable_reasons_differ"),
    ],
)
def test_advice_cannot_skip_other_price_or_order_evidence(
    tmp_path, capsys, gap, ceiling, report_session_gap, code
):
    case, _, path = _author(
        tmp_path, gap=gap, ceiling=ceiling, report_session_gap=report_session_gap
    )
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
