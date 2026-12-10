"""一度の保存、同じ入力からの復旧、三入口から既存成果までのE2E。"""

import json
import socket
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path

import pytest
import yaml
from tests.helpers.assessment_v1 import assessment_id, pair_payload
from tests.helpers.generated_selection import generated_draft_for, seed_generated_selection
from tests.helpers.proposal import fixture_review
from tests.helpers.research_selection import selected_target

from baibai_engine.cli.investment_judgment import main
from baibai_engine.investment_judgment.company_research.document import ResearchDraft
from baibai_engine.investment_judgment.company_research.store import (
    ResearchStoreService,
    require_research_ref,
)
from baibai_engine.investment_judgment.trade_proposal.contracts import (
    TradeProposal,
)
from baibai_engine.investment_judgment.workflow import selection as selection_contract
from baibai_engine.investment_judgment.workflow.operation.progress import selection_binding
from baibai_engine.investment_judgment.workflow.operation.service import OperationService
from baibai_engine.investment_judgment.workflow.selection import selection_sha256
from baibai_engine.investment_judgment.workflow.workspace import (
    ResearchWorkspaceConflictError,
    compute_status,
    prepare_selected_workspace,
    promote,
    resume_selected_workspace,
    scaffold_assessment,
    scaffold_review,
    selected_prepare,
)
from baibai_engine.machine_analysis.generation.contracts import GeneratedModel
from baibai_engine.storage.sqlite.application.read import connect_read_only

NOW = datetime.fromisoformat("2026-09-07T18:00:00+09:00")


def prepare(tmp_path, *, value=None, workspace=None, db=None, market=None, now=NOW):
    value = value or seed_generated_selection(runs=tmp_path / "runs", now=now, tickers=("1234",))
    return prepare_selected_workspace(
        draft=generated_draft_for(value),
        db_path=db or tmp_path / "app",
        workspace=workspace or tmp_path / "workspace",
        runs_path=tmp_path / "runs",
        now=now,
    )


def test_discover_new_preserves_selected_noncandidate_from_fixed_generation(tmp_path):
    from baibai_engine.investment_judgment.workflow.selection_query import (
        load_generated_selection_context,
    )

    runs = tmp_path / "runs"
    value = seed_generated_selection(indexed=True, runs=runs, now=NOW, tickers=("1234",))
    context = load_generated_selection_context(
        comparison_tickers=("1234",),
        request=value.request,
        research_as_of=NOW.date(),
        generation_id=value.inputs.generation.generation_id,
        screening_selection_id=value.inputs.screening_selection_id,
        known_at=NOW,
        runs_path=runs,
        db_path=tmp_path / "app",
    )
    assert context["status"] == "ready"
    assert "candidate_tickers" not in context
    original = runs.read_bytes()
    prepared = prepare(tmp_path, value=value)
    saved = selection_binding(OperationService(tmp_path / "app").get(prepared.operation_id).payload)
    assert prepared.status == "prepared"
    assert prepared.next_step == "investment-judgment status"
    assert saved.targets == value.targets
    assert saved.inputs.generation == value.inputs.generation
    assert saved.inputs.screening_selection == value.inputs.screening_selection
    assert runs.read_bytes() == original


