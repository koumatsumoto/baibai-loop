"""一度の保存、同じ入力からの復旧、三入口から既存成果までのE2E。"""

import json
import socket
import sqlite3
from contextlib import closing
from dataclasses import asdict
from datetime import datetime, timedelta
from pathlib import Path

import pytest
import yaml
from tests.helpers.assessment_v1 import assessment_id, pair_payload
from tests.helpers.db_seed import seed_historical_operation
from tests.helpers.generated_selection import generated_draft_for, seed_generated_selection
from tests.helpers.proposal import fixture_review
from tests.helpers.research_selection import historical_operation, selected_target, selection
from tests.helpers.retained_model_generation import seed_generation

from baibai_engine.cli.investment_judgment import main
from baibai_engine.investment_judgment.company_research.document import ResearchDraft
from baibai_engine.investment_judgment.company_research.store import (
    ResearchStoreService,
    require_research_ref,
)
from baibai_engine.investment_judgment.trade_proposal.contracts import (
    TradeProposal,
)
from baibai_engine.investment_judgment.workflow.operation.progress import selection_binding
from baibai_engine.investment_judgment.workflow.operation.service import OperationService
from baibai_engine.investment_judgment.workflow.selection import (
    GeneratedResearchSelectionDraft,
    ResearchRequest,
    selection_sha256,
)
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


def resume_historical(tmp_path, value):
    operation = historical_operation(value)
    seed_historical_operation(tmp_path / "app", operation)
    return resume_selected_workspace(
        operation_id=operation.operation_id,
        db_path=tmp_path / "app",
        workspace=tmp_path / "workspace",
        now=NOW,
    )


def test_discover_new_preserves_selected_noncandidate_from_fixed_generation(tmp_path):
    from baibai_engine.investment_judgment.workflow.selection_query import (
        load_generated_selection_context,
    )

    runs = tmp_path / "runs"
    value = seed_generated_selection(runs=runs, now=NOW, tickers=("1234",))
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
    assert context["candidate_tickers"] == []
    original = runs.read_bytes()
    prepared = prepare(tmp_path, value=value)
    saved = selection_binding(OperationService(tmp_path / "app").get(prepared.operation_id).payload)
    assert prepared.status == "prepared"
    assert prepared.next_step == "investment-judgment status"
    assert saved.targets == value.targets
    assert saved.inputs.generation == value.inputs.generation
    assert saved.inputs.screening_selection == value.inputs.screening_selection
    assert runs.read_bytes() == original


