"""Proposalの訂正・人間報告は金融判断/取引の書換えではない。全入力は架空。"""

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta

import pytest
from pydantic import ValidationError
from tests.helpers.proposal import PUBLISHED, backend_case, reviewed_proposal
from tests.helpers.proposal_records import SECOND_PROPOSAL_ID, ref, snapshot
from tests.helpers.proposal_records import records_case as records_case
from tests.helpers.serving import read_latest_proposal

from baibai_engine.cli import investment_judgment
from baibai_engine.investment_judgment.trade_proposal.contracts import (
    ProposalConflictError,
    proposal_draft_sha256,
)
from baibai_engine.investment_judgment.trade_proposal.preview import preview_current_terms
from baibai_engine.investment_judgment.trade_proposal.query import load_latest_investment_proposal
from baibai_engine.investment_judgment.trade_proposal.record_contracts import (
    HumanProposalReport,
    HumanProposalReportDraft,
    ProposalCorrectionDraft,
)
from baibai_engine.investment_judgment.trade_proposal.records import ProposalRecordService
from baibai_engine.investment_judgment.trade_proposal.service import TradeProposalService
from baibai_engine.storage.sqlite.application.read import connect_read_only

C = "investment-proposal-00000000-0000-4000-8000-000000000005"


def test_correction_report_serving_and_preview_preserve_originals_and_ledger(records_case):
    case, a, b, service, draft = records_case
    before = snapshot(case.app)
    corrected = service.correct(draft, expected_latest_ref=ref(b))
    assert service.correct(draft, expected_latest_ref=ref(b)) == corrected
    report = HumanProposalReportDraft(
        report_id="synthetic-report",
        proposal_ref=ref(a),
        outcome="not_purchased",
        statement="今回は購入しなかった。",
        reported_at=PUBLISHED + timedelta(minutes=10),
        reason_quote="今回は待つ。",
        context_summary="担当者による合成の文脈要約。",
    )
    saved = service.report(report)
    assert service.report(report) == saved
    assert saved.subject_at is None
    assert snapshot(case.app) == before
    with closing(connect_read_only(case.app)) as c:
        assert load_latest_investment_proposal(c).proposal_id == a.proposal_id
    view = read_latest_proposal(case.app).proposal
    assert view.proposal_id == a.proposal_id
    assert view.published_at == a.published_at
    assert view.items[0].terms.limit_price_yen == "1000"
    assert view.corrections[0] == corrected
    assert view.human_reports[0] == saved
    preview = preview_current_terms(
        proposal_id=a.proposal_id,
        db_path=case.app,
        listing_reader=case.listing_reader,
        sqlite_path=case.market,
        now=PUBLISHED + timedelta(days=1),
    )
    assert preview.status == "blocked"
    assert any(x.code == "valuation_basis_requires_refresh" for x in preview.change_reasons)
    assert preview.records["human_reports"][0]["outcome"] == "not_purchased"
    assert snapshot(case.app) == before