def test_commit_file_failure_recovers_same_operation_without_reading_source(tmp_path, monkeypatch):
    value = seed_generated_selection(runs=tmp_path / "runs", now=NOW, tickers=("1234",))
    writer = selected_prepare._write_workspace_file
    monkeypatch.setattr(
        selected_prepare,
        "_write_workspace_file",
        lambda *_a, **_kw: (_ for _ in ()).throw(OSError("synthetic file failure")),
    )
    with pytest.raises(ResearchWorkspaceConflictError, match=r"research-op-.*is saved"):
        prepare(tmp_path, value=value)
    saved = OperationService(tmp_path / "app").active()
    assert saved is not None
    snapshot = selection_binding(saved.payload)
    (tmp_path / "runs").unlink()
    monkeypatch.setattr(selected_prepare, "_write_workspace_file", writer)
    monkeypatch.setattr(
        selected_prepare,
        "read_research_model_inputs_from_connection",
        lambda *_a, **_kw: pytest.fail("resume reread source"),
    )
    repaired = prepare(tmp_path, value=value)
    assert repaired.status == "resumed"
    assert repaired.operation_id == saved.operation_id
    first = (tmp_path / "workspace/domain-inputs.yaml").read_bytes()
    authored = tmp_path / "workspace/1234/assessment-draft.yaml"
    authored.parent.mkdir()
    authored.write_text("authored draft remains")
    (tmp_path / "workspace/domain-inputs.yaml").unlink()
    resumed = resume_selected_workspace(
        operation_id=saved.operation_id,
        db_path=tmp_path / "app",
        workspace=tmp_path / "workspace",
        now=NOW + timedelta(days=1),
        force=True,
    )
    assert resumed.operation_id == saved.operation_id
    assert (tmp_path / "workspace/domain-inputs.yaml").read_bytes() == first
    assert authored.read_text() == "authored draft remains"
    assert (
        selection_binding(OperationService(tmp_path / "app").get(saved.operation_id).payload)
        == snapshot
    )


@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize("entry", ["prepare", "resume"])
def test_retry_projects_one_saved_operation_without_rewriting_unchanged_inputs(
    tmp_path, monkeypatch, force, entry
):
    value = seed_generated_selection(runs=tmp_path / "runs", now=NOW, tickers=("1234",))
    prepared = prepare(tmp_path, value=value)
    (tmp_path / "runs").unlink()
    app = tmp_path / "app"
    original_app = app.read_bytes()
    inputs = prepared.workspace / "domain-inputs.yaml"
    original_inputs = inputs.read_bytes()
    original_get = OperationService.get
    original_write = selected_prepare._write_workspace_file
    reads, writes, hashes = [], [], []
    original_hash = selection_contract.selection_payload_and_sha256

    def track_hash(selection):
        payload, digest = original_hash(selection)
        hashes.append(digest)
        return payload, digest

    def read_once(service, operation_id, **kwargs):
        reads.append(operation_id)
        return original_get(service, operation_id, **kwargs)

    def track_write(path, payload, **kwargs):
        writes.append(path)
        return original_write(path, payload, **kwargs)

    monkeypatch.setattr(selection_contract, "selection_payload_and_sha256", track_hash)
    monkeypatch.setattr(OperationService, "get", read_once)
    monkeypatch.setattr(selected_prepare, "_write_workspace_file", track_write)
    common = dict(
        db_path=app, workspace=prepared.workspace, now=NOW + timedelta(days=1), force=force
    )
    if entry == "prepare":
        resumed = prepare_selected_workspace(
            draft=generated_draft_for(value), runs_path=tmp_path / "absent", **common
        )
    else:
        resumed = resume_selected_workspace(operation_id=prepared.operation_id, **common)
    assert hashes == [prepared.selection_sha256]
    assert reads == [prepared.operation_id]
    assert writes.count(inputs) == int(force)
    assert resumed.operation_id == prepared.operation_id
    assert resumed.selection_sha256 == prepared.selection_sha256
    assert resumed.status == "resumed"
    assert app.read_bytes() == original_app
    assert inputs.read_bytes() == original_inputs
    manifest_path = prepared.workspace / "manifest.yaml"
    manifest = yaml.safe_load(manifest_path.read_bytes())
    manifest["selection_sha256"] = "0" * 64
    manifest_path.write_text(yaml.safe_dump(manifest))
    with pytest.raises(ResearchWorkspaceConflictError, match="fixed selection"):
        resume_selected_workspace(operation_id=prepared.operation_id, **common)


def test_workspace_binding_rejects_a_different_preloaded_operation(tmp_path):
    from baibai_engine.investment_judgment.workflow.workspace.admission import (
        validate_workspace_selection,
    )

    prepared = prepare(tmp_path)
    operation = OperationService(tmp_path / "app").get(prepared.operation_id)
    manifest = yaml.safe_load((prepared.workspace / "manifest.yaml").read_text())
    other = operation.model_copy(update={"operation_id": "research-op-" + "0" * 32})
    with pytest.raises(ResearchWorkspaceConflictError, match="another Operation"):
        validate_workspace_selection(manifest, operation=other)


