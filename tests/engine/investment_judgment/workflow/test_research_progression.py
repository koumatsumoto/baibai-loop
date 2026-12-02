"""正式選定から評価pair、保存提案、完成/未完成への進行を合成正本で確認する。"""

import json
import socket
import sqlite3
from contextlib import closing
from copy import deepcopy
from datetime import UTC, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError
from tests.helpers.assessment_v1 import NOW, assessment_id, pair_payload
from tests.helpers.db_seed import seed_ledger
from tests.helpers.generated_selection import seed_generated_selection
from tests.helpers.ledger import load_portfolio_ledger
from tests.helpers.operation_proposal import PUBLISHED, proposal_for, seed_proposal
from tests.helpers.research_selection import selection as make_selection
from tests.helpers.screening_sqlite import insert_daily_bars_from_closes

from baibai_engine.cli.operation import main as operation_main
from baibai_engine.investment_judgment.stock_assessment.document import AssessmentRef
from baibai_engine.investment_judgment.stock_assessment.store import (
    load_reviewed_assessment,
    publish_reviewed_assessment,
)
from baibai_engine.investment_judgment.trade_proposal.query import load_investment_proposal
from baibai_engine.investment_judgment.workflow.inputs import project_research_inputs
from baibai_engine.investment_judgment.workflow.operation import service as operation_owner
from baibai_engine.investment_judgment.workflow.operation.models import OperationPayload
from baibai_engine.investment_judgment.workflow.operation.progress import (
    ProposalRef,
    ResearchProgress,
    ReviewedTarget,
    progress_binding,
    proposal_scope,
    selection_binding,
    with_progress,
)
from baibai_engine.investment_judgment.workflow.operation.research_binding import (
    require_proposal_research_scope,
)
from baibai_engine.investment_judgment.workflow.operation.service import (
    OperationCompletionError,
    OperationConflictError,
    OperationService,
)
from baibai_engine.storage.sqlite.application.read import connect_read_only
from baibai_engine.storage.sqlite.application.write import connect_rw, initialize_database


@pytest.fixture
def case(tmp_path):
    db, market = tmp_path / "app.sqlite", tmp_path / "absent-market.sqlite"
    initialize_database(db)
    return db, market


def ledger_rows(db):
    with closing(sqlite3.connect(db)) as connection, connection:
        return connection.execute("SELECT payload FROM ledger_event ORDER BY append_seq").fetchall()