@pytest.mark.parametrize("archived", ["withdrawn", "replacement"])
def test_correction_retry_still_requires_both_bodies(records_case, archived):
    case, a, b, service, draft = records_case
    corrected = service.correct(draft, expected_latest_ref=ref(b))
    with closing(sqlite3.connect(case.app)) as connection, connection:
        connection.execute("DROP TRIGGER investment_proposal_immutable")
        connection.execute(
            "UPDATE investment_proposal SET payload=json_set(payload,'$.schema_version',2) "
            "WHERE proposal_id=?",
            (b.proposal_id if archived == "withdrawn" else a.proposal_id,),
        )
    with pytest.raises(ValidationError, match="schema_version"):
        service.correct(draft, expected_latest_ref=ref(b))
    if archived == "withdrawn":
        assert service.read(a.proposal_id)["corrections"] == [corrected.model_dump(mode="json")]
    else:
        # A is the selected current candidate here; never skip to an older proposal.
        assert read_latest_proposal(case.app).status == "unavailable"


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("draft_sha256", "0" * 64),
        ("published_at", (PUBLISHED - timedelta(days=1)).isoformat()),
        ("published_at", (PUBLISHED + timedelta(days=1)).isoformat()),
    ],
    ids=["different-receipt", "replacement-not-earlier", "correction-before-publication"],
)
def test_withdrawn_receipt_must_match_identity_rank_and_record_time(records_case, column, value):
    case, _a, b, service, draft = records_case
    service.correct(draft, expected_latest_ref=ref(b))
    with closing(sqlite3.connect(case.app)) as connection, connection:
        connection.execute("DROP TRIGGER investment_proposal_immutable")
        connection.execute(
            f"UPDATE investment_proposal SET {column}=? WHERE proposal_id=?", (value, b.proposal_id)
        )
    assert read_latest_proposal(case.app).status == "unavailable"


def test_human_report_reads_order_by_receipt_instant_without_changing_saved_records(records_case):
    case, a, b, service, correction = records_case
    before = snapshot(case.app)
    corrected = service.correct(correction, expected_latest_ref=ref(b))
    receipts = [
        ("report-late", "2026-10-14T09:00:00+00:00"),
        ("report-early", "2026-10-14T17:30:00+09:00"),
        ("report-tie-a", "2026-10-14T18:00:00.000001+09:00"),
        ("report-tie-z", "2026-10-14T09:00:00.000001+00:00"),
        ("report-micro", "2026-10-14T09:00:00.000002+00:00"),
    ]
    drafts, saved = {}, {}
    for report_id, receipt in receipts:
        draft = HumanProposalReportDraft(
            report_id=report_id,
            proposal_ref=ref(a),
            outcome="not_purchased",
            statement="合成の非購入報告。",
            reported_at=PUBLISHED + timedelta(minutes=10),
        )
        drafts[report_id] = draft
        recorded_at = datetime.fromisoformat(receipt)
        writer = ProposalRecordService(case.app, clock=lambda at=recorded_at: at)
        saved[report_id] = writer.report(draft)

    query = (
        "SELECT report_id,recorded_at,payload FROM proposal_human_report "
        "WHERE proposal_id=? ORDER BY report_id"
    )
    with closing(connect_read_only(case.app)) as connection:
        stored_before = [
            tuple(row) for row in connection.execute(query, (a.proposal_id,)).fetchall()
        ]
    assert {row[0]: row[1] for row in stored_before} == dict(receipts)
    expected = ["report-early", "report-late", "report-tie-a", "report-tie-z", "report-micro"]
    records = service.read(a.proposal_id)
    assert records["human_reports"] == [
        saved[report_id].model_dump(mode="json") for report_id in expected
    ]
    assert records["corrections"] == [corrected.model_dump(mode="json")]
    # A retry after later receipts retains its original receipt, even with an older clock.
    assert service.report(drafts["report-late"]) == saved["report-late"]
    view = read_latest_proposal(case.app).proposal
    assert view.proposal_id == a.proposal_id
    assert view.human_reports == [saved[report_id] for report_id in expected]
    assert view.corrections == [corrected]
    preview = preview_current_terms(
        proposal_id=a.proposal_id,
        db_path=case.app,
        listing_reader=case.listing_reader,
        sqlite_path=case.market,
        now=PUBLISHED + timedelta(days=1),
    )
    assert preview.records == records
    with closing(connect_read_only(case.app)) as connection:
        assert [
            tuple(row) for row in connection.execute(query, (a.proposal_id,)).fetchall()
        ] == stored_before
    assert snapshot(case.app) == before