def test_required_read_failure_and_over_capacity_do_not_write(tmp_path, monkeypatch):
    monkeypatch.setattr(
        selected_prepare,
        "read_research_model_inputs_from_connection",
        lambda *_a, **_kw: (_ for _ in ()).throw(OSError("required read failed")),
    )
    with pytest.raises(OSError, match="required read"):
        prepare(tmp_path)
    assert not (tmp_path / "app").exists()
    assert not (tmp_path / "workspace").exists()
    raw = generated_draft_for(
        seed_generated_selection(runs=tmp_path / "runs", now=NOW, tickers=("1000", "1001", "1002"))
    ).model_dump(mode="json")
    raw["targets"].append(selected_target("1003").model_dump(mode="json"))
    from baibai_engine.investment_judgment.workflow.selection import GeneratedResearchSelectionDraft

    with pytest.raises(ResearchWorkspaceConflictError, match="capacity"):
        prepare_selected_workspace(
            draft=GeneratedResearchSelectionDraft.model_validate(raw),
            db_path=tmp_path / "app",
            workspace=tmp_path / "workspace",
            runs_path=tmp_path / "absent",
            now=NOW,
        )
    assert not (tmp_path / "app").exists()


@pytest.mark.parametrize(
    "change", ["scope", "target", "generation", "policy", "cutoff", "summary", "reason"]
)
def test_active_binding_cannot_be_changed_with_force(tmp_path, change):
    value = seed_generated_selection(runs=tmp_path / "runs", now=NOW, tickers=("1234",))
    prepared = prepare(tmp_path, value=value)
    raw = generated_draft_for(value).model_dump(mode="json")
    if change == "scope":
        raw["request"].update(scope="specified_stocks", requested_tickers=["1234"])
    if change == "target":
        raw["targets"][0]["ticker"] = "5678"
    if change == "generation":
        raw["generation_id"] = "other"
    if change == "policy":
        raw["screening_selection_id"] = "other"
    if change == "cutoff":
        raw["input_known_at"] = (NOW - timedelta(seconds=1)).isoformat()
    if change == "summary":
        raw["selection_summary"] = "new summary"
    if change == "reason":
        raw["targets"][0]["rationale"] = "new rationale"
    from baibai_engine.investment_judgment.workflow.selection import GeneratedResearchSelectionDraft

    with pytest.raises(ResearchWorkspaceConflictError, match="fixed selection"):
        prepare_selected_workspace(
            draft=GeneratedResearchSelectionDraft.model_validate(raw),
            db_path=tmp_path / "app",
            workspace=prepared.workspace,
            runs_path=tmp_path / "absent",
            now=NOW,
            force=True,
        )