def seed_assessment(db, ticker="1234", *, number=1, now=NOW, as_of=None):
    as_of = NOW.date().isoformat() if as_of is None else as_of
    document, review = pair_payload(ticker=ticker, as_of=as_of, review_number=number + 100)
    with closing(connect_rw(db)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        publish_reviewed_assessment(
            connection, assessment_id(number), document, review, published_at=now
        )
    return assessment_id(number)


def start(case, tickers=(), *, scope="discover_new", now=NOW, initial_progress=None):
    db, _market = case
    runs = db.with_name("runs.sqlite")
    value = seed_generated_selection(runs=runs, db=db, now=now, tickers=tickers, scope=scope)
    payload = OperationPayload(
        checkpoint="合成依頼を明示開始", artifacts=(value.model_dump(mode="json"),)
    )
    if initial_progress is not None:
        payload = with_progress(payload, initial_progress)
    service = OperationService(db, runs_path=runs)
    operation = service.start(
        session_kind="position-review" if scope == "review_positions" else "capital-allocation",
        as_of=now.date(),
        started_at=now,
        ticker=tickers[0] if scope == "review_positions" and len(tickers) == 1 else None,
        payload=payload,
    )
    return service, operation


def reviewed_progress(db, identity):
    with closing(connect_read_only(db)) as connection:
        pair = load_reviewed_assessment(connection, identity)
    return ResearchProgress(
        outcomes=(
            ReviewedTarget(
                ticker=pair.document.input_snapshot.ticker,
                purpose="new",
                assessment_ref=AssessmentRef(
                    assessment_id=identity,
                    core_sha256=pair.core_sha256,
                    review_id=pair.review.review_id,
                ),
            ),
        )
    )


def finish(service, operation, proposal):
    return service.complete(
        operation.operation_id,
        proposal_id=proposal.proposal_id,
        result="調査結果を保存した",
        next="次の明示依頼",
        completed_at=PUBLISHED,
    )


def test_empty_selection_ends_with_reason_without_fabricating_proposal_or_confirmation(case):
    db, _ = case
    before = ledger_rows(db)
    service, operation = start(case)
    completed = service.complete(
        operation.operation_id,
        result="今回の条件に合う対象なし",
        next="次の明示依頼",
        completed_at=NOW,
    )
    assert completed.status == "completed"
    assert "human_confirmation" not in completed.payload.model_dump()
    assert ledger_rows(db) == before
    with closing(sqlite3.connect(db)) as connection, connection:
        assert connection.execute("SELECT count(*) FROM investment_proposal").fetchone()[0] == 0


def test_reviewed_a_and_unfinished_b_keep_complete_scope_and_distinct_actions(case):
    db, _ = case
    reference = seed_assessment(db)
    service, operation = start(case, ("1234", "5678"))
    service.record_assessment(operation.operation_id, reference, now=NOW)
    with pytest.raises(ValueError, match="covered"):
        proposal_for(service.get(operation.operation_id))
    service.record_unfinished(
        operation.operation_id,
        ticker="5678",
        reason="必要な一次資料を確認できない",
        references=("https://example.invalid/synthetic-disclosure",),
        now=NOW,
    )
    operation = service.get(operation.operation_id)
    proposal = proposal_for(operation)
    assert [item.action for item in proposal.items] == ["no_action", "defer"]
    assert [row.status for row in proposal.research_scope.outcomes] == ["reviewed", "unfinished"]
    with pytest.raises(OperationCompletionError, match="published Trade Proposal"):
        service.complete(
            operation.operation_id,
            result="調査結果を保存した",
            next="次の明示依頼",
            completed_at=PUBLISHED,
        )
    assert service.get(operation.operation_id) == operation
    seed_proposal(db, proposal)
    before = ledger_rows(db)
    completed = finish(service, operation, proposal)
    assert "human_confirmation" not in completed.payload.model_dump()
    assert (
        progress_binding(completed.payload).proposal_ref.draft_sha256
        == proposal.review.draft_sha256
    )
    assert ledger_rows(db) == before
    with pytest.raises(OperationConflictError, match="immutable"):
        service.record_assessment(operation.operation_id, reference, now=PUBLISHED)


def test_explicit_unresolved_acquisition_close_preserves_outcomes_and_releases_next_case(
    case, capsys
):
    db, _ = case
    reference = seed_assessment(db)
    service, operation = start(case, ("1234", "5678"))
    service.record_assessment(operation.operation_id, reference, now=NOW)
    args = [
        "--db",
        str(db),
        "--format",
        "json",
        "complete",
        operation.operation_id,
        "--result",
        "通常取得と代替の確認に失敗",
        "--next",
        "元資料の再公開後に新規調査",
    ]
    assert operation_main([*args, "--acquisition-unresolved"], now=PUBLISHED) == 1
    assert "requires a recorded acquisition failure" in capsys.readouterr().err
    pending = service.record_unfinished(
        operation.operation_id,
        ticker="5678",
        reason="一次資料の受領が503で中断",
        references=("synthetic:provider-status",),
        now=NOW,
        acquisition_failed=True,
    )
    snapshot = progress_binding(pending.payload)
    assert [outcome.status for outcome in snapshot.outcomes] == ["reviewed", "unfinished"]
    assert operation_main(args, now=PUBLISHED) == 1
    assert "required evidence acquisition failed" in capsys.readouterr().err
    assert service.get(operation.operation_id) == pending

    before = ledger_rows(db)
    for _ in range(2):
        assert operation_main([*args, "--acquisition-unresolved"], now=PUBLISHED) == 0
        assert json.loads(capsys.readouterr().out)["status"] == "completed"
    closed = service.get(operation.operation_id)
    assert progress_binding(closed.payload) == snapshot
    assert closed.payload.next == "元資料の再公開後に新規調査"
    assert operation_main(args, now=PUBLISHED) == 1
    assert "immutable" in capsys.readouterr().err
    assert ledger_rows(db) == before
    with closing(sqlite3.connect(db)) as connection, connection:
        assert connection.execute("SELECT count(*) FROM investment_proposal").fetchone()[0] == 0
    _, next_operation = start(case, ("9876",), now=PUBLISHED)
    assert next_operation.status == "active"
    assert next_operation.operation_id != closed.operation_id


def test_all_unfinished_with_bound_proposal_keeps_the_normal_completion_path(case):
    db, _ = case
    service, operation = start(case, ("1234",))
    operation = service.record_unfinished(
        operation.operation_id,
        ticker="1234",
        reason="研究不足",
        references=("synthetic-source",),
        now=NOW,
    )
    proposal = proposal_for(operation)
    seed_proposal(db, proposal)
    completed = finish(service, operation, proposal)
    assert progress_binding(completed.payload).outcomes[0].status == "unfinished"
    assert proposal.items[0].action == "defer"
    assert proposal.items[0].assessment_ref is None


def test_explicit_correction_to_unfinished_uses_current_outcomes_without_deleting_assessment(case):
    db, _ = case
    reference = seed_assessment(db)
    service, operation = start(case, ("1234",))
    service.record_assessment(operation.operation_id, reference, now=NOW)
    operation = service.record_unfinished(
        operation.operation_id,
        ticker="1234",
        reason="追加の反証により評価の前提を確認し直す",
        references=(reference, "synthetic-counterevidence"),
        now=PUBLISHED,
    )
    completed = service.complete(
        operation.operation_id,
        result="追加確認は未完了のまま今回の作業を終了",
        next="反証に対する一次資料を確認する",
        completed_at=PUBLISHED,
    )
    assert completed.status == "completed"
    assert progress_binding(completed.payload) == progress_binding(operation.payload)
    assert progress_binding(completed.payload).proposal_ref is None
    with closing(connect_read_only(db)) as connection:
        assert (
            connection.execute(
                "SELECT assessment_id FROM stock_assessment WHERE assessment_id=?", (reference,)
            ).fetchone()[0]
            == reference
        )


@pytest.mark.parametrize("action", ["hold", "sell"])
def test_holding_uses_common_assessment_reference_and_published_proposal_only(case, action):
    db, _ = case
    ledger = load_portfolio_ledger(Path("tests/fixtures/portfolio-ledger/representative.yaml"))
    seed_ledger(db, ledger)
    reference = seed_assessment(db, "2331")
    service, operation = start(case, ("2331",), scope="review_positions")
    operation = service.record_assessment(operation.operation_id, reference, now=NOW)
    before = ledger_rows(db)
    progress = progress_binding(operation.payload)
    assert progress.outcomes[0].purpose == "holding"
    assert progress.outcomes[0].assessment_ref.assessment_id == reference
    assert "draft" not in progress.model_dump_json()
    with pytest.raises(OperationCompletionError, match="published Trade Proposal"):
        service.complete(
            operation.operation_id,
            result="調査結果を保存した",
            next="次の明示依頼",
            completed_at=PUBLISHED,
        )
    proposal = proposal_for(operation, actions={"2331": action})
    seed_proposal(db, proposal)
    completed = finish(service, operation, proposal)
    assert completed.status == "completed"
    assert ledger_rows(db) == before
    assert proposal.items[0].position.original_assessment_ref is None
    assert proposal.items[0].position.original_reason_unavailable_reason


@pytest.mark.parametrize("partly_recorded", [False, True])
def test_selection_immutable_and_missing_outcomes_cannot_drop_targets(case, partly_recorded):
    db, _ = case
    service, operation = start(case, ("1234", "5678"))
    if partly_recorded:
        operation = service.record_unfinished(
            operation.operation_id,
            ticker="1234",
            reason="研究不足",
            references=("synthetic-source",),
            now=NOW,
        )
    with pytest.raises(OperationCompletionError, match="covered"):
        service.complete(
            operation.operation_id,
            result="調査結果を保存した",
            next="次の明示依頼",
            completed_at=PUBLISHED,
        )
    assert service.get(operation.operation_id) == operation
    assert ledger_rows(db) == []


@pytest.mark.parametrize("change", ["hash", "review", "outside", "purpose", "borrowed"])
def test_checkpoint_cannot_propagate_a_corrupt_persisted_outcome(case, change):
    db, _ = case
    reference = seed_assessment(db)
    service, operation = start(case, ("1234", "5678"))
    operation = service.record_assessment(operation.operation_id, reference, now=NOW)
    progress = progress_binding(operation.payload)
    outcome = progress.outcomes[0]
    if change in {"hash", "review"}:
        field, value = (
            ("core_sha256", "0" * 64)
            if change == "hash"
            else ("review_id", "assessment-review-00000000-0000-4000-8000-000000000099")
        )
        outcome = outcome.model_copy(
            update={"assessment_ref": outcome.assessment_ref.model_copy(update={field: value})}
        )
    else:
        update = (
            {"purpose": "holding"}
            if change == "purpose"
            else {"ticker": "5678" if change == "borrowed" else "9999"}
        )
        outcome = outcome.model_copy(update=update)
    corrupt = with_progress(operation.payload, ResearchProgress(outcomes=(outcome,)))
    with closing(connect_rw(db)) as connection, connection:
        connection.execute(
            "UPDATE operation_session SET payload=? WHERE operation_id=?",
            (corrupt.model_dump_json(), operation.operation_id),
        )
    with pytest.raises(ValueError, match=r"differs|unselected|outside"):
        service.checkpoint(operation.operation_id, note="new note", now=NOW)
    assert service.get(operation.operation_id).payload == corrupt


@pytest.mark.parametrize("later", [timedelta(microseconds=1), timedelta(minutes=1)])
def test_future_assessment_publication_cannot_be_recorded(case, later):
    db, _ = case
    reference = seed_assessment(db, now=NOW + later)
    service, operation = start(case, ("1234",))
    with pytest.raises(ValueError, match="precedes Assessment publication"):
        service.record_assessment(operation.operation_id, reference, now=NOW)
    assert service.get(operation.operation_id) == operation


@pytest.mark.parametrize(("days", "existing"), [(-1, False), (0, False), (1, False), (1, True)])
def test_record_assessment_cli_uses_fixed_research_date(case, capsys, days, existing):
    db, _ = case
    started_at = NOW + timedelta(days=days, minutes=1)
    record_at = max(NOW, started_at)
    if days < 0:
        service, operation = start(case, ("1234",), now=started_at)
        identity = seed_assessment(db)
    else:
        identity = seed_assessment(db)
        service, operation = start(case, ("1234",), now=started_at)
    if existing:
        operation = service.record_unfinished(
            operation.operation_id,
            ticker="1234",
            reason="今回の評価待ち",
            references=("synthetic-source",),
            now=record_at,
        )
    before = db.read_bytes()
    ledger = ledger_rows(db)
    exit_code = operation_main(
        [
            "--db",
            str(db),
            "--format",
            "json",
            "record-assessment",
            operation.operation_id,
            "--assessment-id",
            identity,
        ],
        now=record_at,
    )
    captured = capsys.readouterr()
    saved = service.get(operation.operation_id)
    if days > 0:
        assert exit_code == 1
        assert "assessment predates the fixed Research selection" in captured.err
        assert captured.out == ""
        assert saved == operation
        assert db.read_bytes() == before
    else:
        assert exit_code == 0
        assert captured.err == ""
        assert json.loads(captured.out)["operation_id"] == operation.operation_id
        assert progress_binding(saved.payload) == reviewed_progress(db, identity)
        assert saved.payload.artifacts[0] == operation.payload.artifacts[0]
    assert ledger_rows(db) == ledger


def test_start_rejects_initial_review_before_fixed_research_date(case):
    db, _ = case
    identity = seed_assessment(db)
    initial = reviewed_progress(db, identity)
    before = db.read_bytes()
    with pytest.raises(ValueError, match="assessment predates the fixed Research selection"):
        start(case, ("1234",), now=NOW + timedelta(days=1), initial_progress=initial)
    assert db.read_bytes() == before
    assert OperationService(db).active() is None
    assert reviewed_progress(db, identity) == initial


def test_retained_assessment_before_fixed_research_date_is_not_rebound(case):
    db, _ = case
    prior = NOW - timedelta(days=1)
    identity = seed_assessment(db, now=prior, as_of=prior.date().isoformat())
    service, operation = start(case, ("1234",))
    progress = reviewed_progress(db, identity)
    # Fixture represents an exact outcome already admitted before the date check existed.
    retained = with_progress(operation.payload, progress)
    with closing(connect_rw(db)) as connection, connection:
        connection.execute(
            "UPDATE operation_session SET payload=? WHERE operation_id=?",
            (retained.model_dump_json(), operation.operation_id),
        )
    before = db.read_bytes()
    operation = service.get(operation.operation_id)
    assert operation.payload == retained
    assert service.record_assessment(operation.operation_id, identity, now=NOW) == operation
    with pytest.raises(OperationCompletionError, match="published Trade Proposal"):
        service.complete(operation.operation_id, result="結果", next="次", completed_at=PUBLISHED)
    assert db.read_bytes() == before
    operation = service.checkpoint(operation.operation_id, note="続きの確認", now=NOW)
    assert operation.payload.artifacts == retained.artifacts
    proposal = proposal_for(operation)
    seed_proposal(db, proposal)
    ledger = ledger_rows(db)
    completed = finish(service, operation, proposal)
    assert completed.status == "completed"
    assert completed.payload.artifacts[0] == retained.artifacts[0]
    assert progress_binding(completed.payload).outcomes == progress.outcomes
    assert service.get(completed.operation_id) == completed
    assert reviewed_progress(db, identity) == progress
    assert ledger_rows(db) == ledger
    completed_bytes = db.read_bytes()
    assert finish(service, completed, proposal) == completed
    assert db.read_bytes() == completed_bytes


def test_retry_is_stable_and_checkpoint_cannot_remove_recorded_outcomes_or_reference(
    case, monkeypatch
):
    db, _ = case
    reference = seed_assessment(db)
    service, operation = start(case, ("1234",))
    operation = service.record_assessment(operation.operation_id, reference, now=NOW)
    with monkeypatch.context() as patch:
        patch.setattr(
            operation_owner,
            "connect_existing",
            lambda _path: pytest.fail("identical outcome retry must not open a writer"),
        )
        assert (
            service.record_assessment(operation.operation_id, reference, now=PUBLISHED) == operation
        )
    proposal = proposal_for(operation)
    seed_proposal(db, proposal)
    completed = finish(service, operation, proposal)
    assert (
        service.complete(
            operation.operation_id,
            proposal_id=proposal.proposal_id,
            result=completed.payload.result,
            next=completed.payload.next,
            completed_at=PUBLISHED + timedelta(days=1),
        )
        == completed
    )
    with pytest.raises(OperationConflictError, match="immutable"):
        service.complete(
            operation.operation_id,
            result=completed.payload.result,
            next=completed.payload.next,
            completed_at=PUBLISHED,
        )


def test_late_outcome_survives_stale_checkpoint_and_requires_current_proposal(
    case, tmp_path, capsys
):
    db, _ = case
    first, later = seed_assessment(db), seed_assessment(db, "5678", number=2)
    service, operation = start(case, ("1234", "5678"))
    service.record_assessment(operation.operation_id, first, now=NOW)
    operation = service.record_unfinished(
        operation.operation_id,
        ticker="5678",
        reason="未確認資料",
        references=("synthetic",),
        now=NOW,
    )
    proposal = proposal_for(operation)
    seed_proposal(db, proposal)
    # 旧activeにある中間参照を再現する。新writerは完了前にこの参照を作らない。
    reference = ProposalRef(
        proposal_id=proposal.proposal_id, draft_sha256=proposal.review.draft_sha256
    )
    recorded = operation.model_copy(
        update={
            "payload": with_progress(
                operation.payload,
                progress_binding(operation.payload).model_copy(update={"proposal_ref": reference}),
            )
        }
    )
    with closing(connect_rw(db)) as connection, connection:
        connection.execute(
            "UPDATE operation_session SET payload=? WHERE operation_id=?",
            (recorded.payload.model_dump_json(), operation.operation_id),
        )
    notes = {"result": "最初の提案を保存した", "next": "人間の採否を待つ"}
    stale_payload = recorded.payload.model_copy(update=notes)
    operation = service.record_assessment(operation.operation_id, later, now=PUBLISHED)
    assert progress_binding(stale_payload).outcomes[1].status == "unfinished"
    assert progress_binding(operation.payload).outcomes[1].assessment_ref.assessment_id == later
    stale_file = tmp_path / "stale-checkpoint.json"
    stale_file.write_text(stale_payload.model_dump_json(), encoding="utf-8")
    with pytest.raises(SystemExit) as rejected:
        operation_main(
            [
                "--db",
                str(db),
                "checkpoint",
                operation.operation_id,
                "--note",
                "keep scoped",
                "--payload",
                str(stale_file),
            ],
            now=PUBLISHED,
        )
    assert rejected.value.code == 2
    assert "unrecognized arguments: --payload" in capsys.readouterr().err
    assert service.get(operation.operation_id) == operation
    note = "後着評価を保存し、提案を更新する"
    current_payload = operation.payload.model_copy(
        update={"checkpoint": note, "next": notes["next"]}
    )
    operation = service.checkpoint(
        operation.operation_id, note=note, next=notes["next"], now=PUBLISHED
    )
    assert operation.payload == current_payload
    with closing(connect_read_only(db)) as reader:
        assert load_investment_proposal(reader, proposal.proposal_id) == proposal
        with pytest.raises(ValueError, match="scope differs"):
            require_proposal_research_scope(
                reader,
                scope=proposal.research_scope,
                request_scope=proposal.request_scope,
                published_at=PUBLISHED,
            )
    with pytest.raises(OperationCompletionError, match="scope differs"):
        service.complete(
            operation.operation_id,
            proposal_id=proposal.proposal_id,
            **notes,
            completed_at=PUBLISHED,
        )
    assert service.get(operation.operation_id) == operation
    replacement = proposal_for(operation, number=2)
    seed_proposal(db, replacement)
    completed = service.complete(
        operation.operation_id, proposal_id=replacement.proposal_id, **notes, completed_at=PUBLISHED
    )
    assert completed.status == "completed"
    assert progress_binding(completed.payload).proposal_ref.proposal_id == replacement.proposal_id
    with closing(connect_read_only(db)) as reader:
        assert load_investment_proposal(reader, proposal.proposal_id) == proposal


@pytest.mark.parametrize(
    "mutation", ["selection_hash", "reason", "references", "request", "unknown"]
)
def test_publication_requires_exact_current_selection_and_outcomes(case, mutation):
    db, _ = case
    service, operation = start(case, ("1234",))
    operation = service.record_unfinished(
        operation.operation_id, ticker="1234", reason="未調査", references=("synthetic",), now=NOW
    )
    scope = proposal_scope(operation.operation_id, operation.payload)
    request_scope = "discover_new"
    with closing(connect_read_only(db)) as reader:
        assert require_proposal_research_scope(
            reader, scope=scope, request_scope=request_scope, published_at=PUBLISHED
        ) == selection_binding(operation.payload)
        if mutation == "selection_hash":
            scope = scope.model_copy(update={"selection_sha256": "0" * 64})
        elif mutation in {"reason", "references"}:
            field, value = (
                ("unfinished_reason", "別の理由")
                if mutation == "reason"
                else ("references", ("other-source",))
            )
            scope = scope.model_copy(
                update={"outcomes": (scope.outcomes[0].model_copy(update={field: value}),)}
            )
        elif mutation == "request":
            request_scope = "specified_stocks"
        else:
            scope = scope.model_copy(update={"operation_id": "research-op-" + "f" * 32})
        with pytest.raises(ValueError, match=r"scope differs|requires its current"):
            require_proposal_research_scope(
                reader, scope=scope, request_scope=request_scope, published_at=PUBLISHED
            )


@pytest.mark.parametrize("action", ["buy", "buy_needs_terms"])
def test_only_concrete_buy_terms_complete_purchase_proposal(case, action):
    db, _ = case
    reference = seed_assessment(db)
    service, operation = start(case, ("1234",))
    operation = service.record_assessment(operation.operation_id, reference, now=NOW)
    proposal = proposal_for(operation, actions={"1234": action})
    seed_proposal(db, proposal)
    if action == "buy_needs_terms":
        with pytest.raises(OperationCompletionError, match="concrete order terms"):
            service.complete(
                operation.operation_id,
                proposal_id=proposal.proposal_id,
                result="調査結果を保存した",
                next="次の明示依頼",
                completed_at=PUBLISHED,
            )
        assert service.get(operation.operation_id) == operation
    else:
        # Completion a day later only verifies the stored publication/terms.
        # Current price/cash/target session belong to preview and do not rewrite terms.
        completed = service.complete(
            operation.operation_id,
            proposal_id=proposal.proposal_id,
            result="調査結果を保存した",
            next="次の明示依頼",
            completed_at=PUBLISHED + timedelta(days=1),
        )
        assert completed.status == "completed"
        with closing(connect_read_only(db)) as reader:
            assert load_investment_proposal(reader, proposal.proposal_id) == proposal


def test_proposal_reference_changes_and_publication_times_are_checked(case):
    db, _ = case
    reference = seed_assessment(db)
    service, operation = start(case, ("1234",))
    operation = service.record_assessment(operation.operation_id, reference, now=NOW)
    proposal = proposal_for(operation)
    seed_proposal(db, proposal)
    with pytest.raises(OperationCompletionError, match="precedes Proposal publication"):
        service.complete(
            operation.operation_id,
            proposal_id=proposal.proposal_id,
            result="結果",
            next="次",
            completed_at=NOW,
        )
    assert service.get(operation.operation_id) == operation
    # Existing old active reference for this exact ID must still match its reviewed draft.
    corrupt = with_progress(
        operation.payload,
        progress_binding(operation.payload).model_copy(
            update={
                "proposal_ref": ProposalRef(proposal_id=proposal.proposal_id, draft_sha256="0" * 64)
            }
        ),
    )
    with closing(connect_rw(db)) as connection, connection:
        connection.execute(
            "UPDATE operation_session SET payload=? WHERE operation_id=?",
            (corrupt.model_dump_json(), operation.operation_id),
        )
    with pytest.raises(OperationCompletionError, match="draft hash"):
        finish(service, operation, proposal)
    assert service.get(operation.operation_id).payload == corrupt
    with closing(connect_rw(db)) as connection, connection:
        connection.execute(
            "UPDATE operation_session SET payload=? WHERE operation_id=?",
            (operation.payload.model_dump_json(), operation.operation_id),
        )
    finish(service, operation, proposal)
    with (
        closing(connect_read_only(db)) as reader,
        pytest.raises(ValueError, match="active Research Operation"),
    ):
        require_proposal_research_scope(
            reader,
            scope=proposal.research_scope,
            request_scope=proposal.request_scope,
            published_at=PUBLISHED,
        )


def test_new_research_progress_rejects_inline_old_holding_proposal_and_blank_reason():
    with pytest.raises(ValidationError):
        ResearchProgress.model_validate(
            {
                "outcomes": [
                    {"status": "proposal", "ticker": "1234", "purpose": "holding", "draft": {}}
                ]
            }
        )
    with pytest.raises(ValidationError):
        ResearchProgress.model_validate(
            {
                "outcomes": [
                    {
                        "status": "unfinished",
                        "ticker": "1234",
                        "purpose": "new",
                        "unfinished_reason": " ",
                        "references": ["synthetic"],
                    }
                ]
            }
        )


def test_domain_inputs_preserve_gaps_and_null_and_do_not_write_or_use_network(
    case, tmp_path, monkeypatch
):
    db, market = case
    before = db.read_bytes()

    def no_network(*args, **kwargs):
        pytest.fail("research inputs attempted network I/O")

    monkeypatch.setattr(socket, "socket", no_network)
    selected = make_selection(now=NOW, tickers=("1234",))
    inputs = selected.inputs
    projected = project_research_inputs(selected.model_copy(update={"inputs": inputs}))
    assert set(projected["securities"]) == {"1234"}
    assert projected["known_at"] == selected.input_known_at.isoformat()
    assert "received_cutoff" not in projected
    assert projected["market_context"]["saved_market_context_assessment"] is None
    assert projected["market_context"]["reading"] is None
    assert (
        projected["securities"]["1234"]["machine_analysis_unavailable_reason"]
        == selected.inputs.input_gaps[0].reason
    )
    assert projected["securities"]["1234"]["machine_valuation"] is None
    assert db.read_bytes() == before
    assert not market.exists()
    assert not (tmp_path / "absent-indicators.sqlite").exists()


def test_bollinger_context_is_frozen_in_research_inputs(case, tmp_path, monkeypatch):
    _db, market = case
    insert_daily_bars_from_closes(market, "1234", [100] * 19 + [120], end_date=NOW.date())
    selected = make_selection(now=NOW, tickers=("1234",))
    from baibai_engine.machine_analysis.generation.runners.technical_analysis import (
        technical_analysis,
    )

    context = dict(selected.inputs.securities_context["1234"])
    context["technical_analysis"] = technical_analysis(market, ticker="1234", as_of=NOW.date())
    inputs = selected.inputs.model_copy(update={"securities_context": {"1234": context}})
    saved = type(selected).model_validate_json(
        selected.model_copy(update={"inputs": inputs}).model_dump_json()
    )
    expected = deepcopy(inputs.securities_context["1234"]["technical_analysis"])
    assert expected["bollinger_20bar"]["position"] == "above_upper"
    assert expected["bollinger_20bar"]["z_score"] == pytest.approx(19**0.5)
    assert expected["rsi_14bar"]["value"] == 100
    assert expected["moving_averages"]["sma_200bar"]["status"] == "insufficient_history"
    with closing(sqlite3.connect(market)) as connection, connection:
        connection.execute("UPDATE jquants_daily_bars SET close=90")

    def no_recompute(*args, **kwargs):
        pytest.fail("projecting saved research inputs must not recalculate prices")

    monkeypatch.setattr(
        "baibai_engine.machine_analysis.generation.runners.technical_analysis.technical_analysis",
        no_recompute,
    )
    projected = project_research_inputs(saved)
    assert projected["securities"]["1234"]["technical_analysis"] == expected
    historical = saved.model_dump(mode="json")
    del historical["inputs"]["securities_context"]["1234"]["technical_analysis"]
    legacy_bb = {
        key: expected["bollinger_20bar"][key]
        for key in (
            "status",
            "window_bars",
            "window_start_date",
            "window_end_date",
            "z_score",
            "position",
        )
    }
    historical["inputs"]["securities_context"]["1234"]["market_context"] = {
        "price": {"bollinger_20bar": legacy_bb}
    }
    old_projection = project_research_inputs(type(selected).model_validate(historical))
    assert "technical_analysis" not in old_projection["securities"]["1234"]
    assert (
        old_projection["securities"]["1234"]["market_context"]["price"]["bollinger_20bar"]
        == legacy_bb
    )


def test_equivalent_publication_instants_use_aware_time_comparison(case):
    db, _ = case
    reference = seed_assessment(db)
    service, operation = start(case, ("1234",))
    operation = service.record_assessment(
        operation.operation_id, reference, now=NOW.astimezone(UTC)
    )
    proposal = proposal_for(operation)
    seed_proposal(db, proposal)
    assert (
        service.complete(
            operation.operation_id,
            result="調査結果を保存した",
            next="次の明示依頼",
            proposal_id=proposal.proposal_id,
            completed_at=PUBLISHED.astimezone(UTC),
        ).status
        == "completed"
    )


@pytest.mark.parametrize("field", ["result", "next"])
@pytest.mark.parametrize("blank", ["", " "])
def test_zero_targets_still_need_a_nonblank_reason_and_next_step(case, field, blank):
    service, operation = start(case)
    notes = {"result": "対象なしの理由", "next": "次の明示依頼", field: blank}
    with pytest.raises(OperationCompletionError, match=field):
        service.complete(operation.operation_id, **notes, completed_at=NOW)
    assert service.get(operation.operation_id) == operation


def test_a_new_operation_cannot_bind_the_previous_operations_proposal(case):
    db, _ = case
    reference = seed_assessment(db)
    service, operation = start(case, ("1234",))
    operation = service.record_assessment(operation.operation_id, reference, now=NOW)
    proposal = proposal_for(operation)
    seed_proposal(db, proposal)
    completed = finish(service, operation, proposal)
    service, other = start(case, ("1234",))
    other = service.record_unfinished(
        other.operation_id,
        ticker="1234",
        reason="今回の問いは未確認",
        references=("synthetic-new-question",),
        now=PUBLISHED,
    )
    with pytest.raises(OperationCompletionError, match="another Research Operation"):
        service.complete(
            other.operation_id,
            proposal_id=proposal.proposal_id,
            result="結果",
            next="次",
            completed_at=PUBLISHED,
        )
    assert service.get(other.operation_id) == other
    other_completed = service.complete(
        other.operation_id,
        result="評価未完了のまま今回の作業を終了",
        next="新しい問いを確認する",
        completed_at=PUBLISHED,
    )
    assert other_completed.status == "completed"
    assert progress_binding(other_completed.payload).proposal_ref is None
    assert service.get(operation.operation_id) == completed


@pytest.mark.parametrize("command", ["checkpoint", "complete", "record-unfinished"])
def test_concurrent_writes_cannot_overwrite_an_outcome_recorded_after_their_read(
    case, monkeypatch, command
):
    db, _ = case
    reference = seed_assessment(db)
    service, operation = start(case, ("1234",))
    concurrent = OperationService(db)
    open_writer = operation_owner.connect_existing
    updated = []

    def write_between_read_and_update(path):
        monkeypatch.setattr(operation_owner, "connect_existing", open_writer)
        updated.append(concurrent.record_assessment(operation.operation_id, reference, now=NOW))
        return open_writer(path)

    monkeypatch.setattr(operation_owner, "connect_existing", write_between_read_and_update)
    if command == "checkpoint":
        with pytest.raises(OperationConflictError, match="progress changed"):
            service.checkpoint(
                operation.operation_id,
                note="調査メモを保存する",
                now=PUBLISHED,
            )
    elif command == "record-unfinished":
        with pytest.raises(OperationConflictError, match="progress changed"):
            service.record_unfinished(
                operation.operation_id,
                ticker="1234",
                reason="test",
                references=("local",),
                now=PUBLISHED,
            )
    else:
        # 完了はwriter内で先着のreviewed outcomeを読む。未発行のまま閉じない。
        with pytest.raises(OperationCompletionError, match="published Trade Proposal"):
            service.complete(
                operation.operation_id,
                result="調査結果を保存した",
                next="次の明示依頼",
                completed_at=PUBLISHED,
            )
    assert concurrent.get(operation.operation_id) == updated[0]
    assert updated[0].status == "active"
    assert (
        progress_binding(updated[0].payload).outcomes[0].assessment_ref.assessment_id == reference
    )


def test_naive_progress_instant_is_rejected_without_recording_an_assessment(case):
    db, _ = case
    reference = seed_assessment(db)
    service, operation = start(case, ("1234",))
    with pytest.raises(ValueError, match="UTC offset"):
        service.record_assessment(operation.operation_id, reference, now=NOW.replace(tzinfo=None))
    assert service.get(operation.operation_id) == operation


@pytest.mark.parametrize("version", ["legacy", "3", "4", "5"])
@pytest.mark.parametrize("scope", ["specified_stocks", "review_positions"])
def test_research_projection_keeps_common_request_and_target_roles(tmp_path, version, scope):
    from baibai_engine.investment_judgment.workflow.selection import parse_selection

    tickers = ("5678", "1234")
    if version == "legacy":
        selected = make_selection(now=NOW, tickers=tickers, scope=scope)
    else:
        selected = seed_generated_selection(
            runs=tmp_path / "runs.sqlite", now=NOW, tickers=tickers, scope=scope
        )
        if version in {"3", "4"}:
            from tests.helpers.generated_selection import legacy_selection_payload

            selected = parse_selection(
                legacy_selection_payload(selected, tmp_path / "runs.sqlite", version=int(version))
            )
    before = selected.model_dump_json()
    projected = project_research_inputs(selected)
    purpose = "holding" if scope == "review_positions" else "new"
    assert projected["research_targets"] == [
        {"ticker": ticker, "purpose": purpose} for ticker in tickers
    ]
    detail = projected["research_selection"]
    assert detail == {
        "request": selected.request.model_dump(mode="json"),
        "scope": scope,
        "selection_summary": selected.selection_summary,
        "targets": [target.model_dump(mode="json") for target in selected.targets],
    }
    detail["targets"][0]["rationale"] = "display-only edit"
    detail["request"]["text"] = "display-only edit"
    assert selected.model_dump_json() == before


@pytest.mark.parametrize("version", ["3", "4"])
def test_screening_result_projection_serializes_only_the_result(tmp_path, monkeypatch, version):
    from baibai_engine.investment_judgment.workflow.selection import parse_selection

    selected = seed_generated_selection(runs=tmp_path / "runs.sqlite", now=NOW, tickers=("1234",))
    if version in {"3", "4"}:
        from tests.helpers.generated_selection import legacy_selection_payload

        selected = parse_selection(
            legacy_selection_payload(selected, tmp_path / "runs.sqlite", version=int(version))
        )
    before = selected.model_dump_json()
    inputs_type = type(selected.inputs)
    dump = inputs_type.model_dump
    expected = dump(selected.inputs, mode="json", include={"screening_selection"})[
        "screening_selection"
    ]["result"]
    observed = []

    def record_dump(self, **kwargs):
        value = dump(self, **kwargs)
        if "screening_selection" in value:
            observed.append(value["screening_selection"])
        return value

    monkeypatch.setattr(inputs_type, "model_dump", record_dump)
    projected = project_research_inputs(selected)["screening_selection"]
    assert projected["result"] == expected
    assert observed == [{"result": expected}]
    assert projected["universe_count"] == 1
    projected["result"]["candidate_count"] = 999
    assert selected.model_dump_json() == before