def test_report_retry_reads_only_its_receipt_while_full_read_checks_all_reports(records_case):
    case, a, b, service, _draft = records_case
    draft = HumanProposalReportDraft(
        report_id="valid-receipt",
        proposal_ref=ref(a),
        outcome="not_purchased",
        statement="今回は購入しなかった。",
        reported_at=PUBLISHED,
    )
    saved = service.report(draft)
    wrong = HumanProposalReport(
        report_id="mismatched-receipt",
        proposal_ref=ref(a).model_copy(update={"draft_sha256": ref(b).draft_sha256}),
        outcome="not_purchased",
        statement="合成の非購入報告。",
        reported_at=PUBLISHED,
        recorded_at=PUBLISHED,
    )
    with closing(sqlite3.connect(case.app)) as connection, connection:
        connection.execute(
            "INSERT INTO proposal_human_report VALUES (?,?,?,?)",
            (wrong.report_id, a.proposal_id, PUBLISHED.isoformat(), wrong.model_dump_json()),
        )
    assert service.report(draft) == saved
    with pytest.raises(ProposalConflictError):
        service.read(a.proposal_id)
    assert service.read(b.proposal_id)["human_reports"] == []


@pytest.mark.parametrize("delay", [30, 180], ids=["between", "after"])
def test_unrelated_proposal_remains_latest_when_old_replacement_is_archived(records_case, delay):
    case, a, b, service, draft = records_case
    # Add an otherwise exact immutable synthetic proposal between A/B or after B;
    # normal proposal publication of the closed Operation must remain forbidden.
    from baibai_engine.investment_judgment.trade_proposal.contracts import TradeProposal

    raw = b.model_dump(mode="json")
    raw["proposal_id"] = C
    raw["published_at"] = (PUBLISHED + timedelta(seconds=delay)).isoformat()
    from baibai_engine.investment_judgment.trade_proposal.contracts import load_proposal_draft

    raw["review"]["draft_sha256"] = proposal_draft_sha256(load_proposal_draft(raw))
    p = TradeProposal.model_validate(raw)
    with closing(sqlite3.connect(case.app)) as c, c:
        c.execute(
            "INSERT INTO investment_proposal VALUES (?,?,?,?,?,?,?)",
            (
                C,
                str(p.as_of),
                p.prepared_at.isoformat(),
                p.published_at.isoformat(),
                p.request_scope,
                json.dumps(p.payload()),
                proposal_draft_sha256(p),
            ),
        )
        for index, item in enumerate(p.items):
            c.execute(
                "INSERT INTO investment_proposal_item VALUES (?,?,?,?,?)",
                (C, index, item.ticker, item.action, item.assessment_ref.assessment_id),
            )
    if p.published_at > b.published_at:
        with pytest.raises(ProposalConflictError, match="latest changed"):
            service.correct(draft, expected_latest_ref=ref(b))
    service.correct(draft, expected_latest_ref=ref(max((p, b), key=lambda item: item.published_at)))
    with closing(sqlite3.connect(case.app)) as connection, connection:
        connection.execute("DROP TRIGGER investment_proposal_immutable")
        connection.execute(
            "UPDATE investment_proposal SET payload=json_set(payload,'$.schema_version',2) "
            "WHERE proposal_id=?",
            (a.proposal_id,),
        )
    result = read_latest_proposal(case.app)
    assert result.status == "ready"
    assert result.proposal.proposal_id == C