def test_unfinished_completion_retains_partial_research_and_allows_a_new_prepared_request(tmp_path):
    value = seed_generated_selection(runs=tmp_path / "runs", now=NOW, tickers=("1234", "5678"))
    first = prepare(tmp_path, value=value)
    db = tmp_path / "app"
    service = OperationService(db)
    saved_at = NOW + timedelta(seconds=1)
    research = ResearchStoreService(db, clock=lambda: saved_at).save(
        ResearchDraft.model_validate(
            {
                "research_id": "partial-1234",
                "document": {
                    "ticker": "1234",
                    "as_of": NOW.date(),
                    "investigated_scope": "借換条件の一次資料を検索したが確定できない",
                    "unresolved_questions": ["次回開示で借換条件を確認する"],
                },
            }
        )
    )
    for ticker in ("1234", "5678"):
        operation = service.record_unfinished(
            first.operation_id,
            ticker=ticker,
            reason="一次資料が不足し評価未完了",
            references=(research.reference.research_id, research.reference.payload_sha256)
            if ticker == "1234"
            else ("synthetic-unavailable-source",),
            now=saved_at,
        )
    fixed_hash = selection_sha256(selection_binding(operation.payload))
    completed = service.complete(
        first.operation_id,
        result="部分Researchを保存し今回の作業を終了、評価は未完了",
        next="次回開示で借換条件を確認する",
        completed_at=saved_at,
    )
    assert service.active() is None
    assert completed.payload.artifacts == operation.payload.artifacts
    assert completed.payload.canonical_refs == operation.payload.canonical_refs
    assert selection_sha256(selection_binding(completed.payload)) == fixed_hash
    assert (
        compute_status(first.workspace, db_path=db, now=saved_at)["workspace_status"]
        == "incomplete"
    )
    resumed = prepare(tmp_path, value=value, now=saved_at)
    assert resumed.status == "already_completed"
    assert resumed.next_step is None
    assert (
        resume_selected_workspace(
            operation_id=first.operation_id,
            db_path=db,
            workspace=first.workspace,
            now=saved_at,
            force=True,
        ).next_step
        is None
    )
    next_now = saved_at + timedelta(seconds=1)
    next_selection = seed_generated_selection(
        runs=tmp_path / "runs", now=next_now, tickers=("1234", "5678"), db=db
    )
    second = prepare(
        tmp_path, value=next_selection, workspace=tmp_path / "new-workspace", now=next_now
    )
    assert second.operation_id != first.operation_id
    assert second.status == "prepared"
    assert service.active().operation_id == second.operation_id
    second_selection = selection_binding(service.get(second.operation_id).payload)
    assert second_selection.request.text == value.request.text
    reused_research = second_selection.inputs.saved_company_context["1234"].research
    assert reused_research.role == "unreviewed_research"
    assert reused_research.record == research
    assert service.get(first.operation_id) == completed
    with closing(connect_read_only(db)) as connection:
        assert require_research_ref(connection, research.reference) == research
        for table in (
            "investment_proposal",
            "investment_proposal_item",
            "stock_assessment",
            "stock_assessment_review",
            "position_decision_reference",
            "ledger_event",
        ):
            assert connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
    with pytest.raises(ResearchWorkspaceConflictError, match="another Operation"):
        resume_selected_workspace(
            operation_id=second.operation_id,
            db_path=tmp_path / "app",
            workspace=first.workspace,
            now=next_now,
            force=True,
        )