@pytest.mark.parametrize(
    "unrecorded",
    [{}, {"earnings_forecast_source": None, "dividend_forecast_source": None}],
)
def test_forecast_sources_prepare_and_resume_from_fixed_analysis(tmp_path, monkeypatch, unrecorded):
    from tests.helpers.screening_run import screening_run_payload, seed_saved_run, stock_analysis

    from baibai_engine.investment_judgment.workflow.inputs import project_research_inputs
    from baibai_engine.machine_analysis.historical_evaluation.saved_analysis import (
        machine_valuation_from_analysis,
    )

    monkeypatch.setattr(socket, "socket", lambda *_a, **_kw: pytest.fail("Research used network"))
    # Saved JSON is the input; expectations below are independent of the projection helper.
    earnings = """{
        "status": "partially_unresolved", "disclosure_number": "income-unknown",
        "disclosed_at": "2026-09-06", "disclosed_time": null,
        "document_type": "EarnForecastRevision", "period_start": "2026-04-01",
        "period_end": "2027-03-31", "basis": "consolidated", "target_basis": "consolidated",
        "candidate_disclosure_numbers": "income-known,income-unknown",
        "forecast_eps_source_records": "income-known,income-unknown",
        "forecast_profit_source_records": null,
        "forecast_ordinary_profit_source_records": "income-known"
    }"""
    dividend = """{
        "status": "confirmed", "disclosure_number": "dividend",
        "disclosed_at": "2026-09-07", "disclosed_time": "15:00:00",
        "document_type": "DividendForecastRevision", "period_start": "2027-04-01",
        "period_end": "2028-03-31", "basis": "issuer_dividend", "target_basis": "issuer_dividend",
        "dps_forecast_annual_source_records": "dividend"
    }"""
    numbers = {
        "per_forward_sector_gap": -0.2,
        "market_price_yen": 1000.0,
        "er_annual": 0.05,
        "er_reversion_annual": 0.01,
        "er_carry_annual": 0.04,
        "dividend_yield": 0.04,
        "dps_actual_annual": 40.0,
        "dps_forecast_annual": 170.0,
        "dividend_basis": "actual_reported",
    }
    row = stock_analysis(
        "1234",
        per_forward=10.0,
        metrics={
            **numbers,
            "earnings_forecast_source": earnings,
            "dividend_forecast_source": dividend,
        },
    )
    runs = tmp_path / "runs"
    value = selection(
        now=NOW,
        tickers=("1234", "5678"),
        runs=runs,
        rows=[row, stock_analysis("5678", metrics=unrecorded)],
    )
    machine = machine_valuation_from_analysis(row)
    assert machine is not None
    original_run = runs.read_bytes()
    prepared = resume_historical(tmp_path, value)
    assert runs.read_bytes() == original_run
    saved = selection_binding(OperationService(tmp_path / "app").get(prepared.operation_id).payload)
    assert saved is not None
    fixed_snapshot = saved.model_dump_json()
    inputs_path = prepared.workspace / "domain-inputs.yaml"
    first = inputs_path.read_bytes()
    inputs = yaml.safe_load(first)
    security = inputs["securities"]["1234"]
    assert security["forecast_sources"] == {
        "earnings_forecast_source": {
            "status": "partially_unresolved",
            "disclosure_number": "income-unknown",
            "disclosed_at": "2026-09-06",
            "disclosed_time": None,
            "document_type": "EarnForecastRevision",
            "period_start": "2026-04-01",
            "period_end": "2027-03-31",
            "basis": "consolidated",
            "target_basis": "consolidated",
            "candidate_disclosure_numbers": "income-known,income-unknown",
            "forecast_eps_source_records": "income-known,income-unknown",
            "forecast_profit_source_records": None,
            "forecast_ordinary_profit_source_records": "income-known",
        },
        "dividend_forecast_source": {
            "status": "confirmed",
            "disclosure_number": "dividend",
            "disclosed_at": "2026-09-07",
            "disclosed_time": "15:00:00",
            "document_type": "DividendForecastRevision",
            "period_start": "2027-04-01",
            "period_end": "2028-03-31",
            "basis": "issuer_dividend",
            "target_basis": "issuer_dividend",
            "dps_forecast_annual_source_records": "dividend",
        },
    }
    assert security["machine_valuation"]["run_revision_id"] == "run-synthetic"
    estimate = security["machine_valuation"]["estimate"]
    assert estimate == asdict(machine)
    estimate_keys = {
        "er_reversion_annual": "reversion_annual",
        "er_carry_annual": "carry_annual",
    }
    for key, expected in numbers.items():
        if key != "per_forward_sector_gap":
            assert estimate[estimate_keys.get(key, key)] == expected
    assert inputs["securities"]["5678"]["forecast_sources"] == {
        "earnings_forecast_source": None,
        "dividend_forecast_source": None,
    }
    assert saved.inputs.analysis.analyses["5678"]["metrics"] == unrecorded
    assert saved.inputs.analysis.analyses["1234"]["metrics"]["earnings_forecast_source"] == earnings
    assert saved.inputs.analysis.analyses["1234"]["metrics"]["dividend_forecast_source"] == dividend

    def forbidden(*_a, **_kw):
        pytest.fail("fixed forecast source projection reread a store")

    with monkeypatch.context() as projection_only:
        projection_only.setattr(sqlite3, "connect", forbidden)
        assert project_research_inputs(saved) == inputs
    monkeypatch.setattr(selected_prepare, "read_research_model_inputs_from_connection", forbidden)
    seed_saved_run(
        runs,
        screening_run_payload(
            as_of="2026-09-08",
            stock_analyses=[
                stock_analysis(
                    "1234",
                    metrics={"er_annual": 0.99, "earnings_forecast_source": '{"status":"changed"}'},
                )
            ],
        ),
        run_revision_id="replacement",
    )
    for remove_run in (False, True):
        if remove_run:
            runs.unlink()
        inputs_path.unlink()
        resumed = resume_selected_workspace(
            operation_id=prepared.operation_id,
            db_path=tmp_path / "app",
            workspace=prepared.workspace,
            now=NOW + timedelta(days=2),
            force=True,
        )
        assert resumed.selection_sha256 == prepared.selection_sha256
        assert inputs_path.read_bytes() == first
        reread = selection_binding(
            OperationService(tmp_path / "app").get(prepared.operation_id).payload
        )
        assert reread is not None
        assert reread.model_dump_json() == fixed_snapshot
    assert saved.model_dump_json() == fixed_snapshot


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
def test_resume_validates_and_projects_one_saved_operation(tmp_path, monkeypatch, force):
    prepared = prepare(tmp_path)
    app = tmp_path / "app"
    original_app = app.read_bytes()
    original_inputs = (prepared.workspace / "domain-inputs.yaml").read_bytes()
    original_get = OperationService.get
    reads = []

    def read_once(service, operation_id):
        reads.append(operation_id)
        assert len(reads) == 1, "resume expanded the full fixed input tree again"
        return original_get(service, operation_id)

    monkeypatch.setattr(OperationService, "get", read_once)
    resumed = resume_selected_workspace(
        operation_id=prepared.operation_id,
        db_path=app,
        workspace=prepared.workspace,
        now=NOW + timedelta(days=1),
        force=force,
    )
    assert reads == [prepared.operation_id]
    assert resumed.operation_id == prepared.operation_id
    assert resumed.selection_sha256 == prepared.selection_sha256
    assert resumed.status == "resumed"
    assert app.read_bytes() == original_app
    assert (prepared.workspace / "domain-inputs.yaml").read_bytes() == original_inputs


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
@pytest.mark.parametrize("generated", [False, True], ids=["legacy", "five_models"])
def test_selected_promote_proposal_and_completion_use_current_scope(
    tmp_path, scope, generated, monkeypatch, capsys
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
    if generated:
        generation = seed_generation(tmp_path / "runs", now=NOW, as_of=NOW.date())
        prepared = prepare_selected_workspace(
            draft=GeneratedResearchSelectionDraft(
                schema_version=2,
                request=ResearchRequest(
                    text="合成例：投資提案して",
                    scope=scope,
                    requested_tickers=("1234",) if scope == "specified_stocks" else (),
                ),
                research_as_of=NOW.date(),
                input_known_at=NOW,
                generation_id=generation.generation_id,
                screening_selection_id="policy-1",
                selection_summary="合成五モデルから判断経路を検証する",
                targets=(selected_target(),),
            ),
            db_path=tmp_path / "app",
            workspace=tmp_path / "workspace",
            runs_path=tmp_path / "runs",
            now=NOW,
        )
        # The entire judgment path must work after the rebuildable cache disappears.
        (tmp_path / "runs").unlink()
    else:
        value = selection(now=NOW, tickers=("1234",), scope=scope, runs=tmp_path / "runs")
        prepared = resume_historical(tmp_path, value)
    saved_selection = selection_binding(
        OperationService(tmp_path / "app").get(prepared.operation_id).payload
    )
    assert saved_selection.schema_version == (5 if generated else 2)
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
    if generated:
        assert proposal.liquidity_context[0].generation_id == "fixed-synthetic"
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


def test_previous_analysis_day_current_research_and_formal_assessment_are_separate(tmp_path):
    from tests.helpers.screening_run import (
        read_seeded_analysis,
        screening_run_payload,
        seed_saved_run,
        stock_analysis,
    )

    from baibai_engine.investment_judgment.workflow.inputs import project_research_inputs
    from baibai_engine.investment_judgment.workflow.selection import AnalysisInputSnapshot

    runs = tmp_path / "runs"
    row = stock_analysis("1234", name="合成会社", metrics={"er_annual": 0.13})
    payload = screening_run_payload(
        as_of="2026-09-06", run_at="2026-09-06T18:00:00+09:00", stock_analyses=[row]
    )
    payload.pop("er_model_version")
    revision = "run-revision-" + "a" * 32
    seed_saved_run(runs, payload, run_revision_id=revision)
    header, stored_rows = read_seeded_analysis(runs, revision)
    analysis = AnalysisInputSnapshot(
        run_revision_id=revision,
        analysis_as_of=datetime.fromisoformat(header["asof_date"]).date(),
        run_at=datetime.fromisoformat(header["run_at"]),
        screening_rules_hash=header.get("screening_rules_hash"),
        er_model_version=header.get("er_model_version"),
        analyses={row["ticker"]: row for row in stored_rows},
    )
    value = selection(now=NOW, tickers=("1234",))
    value = value.model_copy(
        update={"inputs": value.inputs.model_copy(update={"analysis": analysis, "input_gaps": ()})}
    )
    prepared = resume_historical(tmp_path, value)
    saved = selection_binding(OperationService(tmp_path / "app").get(prepared.operation_id).payload)
    assert saved.research_as_of.isoformat() == "2026-09-07"
    assert saved.inputs.analysis.analysis_as_of.isoformat() == "2026-09-06"
    assert saved.inputs.analysis.er_model_version is None
    canonical_row = dict(saved.inputs.analysis.analyses["1234"])
    candidate = canonical_row.pop("candidate")
    assert candidate["reasons"] == []
    assert canonical_row == row
    projected = project_research_inputs(saved)
    assert projected["securities"]["1234"]["machine_valuation"]["as_of"] == "2026-09-06"
    assert projected["analysis_source"] == {
        "run_revision_id": "run-revision-" + "a" * 32,
        "analysis_as_of": "2026-09-06",
        "run_at": "2026-09-06T18:00:00+09:00",
        "screening_rules_hash": analysis.screening_rules_hash,
        "er_model_version": None,
    }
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


def test_tampered_projection_and_manifest_are_rejected_and_force_keeps_authored_files(tmp_path):
    prepared = prepare(tmp_path)
    file = prepared.workspace / "domain-inputs.yaml"
    original = file.read_bytes()
    file.write_text("modified: true\n")
    with pytest.raises(ResearchWorkspaceConflictError, match="fixed snapshot"):
        compute_status(prepared.workspace, db_path=tmp_path / "app", now=NOW)
    resume_selected_workspace(
        operation_id=prepared.operation_id,
        db_path=tmp_path / "app",
        workspace=prepared.workspace,
        now=NOW,
        force=True,
    )
    assert file.read_bytes() == original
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
    historical = selection(now=NOW, tickers=("1234",))
    source.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "request": historical.request.model_dump(mode="json"),
                "research_as_of": historical.research_as_of.isoformat(),
                "input_known_at": historical.input_known_at.isoformat(),
                "run_revision_id": None,
                "selection_summary": historical.selection_summary,
                "targets": [target.model_dump(mode="json") for target in historical.targets],
                "input_gaps": [gap.model_dump(mode="json") for gap in historical.inputs.input_gaps],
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


def test_historical_capacity_and_hash_survive_current_policy_change(tmp_path, monkeypatch):
    from baibai_engine.investment_judgment.workflow import selection_policy
    from baibai_engine.investment_judgment.workflow.selection_policy import ResearchCapacity

    saved = selection(now=NOW, tickers=("1000", "1001", "1002"))
    operation = historical_operation(saved)
    seed_historical_operation(tmp_path / "app", operation)
    monkeypatch.setattr(
        selection_policy, "CURRENT_RESEARCH_CAPACITY", ResearchCapacity(max_deep_research_targets=1)
    )
    resumed = resume_selected_workspace(
        operation_id=operation.operation_id,
        db_path=tmp_path / "app",
        workspace=tmp_path / "workspace",
        now=NOW,
    )
    assert resumed.selected_count == 3
    assert resumed.selection_sha256 == selection_sha256(saved)
    assert (
        selection_binding(OperationService(tmp_path / "app").get(operation.operation_id).payload)
        == saved
    )


def test_prepare_retry_releases_manifest_selection_before_resume(tmp_path, monkeypatch):
    import gc
    import weakref

    value = seed_generated_selection(runs=tmp_path / "runs", now=NOW, tickers=("1234",))
    first = prepare(tmp_path, value=value)
    original = selected_prepare.workspace_selection
    resume = selected_prepare.resume_selected_workspace
    selections = []

    def observe(*args, **kwargs):
        result = original(*args, **kwargs)
        selections.append(weakref.ref(result))
        return result

    def resume_after_release(*args, **kwargs):
        gc.collect()
        assert selections[0]() is None
        return resume(*args, **kwargs)

    monkeypatch.setattr(selected_prepare, "workspace_selection", observe)
    monkeypatch.setattr(selected_prepare, "resume_selected_workspace", resume_after_release)
    retried = prepare(tmp_path, value=value)
    assert retried.status == "resumed"
    assert retried.operation_id == first.operation_id
    assert retried.selection_sha256 == first.selection_sha256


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