def test_exact_refs_duplicates_cycles_chains_and_immutable(records_case):
    case, a, b, service, draft = records_case
    bad = draft.model_copy(
        update={"erroneous_ref": ref(b).model_copy(update={"draft_sha256": "0" * 64})}
    )
    with pytest.raises(ProposalConflictError, match="exact reference"):
        service.correct(bad, expected_latest_ref=ref(b))
    reverse = draft.model_copy(update={"erroneous_ref": ref(a), "replacement_ref": ref(b)})
    with pytest.raises(ProposalConflictError, match="earlier"):
        service.correct(reverse, expected_latest_ref=ref(b))
    service.correct(draft, expected_latest_ref=ref(b))
    with pytest.raises((ProposalConflictError, sqlite3.IntegrityError)):
        service.correct(
            draft.model_copy(update={"correction_id": "second"}), expected_latest_ref=ref(a)
        )
    with pytest.raises(ProposalConflictError, match="immutable"):
        service.correct(
            draft.model_copy(update={"reason": "different"}), expected_latest_ref=ref(a)
        )
    with closing(sqlite3.connect(case.app)) as c:
        for query in [
            "UPDATE proposal_correction SET payload='{}'",
            "DELETE FROM proposal_correction",
        ]:
            with pytest.raises(sqlite3.IntegrityError, match="immutable"):
                c.execute(query)
        assert c.execute("SELECT COUNT(*) FROM proposal_correction").fetchone()[0] == 1


def test_cli_report_roundtrip_and_conflicting_report(records_case, tmp_path, capsys):
    case, a, b, service, _draft = records_case
    report = HumanProposalReportDraft(
        report_id="report-cli",
        proposal_ref=ref(a),
        outcome="not_purchased",
        statement="購入しなかった。",
        reported_at=PUBLISHED + timedelta(minutes=5),
    )
    path = tmp_path / "report.json"
    path.write_text(report.model_dump_json())
    assert (
        investment_judgment.main(["proposal-records", "--db", str(case.app), "report", str(path)])
        == 0
    )
    assert (
        investment_judgment.main(["proposal-records", "--db", str(case.app), "show", a.proposal_id])
        == 0
    )
    assert "not_purchased" in capsys.readouterr().out
    with pytest.raises(ProposalConflictError, match="immutable"):
        service.report(report.model_copy(update={"statement": "changed"}))

    with pytest.raises(ProposalConflictError, match="immutable"):
        service.report(report.model_copy(update={"proposal_ref": ref(b)}))


@pytest.mark.parametrize("command", ["report", "correct"])
@pytest.mark.parametrize(
    "state", ["missing_parent", "missing_file", "unwritten", "unversioned", "unsupported"]
)
def test_record_append_does_not_initialize_or_migrate_another_store(
    records_case, tmp_path, capsys, command, state
):
    case, a, b, _service, correction = records_case
    app = tmp_path / "other" / "app #1?.sqlite"
    if state != "missing_parent":
        app.parent.mkdir()
    if state == "unwritten":
        app.touch()
    elif state in {"unversioned", "unsupported"}:
        with closing(sqlite3.connect(app)) as connection, connection:
            connection.execute("CREATE TABLE unrelated_state(value TEXT)")
            connection.execute("INSERT INTO unrelated_state VALUES ('retained')")
            if state == "unsupported":
                connection.execute("PRAGMA user_version=999")
    draft = tmp_path / "record.json"
    if command == "report":
        draft.write_text(
            HumanProposalReportDraft(
                report_id="synthetic-not-purchased",
                proposal_ref=ref(a),
                outcome="not_purchased",
                statement="合成の非購入報告。",
                reported_at=PUBLISHED + timedelta(minutes=5),
            ).model_dump_json()
        )
        arguments = [command, str(draft)]
    else:
        draft.write_text(correction.model_dump_json())
        arguments = [
            command,
            str(draft),
            "--expected-latest-id",
            b.proposal_id,
            "--expected-latest-sha256",
            proposal_draft_sha256(b),
        ]
    entries_before = set(tmp_path.rglob("*"))
    original = case.app.read_bytes()
    before = app.read_bytes() if app.exists() else None

    assert investment_judgment.main(["proposal-records", "--db", str(app), *arguments]) == 3

    assert capsys.readouterr().out == ""
    assert (app.read_bytes() if app.exists() else None) == before
    assert set(tmp_path.rglob("*")) == entries_before
    assert case.app.read_bytes() == original