@pytest.mark.parametrize("scope", ["discover_new", "specified_stocks"])
def test_selected_promote_proposal_and_completion_use_current_scope(
    tmp_path, scope, monkeypatch, capsys
):
    from tests.helpers.db_seed import seed_ledger

    from baibai_engine.cli.operation import main as operation_main
    from baibai_engine.portfolio.ledger.events import PortfolioLedgerDocument

    monkeypatch.setattr(socket, "socket", lambda *_a, **_kw: pytest.fail("Research called network"))
    seed_ledger(
        tmp_path / "app",
        PortfolioLedgerDocument.model_validate(
            {
                "schema_version": 3,
                "portfolio_scope": "repository_only",
                "as_of": NOW.isoformat(),
                "events": [
                    {
                        "type": "opening_balance",
                        "event_id": "synthetic-opening",
                        "occurred_at": (NOW - timedelta(hours=1)).isoformat(),
                        "amount_yen": 300000,
                    }
                ],
            }
        ),
    )
    runs = tmp_path / "runs"
    selected = seed_generated_selection(
        runs=runs,
        now=NOW,
        tickers=("1234",),
        scope=scope,
        models=(
            GeneratedModel(
                model_id="market_context",
                subject="1234",
                calculation_revision="synthetic-v1",
                payload={"price": {"avg_turnover_20d_oku": 1.25}},
            ),
        ),
    )
    prepared = prepare(tmp_path, value=selected)
    # The entire judgment path must work after the rebuildable cache disappears.
    runs.unlink()
    saved_selection = selection_binding(
        OperationService(tmp_path / "app").get(prepared.operation_id).payload
    )
    assert saved_selection.schema_version == 5
    fixed_hash = selection_sha256(saved_selection)
    workspace = prepared.workspace
    assert not (workspace / "research-workspace.yaml").exists()
    scaffold_assessment(
        workspace=workspace,
        ticker="1234",
        sqlite_path=tmp_path / "absent-market",
        as_of=NOW.date(),
        retrieved_at=NOW,
        db_path=tmp_path / "app",
    )
    directory = workspace / "1234"
    assessment, review = pair_payload(ticker="1234", as_of="2026-09-07")
    (directory / "assessment-draft.yaml").write_text(yaml.safe_dump(assessment))
    scaffold_review(workspace=workspace, ticker="1234", db_path=tmp_path / "app")
    (directory / "assessment-review.yaml").write_text(yaml.safe_dump(review))
    (directory / "assessment-publication.yaml").write_text(
        yaml.safe_dump(
            {
                "assessment_id": assessment_id(),
                "supersedes_id": None,
            }
        )
    )
    before = (workspace / "domain-inputs.yaml").read_bytes()
    published = promote(
        workspace=workspace,
        ticker="1234",
        db_path=tmp_path / "app",
        now=NOW,
    )
    assert published.assessment_id == assessment_id()
    assert compute_status(workspace, db_path=tmp_path / "app", now=NOW)["request_scope"] == scope
    proposal_id = "investment-proposal-00000000-0000-4000-8000-000000000003"
    common_args = [
        "--db",
        str(tmp_path / "app"),
        "--sqlite-path",
        str(tmp_path / "absent-market"),
    ]
    draft_path = tmp_path / "proposal-draft.yaml"
    assert (
        main(
            [
                "trade-proposal-context",
                "--operation-id",
                prepared.operation_id,
                "--proposal-id",
                proposal_id,
                "--out",
                str(draft_path),
                *common_args,
            ],
            now=NOW,
        )
        == 0
    )
    context = json.loads(capsys.readouterr().out)
    assert context["research_scope"]["operation_id"] == prepared.operation_id
    assert context["proposal_id"] == proposal_id
    raw = yaml.safe_load(draft_path.read_text())
    raw.update(headline="合成見送り", comparison="合成比較", forgone="cash")
    raw["items"][0]["action"] = "no_action"
    raw["items"][0]["review_conditions"] = ["次回決算の採算を確認する。"]
    raw["items"][0]["rationale"] = "合成比較の経済的見送り"
    draft_path.write_text(yaml.safe_dump(raw))
    unchanged = draft_path.read_bytes(), (workspace / "domain-inputs.yaml").read_bytes()
    assert main(["trade-proposal-check", str(draft_path), *common_args], now=NOW) == 0
    checked = yaml.safe_load(capsys.readouterr().out)
    assert checked["valid"] is True
    assert checked["review_binding"] == "unreviewed"
    assert unchanged == (draft_path.read_bytes(), (workspace / "domain-inputs.yaml").read_bytes())
    raw["review"] = fixture_review(checked["draft_sha256"], reviewed_at=NOW.isoformat())
    draft_path.write_text(yaml.safe_dump(raw))
    assert main(["trade-proposal-publish", str(draft_path), *common_args], now=NOW) == 0
    proposal = TradeProposal.model_validate(yaml.safe_load(capsys.readouterr().out))
    assert proposal.request_scope == scope
    service = OperationService(tmp_path / "app")
    assert (
        operation_main(
            [
                "--db",
                str(tmp_path / "app"),
                "--format",
                "json",
                "complete",
                prepared.operation_id,
                "--result",
                "proposal complete",
                "--next",
                "human decision",
                "--proposal-id",
                proposal.proposal_id,
            ],
            now=NOW,
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["operation_id"] == prepared.operation_id
    operation = service.get(prepared.operation_id)
    complete = service.complete(
        prepared.operation_id,
        proposal_id=proposal.proposal_id,
        result="proposal complete",
        next="human decision",
        completed_at=NOW,
    )
    assert complete.status == "completed"
    assert service.get(prepared.operation_id) == complete
    assert complete.payload.artifacts == operation.payload.artifacts
    assert complete.payload.canonical_refs == operation.payload.canonical_refs
    assert "human_confirmation" not in complete.payload.model_dump()
    assert (
        main(["trade-proposal-preview", "--proposal-id", proposal_id, *common_args], now=NOW) == 0
    )
    preview = json.loads(capsys.readouterr().out)
    assert preview["saved_proposal_id"] == proposal_id
    assert preview["status"] == "unchanged"
    assert preview["items"][0]["saved_terms"] is None
    assert before == (workspace / "domain-inputs.yaml").read_bytes()
    assert selection_sha256(selection_binding(complete.payload)) == fixed_hash
    assert proposal.liquidity_context[0].generation_id == selected.inputs.generation.generation_id
    assert proposal.liquidity_context[0].adv_yen == 125000000


def test_cli_requires_saved_inputs_for_selection_and_prepare(tmp_path, capsys):
    result = main(
        [
            "selection-context",
            "--request",
            "投資提案して",
            "--scope",
            "discover_new",
            "--runs-path",
            str(tmp_path / "absent"),
            "--db",
            str(tmp_path / "absent-app"),
        ],
        now=NOW,
    )
    assert result == 3
    assert json.loads(capsys.readouterr().out)["status"] == "inputs_required"
    with pytest.raises(SystemExit) as exc:
        main(["prepare", "--workspace", str(tmp_path / "workspace")], now=NOW)
    assert exc.value.code == 2
    assert not (tmp_path / "workspace").exists()


@pytest.mark.parametrize("command", ["status", "trade-proposal-check", "trade-proposal-publish"])
def test_malformed_yaml_is_a_cli_data_error_without_writes(tmp_path, capsys, command):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    malformed = workspace / "manifest.yaml"
    malformed.write_text("field: [\n")
    db = tmp_path / "absent-app"
    source = malformed.read_bytes()
    arguments = (
        ["status", "--workspace", str(workspace)]
        if command == "status"
        else [command, str(malformed)]
    )
    assert main([*arguments, "--db", str(db)], now=NOW) == 3
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "invalid_source"
    assert result["reason"]
    assert malformed.read_bytes() == source
    assert not db.exists()


def test_latest_retained_generation_and_current_assessment_use_separate_dates(tmp_path):
    from baibai_engine.investment_judgment.workflow.inputs import project_research_inputs

    previous = NOW - timedelta(days=1)
    selected = seed_generated_selection(runs=tmp_path / "runs", now=previous, tickers=("1234",))
    # Use the latest available generation without re-dating its source for today's research.
    value = selected.model_copy(update={"research_as_of": NOW.date(), "input_known_at": NOW})
    prepared = prepare(tmp_path, value=value)
    saved = selection_binding(OperationService(tmp_path / "app").get(prepared.operation_id).payload)
    assert saved.research_as_of == NOW.date()
    projected = project_research_inputs(saved)
    assert projected["research_as_of"] == NOW.date().isoformat()
    assert projected["analysis_source"]["as_of"] == previous.date().isoformat()
    assert saved.inputs.generation == selected.inputs.generation
    directory = prepared.workspace / "1234"
    directory.mkdir()
    assessment, review = pair_payload(ticker="1234", as_of="2026-09-07")
    (directory / "assessment-draft.yaml").write_text(yaml.safe_dump(assessment))
    (directory / "assessment-review.yaml").write_text(yaml.safe_dump(review))
    (directory / "assessment-publication.yaml").write_text(
        yaml.safe_dump(
            {
                "assessment_id": assessment_id(),
                "supersedes_id": None,
            }
        )
    )
    assert (
        promote(
            workspace=prepared.workspace,
            ticker="1234",
            db_path=tmp_path / "app",
            now=NOW,
        ).assessment_id
        == assessment_id()
    )
    assert OperationService(tmp_path / "app").get(prepared.operation_id).as_of == NOW.date()


def test_held_new_is_a_conflict_before_input_collection_and_cli_exit4(
    tmp_path, holding_case, monkeypatch, capsys
):
    db, _market, _ = holding_case
    value = seed_generated_selection(runs=tmp_path / "runs", now=NOW, tickers=("2331",))
    monkeypatch.setattr(
        selected_prepare,
        "read_research_model_inputs_from_connection",
        lambda *_a, **_kw: pytest.fail("purpose conflict read inputs"),
    )
    file = tmp_path / "selection.json"
    file.write_text(generated_draft_for(value).model_dump_json())
    assert (
        main(
            [
                "prepare",
                "--selection-file",
                str(file),
                "--workspace",
                str(tmp_path / "workspace"),
                "--db",
                str(db),
                "--runs-path",
                str(tmp_path / "runs"),
            ],
            now=NOW,
        )
        == 4
    )
    assert "purpose_conflict" in capsys.readouterr().err
    assert OperationService(db).active() is None
    assert not (tmp_path / "workspace").exists()


def test_saved_capacity_controls_resume_after_current_policy_changes(tmp_path, monkeypatch):
    from baibai_engine.investment_judgment.workflow import selection_policy
    from baibai_engine.investment_judgment.workflow.selection_policy import ResearchCapacity

    value = seed_generated_selection(
        runs=tmp_path / "runs", now=NOW, tickers=("1000", "1001", "1002")
    )
    prepared = prepare(tmp_path, value=value)
    monkeypatch.setattr(
        selection_policy, "CURRENT_RESEARCH_CAPACITY", ResearchCapacity(max_deep_research_targets=1)
    )
    resumed = prepare(tmp_path, value=value)
    assert resumed.operation_id == prepared.operation_id
    assert resumed.selected_count == 3
    assert resumed.selection_sha256 == prepared.selection_sha256


@pytest.mark.parametrize("different_version", [True, b"1"])
def test_tampered_projection_and_manifest_are_rejected_and_force_keeps_authored_files(
    tmp_path, different_version
):
    prepared = prepare(tmp_path)
    file = prepared.workspace / "domain-inputs.yaml"
    original = file.read_bytes()
    inputs = yaml.safe_load(original)
    assert inputs["analysis_source"]["schema_version"] == 1
    inputs["analysis_source"]["schema_version"] = different_version
    file.write_text(yaml.safe_dump(inputs))
    with pytest.raises(ResearchWorkspaceConflictError, match="fixed snapshot"):
        compute_status(prepared.workspace, db_path=tmp_path / "app", now=NOW)
    with pytest.raises(ResearchWorkspaceConflictError, match="generated input drift"):
        resume_selected_workspace(
            operation_id=prepared.operation_id,
            db_path=tmp_path / "app",
            workspace=prepared.workspace,
            now=NOW,
        )
    repaired = resume_selected_workspace(
        operation_id=prepared.operation_id,
        db_path=tmp_path / "app",
        workspace=prepared.workspace,
        now=NOW,
        force=True,
    )
    assert repaired.selection_sha256 == prepared.selection_sha256
    assert file.read_bytes() == original
    assert compute_status(prepared.workspace, db_path=tmp_path / "app", now=NOW)["cases"]
    manifest = prepared.workspace / "manifest.yaml"
    raw = yaml.safe_load(manifest.read_text())
    raw["purpose"] = "position_review"
    manifest.write_text(yaml.safe_dump(raw))
    with pytest.raises(ResearchWorkspaceConflictError, match="purpose"):
        resume_selected_workspace(
            operation_id=prepared.operation_id,
            db_path=tmp_path / "app",
            workspace=prepared.workspace,
            now=NOW,
            force=True,
        )


@pytest.mark.parametrize(
    ("filename", "key", "label"),
    [
        ("manifest.yaml", "purpose", "workspace manifest"),
        ("domain-inputs.yaml", "analysis_source", "domain inputs"),
    ],
)
def test_status_rejects_duplicate_fixed_workspace_fields_without_writes(
    tmp_path, capsys, filename, key, label
):
    prepared = prepare(tmp_path)
    db = tmp_path / "app"
    path = prepared.workspace / filename
    original = path.read_text(encoding="utf-8")
    assert key in yaml.safe_load(original)
    marker = "synthetic-shadowed-workspace-field"
    conflicting = f"{key}: {marker}\n" + original
    path.write_text(conflicting, encoding="utf-8")
    saved = db.read_bytes()

    assert main(["status", "--workspace", str(prepared.workspace), "--db", str(db)], now=NOW) == 3
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "invalid_source"
    assert f"invalid {label} YAML" in result["reason"]
    assert marker not in result["reason"]
    assert db.read_bytes() == saved
    assert path.read_text(encoding="utf-8") == conflicting


@pytest.fixture
def holding_case(tmp_path):
    from tests.helpers.db_seed import seed_ledger
    from tests.helpers.ledger import load_portfolio_ledger

    db = tmp_path / "holding-app"
    ledger = load_portfolio_ledger(Path("tests/fixtures/portfolio-ledger/representative.yaml"))
    seed_ledger(db, ledger)
    return db, tmp_path / "absent-market", ledger


def test_legacy_draft_cli_cannot_start_new_operation(tmp_path, capsys):
    source = tmp_path / "legacy-draft.json"
    source.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "request": {
                    "text": "合成の旧依頼",
                    "scope": "discover_new",
                    "requested_tickers": [],
                },
                "research_as_of": NOW.date().isoformat(),
                "input_known_at": NOW.isoformat(),
                "run_revision_id": None,
                "selection_summary": "合成の旧記録",
                "targets": [selected_target().model_dump(mode="json")],
                "input_gaps": [],
            }
        )
    )
    assert (
        main(
            [
                "prepare",
                "--selection-file",
                str(source),
                "--workspace",
                str(tmp_path / "workspace"),
                "--db",
                str(tmp_path / "app"),
                "--runs-path",
                str(tmp_path / "absent-runs"),
            ],
            now=NOW,
        )
        == 4
    )
    assert capsys.readouterr().err
    assert not (tmp_path / "app").exists()
    assert not (tmp_path / "workspace").exists()
    assert not (tmp_path / "absent-runs").exists()