@pytest.mark.parametrize("already_corrected", [False, True])
def test_active_completion_validates_exact_correction_as_of_and_never_redirects(
    tmp_path, already_corrected, monkeypatch
):
    from baibai_engine.investment_judgment.workflow.operation import service as op_owner
    from baibai_engine.investment_judgment.workflow.operation.progress import progress_binding

    case = backend_case(tmp_path)
    first = TradeProposalService(
        case.app,
        listing_reader=case.listing_reader,
        sqlite_path=case.market,
        clock=lambda: PUBLISHED,
    ).publish(reviewed_proposal(case))
    wrong = TradeProposalService(
        case.app,
        listing_reader=case.listing_reader,
        sqlite_path=case.market,
        clock=lambda: PUBLISHED + timedelta(minutes=1),
    ).publish(reviewed_proposal(case, action="no_action", proposal_id=SECOND_PROPOSAL_ID))
    instant = PUBLISHED + timedelta(minutes=2)
    correction_time = instant if already_corrected else instant + timedelta(microseconds=1)
    ProposalRecordService(case.app, clock=lambda: correction_time).correct(
        ProposalCorrectionDraft(
            correction_id="correct-active",
            erroneous_ref=ref(wrong),
            replacement_ref=ref(first),
            reason="別の正式版を誤って発行したため。",
        ),
        expected_latest_ref=ref(wrong),
    )
    op_id = case.operation.operation_id
    notes = {"result": "選定と成果を確定", "next": "採否は別"}
    before = snapshot(case.app)
    if already_corrected:
        with pytest.raises(op_owner.OperationCompletionError, match="corrected"):
            case.operations.complete(
                op_id, proposal_id=wrong.proposal_id, completed_at=instant, **notes
            )
        assert snapshot(case.app) == before  # Aへも遷移しない。
    exact = first if already_corrected else wrong
    trace = []
    committed_rows = []
    open_writer = op_owner.connect_existing

    def traced(path):
        connection = open_writer(path)

        def observe(sql):
            trace.append(sql)
            if sql == "COMMIT":
                committed_rows.append(connection.total_changes)

        connection.set_trace_callback(observe)
        return connection

    monkeypatch.setattr(op_owner, "connect_existing", traced)
    complete = case.operations.complete(
        op_id, proposal_id=exact.proposal_id, completed_at=instant, **notes
    )
    assert progress_binding(complete.payload).proposal_ref.draft_sha256 == exact.review.draft_sha256
    assert (
        sum(
            "FROM investment_proposal WHERE proposal_id=" in sql and "request_scope,payload" in sql
            for sql in trace
        )
        == 1
    )
    assert committed_rows == [1]
    assert trace[0] == "BEGIN IMMEDIATE"
    assert trace[-1] == "COMMIT"
    after = snapshot(case.app)
    assert {k: v for k, v in before.items() if k != "operation_session"} == {
        k: v for k, v in after.items() if k != "operation_session"
    }
    trace.clear()
    earlier = instant - timedelta(microseconds=1)
    for retry_at in (earlier, instant, correction_time + timedelta(days=1)):
        assert (
            case.operations.complete(
                op_id, proposal_id=exact.proposal_id, completed_at=retry_at, **notes
            )
            == complete
        )
    retry = {"proposal_id": exact.proposal_id, **notes}
    for changed in (
        {"proposal_id": (wrong if already_corrected else first).proposal_id},
        {"proposal_id": None},
        {"result": "異なる結果"},
        {"next": "異なる次手"},
    ):
        with pytest.raises(op_owner.OperationConflictError, match="immutable"):
            case.operations.complete(op_id, **(retry | changed), completed_at=earlier)
    assert all("FROM operation_session" in sql for sql in trace if sql.startswith("SELECT"))
    assert not any(sql.startswith(("INSERT", "UPDATE", "DELETE")) for sql in trace)
    assert snapshot(case.app) == after
    assert committed_rows == [1, 0, 0, 0]