def test_wider_coverage_only_for_recorded_holdings(tmp_path, holding_case):
    from baibai_engine.investment_judgment.workflow.selection_policy import research_capacity
    from baibai_engine.investment_judgment.workflow.workspace import ResearchWorkspaceConflictError

    assert research_capacity("review_positions", 10).max_deep_research_targets == 10
    for unrelated_scope in ("discover_new", "specified_stocks"):
        assert research_capacity(unrelated_scope, 10).max_deep_research_targets == 3
    db, _, _ = holding_case
    value = seed_generated_selection(
        runs=tmp_path / "runs", now=NOW, tickers=("2331",), scope="review_positions"
    )
    draft = generated_draft_for(value)
    targets = tuple(selected_target(t, "holding") for t in ("2331", "1001", "1002", "1003"))
    with pytest.raises(ResearchWorkspaceConflictError, match="purpose_conflict"):
        prepare_selected_workspace(
            draft=draft.model_copy(update={"targets": targets}),
            db_path=db,
            workspace=tmp_path / "new",
            runs_path=tmp_path / "runs",
            now=NOW,
        )
    assert OperationService(db).active() is None


def test_holding_resume_only_restores_changed_workspace_files(tmp_path, holding_case, monkeypatch):
    from baibai_engine.investment_judgment.workflow.workspace import files

    db, _, _ = holding_case
    value = seed_generated_selection(
        runs=tmp_path / "runs", now=NOW, tickers=("2331",), scope="review_positions"
    )
    prepared = prepare(tmp_path, value=value, db=db)
    workspace = prepared.workspace
    root = workspace / "manifest.yaml"
    child = workspace / "holdings" / "2331" / "manifest.yaml"
    root_before, child_before = root.read_bytes(), child.read_bytes()
    (tmp_path / "runs").unlink()
    writes = []
    write = files.write_text_atomic

    def record(path, text):
        writes.append(path)
        write(path, text)

    monkeypatch.setattr(files, "write_text_atomic", record)
    kwargs = dict(operation_id=prepared.operation_id, db_path=db, workspace=workspace, now=NOW)
    assert resume_selected_workspace(**kwargs).status == "resumed"
    assert writes == []
    child.unlink()
    assert resume_selected_workspace(**kwargs).selection_sha256 == prepared.selection_sha256
    assert writes == [child]
    writes.clear()
    assert (
        resume_selected_workspace(**kwargs, force=True).selection_sha256
        == prepared.selection_sha256
    )
    assert writes == [workspace / "domain-inputs.yaml", root, child]
    assert (root.read_bytes(), child.read_bytes()) == (root_before, child_before)
