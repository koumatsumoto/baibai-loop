"""保存モデル→Selection→再開・提案入力の経路。投資成績やAI判断の証明ではない。"""

import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
import yaml
from tests.helpers.generated_selection import seed_generated_selection
from tests.helpers.model_generation import indexed_fixture_selection, publish_generation
from tests.helpers.research_selection import selected_target
from tests.helpers.retained_model_generation import seed_generation

from baibai_engine.investment_judgment.trade_proposal.contracts import GeneratedLiquidityContext
from baibai_engine.investment_judgment.trade_proposal.inputs import proposal_liquidity_context
from baibai_engine.investment_judgment.workflow.generated_inputs import project_generated_inputs
from baibai_engine.investment_judgment.workflow.inputs import project_research_inputs
from baibai_engine.investment_judgment.workflow.operation.models import OperationPayload
from baibai_engine.investment_judgment.workflow.operation.progress import selection_binding
from baibai_engine.investment_judgment.workflow.operation.service import OperationService
from baibai_engine.investment_judgment.workflow.selection import (
    GeneratedResearchSelectionDraft,
    ResearchRequest,
    parse_selection,
    selection_sha256,
)
from baibai_engine.investment_judgment.workflow.selection_query import (
    load_generated_selection_context,
)
from baibai_engine.investment_judgment.workflow.workspace.selected_prepare import (
    prepare_selected_workspace,
    resume_selected_workspace,
)
from baibai_engine.machine_analysis.generation.contracts import GeneratedModel
from baibai_engine.machine_analysis.generation.query import read_generation, read_model_inputs
from baibai_engine.machine_analysis.screening.selection_store import ScreeningSelectionStore

NOW = datetime(2026, 10, 25, 9, tzinfo=UTC)
AS_OF = date(2026, 10, 23)


def test_generated_context_does_not_reselect_and_keeps_non_candidates(tmp_path, monkeypatch):
    path = tmp_path / "runs.sqlite"
    fixed = seed_generation(path, now=NOW, as_of=AS_OF)
    identity, index = indexed_fixture_selection(fixed, ("1234",))
    ScreeningSelectionStore(path).publish(identity, index)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            "UPDATE screening_selection SET published_at=? WHERE selection_id=?",
            (NOW.isoformat(), identity),
        )
    request = ResearchRequest(text="比較する", scope="discover_new")

    def forbidden(*args, **kwargs):
        raise AssertionError("must not calculate candidates or live model inputs")

    monkeypatch.setattr(
        "baibai_engine.machine_analysis.screening.selection_query.read_publication", forbidden
    )
    result = load_generated_selection_context(
        request=request,
        generation_id=None,
        screening_selection_id=identity,
        research_as_of=AS_OF,
        known_at=NOW,
        runs_path=path,
        db_path=tmp_path / "absent",
        comparison_tickers=("5678",),
    )
    assert result["generation_id"] == "fixed-synthetic"
    assert result["model_inputs"]["securities"]["5678"]["not_generated"]
    assert "candidate_tickers" not in result
    assert set(result["model_inputs"]["securities"]) == {"5678"}


@pytest.mark.parametrize("with_price_path", [False, True])
def test_prepare_resume_and_proposal_use_saved_generation_not_mutable_inputs(
    tmp_path, monkeypatch, with_price_path
):
    runs = tmp_path / "runs.sqlite"
    generation = seed_generation(runs, now=NOW, as_of=AS_OF, with_price_path=with_price_path)
    draft = GeneratedResearchSelectionDraft(
        schema_version=2,
        request=ResearchRequest(
            text="調査する", scope="specified_stocks", requested_tickers=("1234",)
        ),
        research_as_of=AS_OF,
        input_known_at=NOW,
        generation_id=generation.generation_id,
        screening_selection_id="policy-1",
        selection_summary="根拠を比較",
        targets=(selected_target(),),
    )

    workspace = tmp_path / "research"
    db = tmp_path / "app.sqlite"
    prepared = prepare_selected_workspace(
        draft=draft,
        db_path=db,
        workspace=workspace,
        runs_path=runs,
        now=NOW,
    )
    saved = selection_binding(OperationService(db).get(prepared.operation_id).payload)
    assert saved.schema_version == 5
    assert saved.inputs.screening_selection.result.policy.earnings_limit == 20
    digest = selection_sha256(saved)
    original = project_research_inputs(saved)
    assert "machine_valuation" not in original["securities"]["1234"]
    assert original["screening_selection"]["result"]["policy"]["earnings_limit"] == 20
    assert "not_generated" in original["securities"]["1234"]
    assert ("price_path" in original["securities"]["1234"]["technical_analysis"]) == with_price_path
    (adv,) = proposal_liquidity_context(saved)
    assert isinstance(adv, GeneratedLiquidityContext)
    assert adv.adv_yen == Decimal("125000000")
    runs.unlink()
    resumed = resume_selected_workspace(
        operation_id=prepared.operation_id, db_path=db, workspace=workspace, now=NOW
    )
    assert resumed.selection_sha256 == digest
    assert yaml.safe_load((workspace / "domain-inputs.yaml").read_text()) == original
    assert project_research_inputs(parse_selection(saved.model_dump(mode="json"))) == original


def test_current_v5_projection_is_detached_and_keeps_selection_hash(tmp_path):
    runs = tmp_path / "runs"
    seed_generation(runs, now=NOW, as_of=AS_OF)
    saved = read_model_inputs("fixed-synthetic", subjects=("1234", "market"), path=runs)
    before = saved.model_dump_json()
    projection = project_generated_inputs(saved)
    projection["securities"]["1234"]["company_financials"]["earnings_price"]["earnings_yield"] = 999
    assert saved.model_dump_json() == before
    current = seed_generated_selection(
        runs=tmp_path / "current-runs", now=NOW, tickers=("1234",), models=saved.models
    )
    raw = current.model_dump(mode="json")
    restored = parse_selection(raw)
    projected = project_research_inputs(restored)
    projected["securities"]["1234"]["company_financials"]["earnings_price"]["earnings_yield"] = 999
    assert restored.model_dump(mode="json") == raw
    assert selection_sha256(restored) == selection_sha256(current)


@pytest.mark.parametrize(
    ("actual_dps", "forecast_dps", "eps", "cfo"),
    [(40.0, 12.0, -7.0, -10.0), (0.0, None, 0.0, None), (None, 0.0, None, 0.0)],
)
def test_fixed_selection_preserves_actual_and_forecast_dividends_and_signed_financials(
    tmp_path, actual_dps, forecast_dps, eps, cfo
):
    # L2 owns calculation. Research must not substitute a forecast, interpret missing
    # as zero, or reconstruct another candidate/valuation to display a fixed result.
    financial = {
        "dps_actual_annual": actual_dps,
        "dps_forecast_annual": forecast_dps,
        "forecast_eps_yen": eps,
        "cfo": cfo,
    }
    model = GeneratedModel(
        model_id="company_financials",
        subject="1234",
        calculation_revision="fixed-financial",
        payload={"financial": financial},
    )
    runs = tmp_path / "runs"
    selected = seed_generated_selection(
        runs=runs, now=NOW, tickers=("1234", "5678"), models=(model,)
    )
    payload, digest = selected.model_dump(mode="json"), selection_sha256(selected)
    runs.unlink()
    saved = parse_selection(payload)
    securities = project_research_inputs(saved)["securities"]
    assert securities["1234"]["company_financials"]["financial"] == financial
    assert "company_financials" in securities["5678"]["not_generated"]
    assert saved.model_dump(mode="json") == payload
    assert selection_sha256(saved) == digest


def test_generation_after_cutoff_is_rejected(tmp_path):
    path = tmp_path / "runs"
    seed_generation(path, now=NOW, as_of=AS_OF)
    with pytest.raises(ValueError, match="after the research cutoff"):
        load_generated_selection_context(
            request=ResearchRequest(
                text="調査", scope="specified_stocks", requested_tickers=("1234",)
            ),
            generation_id="fixed-synthetic",
            screening_selection_id=None,
            research_as_of=AS_OF,
            known_at=NOW - timedelta(days=1),
            runs_path=path,
            db_path=tmp_path / "missing",
        )


def test_context_cli_uses_fixed_generation_and_keeps_comparison_subjects(tmp_path, capsys):
    import json

    from baibai_engine.cli.investment_judgment import main

    runs = tmp_path / "runs.sqlite"
    fixed = seed_generation(runs, now=NOW, as_of=AS_OF)
    identity, index = indexed_fixture_selection(fixed, ("1234",))
    ScreeningSelectionStore(runs).publish(identity, index)
    with closing(sqlite3.connect(runs)) as db, db:
        db.execute(
            "UPDATE screening_selection SET published_at=? WHERE selection_id=?",
            (NOW.isoformat(), identity),
        )
    before = runs.read_bytes()
    assert (
        main(
            [
                "selection-context",
                "--request",
                "合成比較",
                "--scope",
                "discover_new",
                "--generation-id",
                "fixed-synthetic",
                "--screening-selection-id",
                identity,
                "--runs-path",
                str(runs),
                "--db",
                str(tmp_path / "absent-app"),
                "--compare-ticker",
                "5678",
            ],
            now=NOW,
        )
        == 0
    )
    result = json.loads(capsys.readouterr().out)
    assert result["request"]["scope"] == "discover_new"
    assert result["generation_id"] == "fixed-synthetic"
    assert "candidate_tickers" not in result
    assert result["discovery"]["outside_universe"] == ["5678"]
    assert not result["discovery"]["rows"]
    assert set(result["model_inputs"]["securities"]) == {"5678"}
    assert result["model_inputs"]["securities"]["5678"]["not_generated"]
    assert runs.read_bytes() == before


@pytest.mark.parametrize("explicit", [False, True])
def test_policy_published_after_cutoff_is_not_admitted(tmp_path, explicit):
    runs = tmp_path / "runs.sqlite"
    seed_generation(runs, now=NOW, as_of=AS_OF)
    kwargs = dict(
        request=ResearchRequest(text="調査", scope="discover_new"),
        generation_id=None,
        screening_selection_id="policy-1" if explicit else None,
        research_as_of=AS_OF,
        known_at=NOW - timedelta(seconds=45),
        runs_path=runs,
        db_path=tmp_path / "absent",
    )
    if explicit:
        with pytest.raises(ValueError, match="not yet published"):
            load_generated_selection_context(**kwargs)
    else:
        assert load_generated_selection_context(**kwargs)["status"] == "inputs_required"


def test_scoped_additional_models_reach_fixed_selection_and_resume(tmp_path):
    """追加モデル・業種・複数市場を保存から再開まで通し、候補政策とは分離する。"""
    from baibai_engine.machine_analysis.generation.contracts import (
        GeneratedModel,
        GenerationSubject,
        ModelGeneration,
    )
    from baibai_engine.machine_analysis.generation.query import read_research_model_inputs

    runs = tmp_path / "runs.sqlite"
    original = seed_generation(runs, now=NOW, as_of=AS_OF)
    stock_models = tuple(model.model_id for model in original.models if model.subject == "1234")
    plan = {
        "1234": GenerationSubject(
            scope="stock",
            model_ids=(*stock_models, "stress_probe"),
            related_subjects=("sector:food",),
        ),
        "5678": GenerationSubject(
            scope="stock",
            model_ids=("stress_probe",),
            related_subjects=("sector:food",),
        ),
        "9999": GenerationSubject(scope="stock", model_ids=("stress_probe",)),
        "sector:food": GenerationSubject(scope="sector", model_ids=("sector_probe",)),
        "sector:unrelated": GenerationSubject(scope="sector", model_ids=("sector_probe",)),
        "market": GenerationSubject(scope="market", model_ids=("market_context", "macro_probe")),
        "market:world": GenerationSubject(scope="market", model_ids=("macro_probe",)),
    }
    # A test-only sixth model is explicitly composed from shared observations.
    # It is not registered in production and does not add a candidate-policy vote.
    from baibai_engine.machine_analysis.observations.prices.price_models import PriceBar

    def stress_probe(bars):
        if len(bars) < 2:
            return {"value": None, "reason": "not_observed"}
        return {"value": (bars[-1].price / bars[0].price - 1) * 100}

    shared_prices = {
        "1234": (PriceBar(AS_OF, 100.0, None),),
        "9999": (
            PriceBar(AS_OF - timedelta(days=1), 100.0, None),
            PriceBar(AS_OF, 110.0, None),
        ),
    }
    extra = tuple(
        GeneratedModel(
            model_id=model, subject=subject, calculation_revision="probe-v1", payload=payload
        )
        for model, subject, payload in (
            ("stress_probe", "1234", stress_probe(shared_prices["1234"])),
            ("stress_probe", "9999", stress_probe(shared_prices["9999"])),
            ("sector_probe", "sector:food", {"value": 0.7}),
            ("sector_probe", "sector:unrelated", {"value": 0.9}),
            ("macro_probe", "market", {"value": 0}),
            ("macro_probe", "market:world", {"value": None, "reason": "not_observed"}),
        )
    )
    generation = ModelGeneration.model_validate(
        {
            **original.model_dump(),
            "schema_version": 2,
            "generation_id": "scoped-synthetic",
            "subject_plan": plan,
            "models": (*original.models, *extra),
        }
    )
    publish_generation(generation, path=runs)
    fixed = read_research_model_inputs(
        generation.generation_id, targets=("1234", "5678", "7777"), path=runs
    )
    assert set(fixed.subjects) == {"1234", "5678", "7777", "sector:food", "market", "market:world"}
    assert set(fixed.subject_plan) == set(fixed.subjects) - {"7777"}
    projected = project_generated_inputs(fixed)
    assert projected["securities"]["1234"]["models"]["stress_probe"] == {
        "value": None,
        "reason": "not_observed",
    }
    assert "stress_probe" not in projected["securities"]["1234"]["not_generated"]
    assert projected["securities"]["5678"]["not_generated"] == ["stress_probe"]
    assert projected["shared_subjects"]["sector:food"]["models"]["sector_probe"]["value"] == 0.7
    assert projected["shared_subjects"]["market"]["models"]["macro_probe"]["value"] == 0
    assert projected["shared_subjects"]["market:world"]["models"]["macro_probe"]["value"] is None
    assert projected["securities"]["7777"]["generation_scope_status"] == "outside_generation_scope"
    assert projected["securities"]["7777"]["models"] == {}
    assert projected["securities"]["7777"]["not_generated"] == []
    assert "7777" not in generation.subject_plan
    assert "9999" not in projected["securities"]
    assert "sector:unrelated" not in projected["shared_subjects"]

    draft = GeneratedResearchSelectionDraft(
        schema_version=2,
        request=ResearchRequest(
            text="固定した複数モデルを比較",
            scope="specified_stocks",
            requested_tickers=("1234", "5678", "7777"),
        ),
        research_as_of=AS_OF,
        input_known_at=NOW,
        generation_id=generation.generation_id,
        selection_summary="候補政策を変えず追加モデルを調査する",
        targets=(selected_target("1234"), selected_target("5678"), selected_target("7777")),
    )
    workspace, database = tmp_path / "research", tmp_path / "application.sqlite"
    prepared = prepare_selected_workspace(
        draft=draft, db_path=database, workspace=workspace, runs_path=runs, now=NOW
    )
    saved = selection_binding(OperationService(database).get(prepared.operation_id).payload)
    # 入力slice自身からは、落とされた市場共有subjectを復元できない。
    # 初回admissionは元Generationの完全headerを使って照合する。
    truncated = read_model_inputs(
        generation.generation_id, subjects=("1234", "5678", "7777", "sector:food"), path=runs
    )
    altered = saved.model_dump(mode="json")
    altered["inputs"]["generation"] = truncated.model_dump(mode="json")
    assert parse_selection(altered).inputs.generation == truncated
    rejected = tmp_path / "rejected.sqlite"
    with pytest.raises(ValueError, match="differs from its canonical generation"):
        OperationService(rejected, runs_path=runs).start(
            session_kind="capital-allocation",
            as_of=AS_OF,
            started_at=NOW,
            payload=OperationPayload(checkpoint="start", artifacts=(altered,)),
        )
    assert not rejected.exists()
    before = project_research_inputs(saved)
    digest = selection_sha256(saved)
    runs.unlink()
    resumed = resume_selected_workspace(
        operation_id=prepared.operation_id, db_path=database, workspace=workspace, now=NOW
    )
    assert resumed.selection_sha256 == digest
    assert yaml.safe_load((workspace / "domain-inputs.yaml").read_text()) == before
    assert project_research_inputs(parse_selection(saved.model_dump(mode="json"))) == before


def test_v1_generation_metadata_and_fixed_slice_do_not_gain_new_default_fields(tmp_path):
    import json
    import sqlite3
    from contextlib import closing

    from baibai_engine.machine_analysis.generation.contracts import (
        GenerationMetadata,
        ModelInputSlice,
    )
    from baibai_engine.primitives.json import canonical_json

    runs = tmp_path / "runs.sqlite"
    original = seed_generation(runs, now=NOW, as_of=AS_OF)
    expected = {
        "schema_version": 1,
        "generation_id": "fixed-synthetic",
        "as_of": "2026-10-23",
        "evaluation_time": "2026-10-25T08:59:00Z",
        "inputs": {
            "market": {"kind": "lake_release", "reference": "synthetic", "sha256": "a" * 64}
        },
    }
    with closing(sqlite3.connect(runs)) as connection:
        header = connection.execute(
            "SELECT header FROM model_generation WHERE generation_id=?", (original.generation_id,)
        ).fetchone()[0]
    assert json.loads(header) == expected
    assert (
        canonical_json(GenerationMetadata.model_validate(expected).model_dump(mode="json"))
        == header
    )
    fixed = read_model_inputs(original.generation_id, subjects=("1234", "market"), path=runs)
    raw = fixed.model_dump(mode="json")
    assert "subject_plan" not in raw
    assert ModelInputSlice.model_validate(raw).model_dump(mode="json") == raw


@pytest.mark.parametrize("legacy_social", [False, True])
def test_shared_trend_payloads_survive_selection_and_operation_resume(tmp_path, legacy_social):
    import sqlite3
    from contextlib import closing

    from baibai_engine.machine_analysis.generation.contracts import (
        GeneratedModel,
        GenerationSubject,
    )

    runs = tmp_path / "runs.sqlite"
    old = seed_generation(runs, now=NOW, as_of=AS_OF)

    def stored_old_rows():
        with closing(sqlite3.connect(runs)) as connection:
            header = (
                connection.execute(
                    "SELECT header FROM model_generation WHERE generation_id=?",
                    (old.generation_id,),
                )
                .fetchone()[0]
                .encode("utf-8")
            )
            models = tuple(
                connection.execute(
                    "SELECT model_id,subject,calculation_revision,payload_gzip FROM generated_model "
                    "WHERE generation_id=? ORDER BY model_id,subject",
                    (old.generation_id,),
                ).fetchall()
            )
            return header, models

    # Compare the canonical bytes actually retained in SQLite, including compressed
    # payloads. Python dict insertion order before publication is not saved identity.
    old_bytes = stored_old_rows()
    old_decoded = read_generation(old.generation_id, path=runs).model_dump_json()
    artifact_ref = {"artifact_id": "retained-policy-example", "sha256": "a" * 64}
    revision = "social-trends-v1" if legacy_social else "social-trends-v2"
    # v1 preserved a false change flag for equal amounts with different occurrence
    # dates. L3 must present the retained interpretation without recalculating it.
    social = {
        "input_manifest": {"selected": [artifact_ref]},
        "observations": [{"claim": {"kind": "announced_plan", "scheduled_for": "2026-09-24"}}],
        "comparisons": [
            {
                "changed": not legacy_social,
                "current": {"claim": {"occurred_on": "2026-09-18", "quantity": {"value": "1.75"}}},
                "baseline": {"claim": {"occurred_on": "2026-07-01", "quantity": {"value": "1.75"}}},
            }
        ],
    }
    planned = tuple(model.model_id for model in old.models if model.subject == "1234")
    new = old.model_copy(
        update={
            "generation_id": "shared-trends",
            "evaluation_time": NOW,
            "schema_version": 2,
            "subject_plan": {
                "1234": GenerationSubject(scope="stock", model_ids=planned),
                "market": GenerationSubject(scope="market", model_ids=("market_context",)),
                "market:global": GenerationSubject(scope="market", model_ids=("social_trends",)),
            },
            "models": (
                *old.models,
                GeneratedModel(
                    model_id="social_trends",
                    subject="market:global",
                    calculation_revision=revision,
                    payload=social,
                ),
            ),
        }
    )
    publish_generation(new, path=runs)
    draft = GeneratedResearchSelectionDraft(
        schema_version=2,
        request=ResearchRequest(
            text="保存された政策主張を調べる", scope="specified_stocks", requested_tickers=("1234",)
        ),
        research_as_of=AS_OF,
        input_known_at=NOW,
        generation_id=new.generation_id,
        screening_selection_id=None,
        selection_summary="合成の予定と事実を区別する",
        targets=(selected_target(),),
    )
    workspace, db = tmp_path / "research", tmp_path / "app.sqlite"
    prepared = prepare_selected_workspace(
        draft=draft, db_path=db, workspace=workspace, runs_path=runs, now=NOW
    )
    saved = selection_binding(OperationService(db).get(prepared.operation_id).payload)
    before = project_research_inputs(saved)
    shared = before["shared_subjects"]["market:global"]["models"]["social_trends"]
    assert shared == social
    assert (
        before["shared_subjects"]["market:global"]["calculation_revisions"]["social_trends"]
        == revision
    )
    assert shared["input_manifest"]["selected"] == [artifact_ref]
    assert any(row["claim"]["kind"] == "announced_plan" for row in shared["observations"])
    assert stored_old_rows() == old_bytes
    assert read_generation(old.generation_id, path=runs).model_dump_json() == old_decoded
    runs.unlink()
    resumed = resume_selected_workspace(
        operation_id=prepared.operation_id, db_path=db, workspace=workspace, now=NOW
    )
    assert resumed.selection_sha256 == selection_sha256(saved)
    assert yaml.safe_load((workspace / "domain-inputs.yaml").read_text()) == before


def test_market_display_semantics_compaction_is_lossless_and_detached():
    from copy import deepcopy

    from baibai_engine.investment_judgment.workflow.generated_inputs import _project_market_context
    from baibai_engine.primitives.json import canonical_json

    common = {"mode": "saved", "known_at_applied": False, "limitation": "Synthetic common caveat"}
    original = {
        "reading": {
            "read_semantics": common,
            "series": [
                {
                    "series_id": "a",
                    "latest_value": 0,
                    "flags": [],
                    "notes": ["keep"],
                    "read_semantics": {
                        **common,
                        "vintage_selection": "latest",
                        "vintage_cutoff": None,
                    },
                },
                {
                    "series_id": "b",
                    "latest_value": None,
                    "flags": ["missing"],
                    "read_semantics": {
                        **common,
                        "known_at_applied": True,
                        "vintage_cutoff": "2026-11-02",
                    },
                },
                {
                    "series_id": "c",
                    "latest_value": -1.13,
                    "read_semantics": {**common, "known_at_applied": 0},
                },
            ],
        }
    }
    before = deepcopy(original)
    projected = _project_market_context(
        original, full_result_ref="/inputs/generation/models/0/payload"
    )
    assert original == before
    assert projected["full_result_ref"] == "/inputs/generation/models/0/payload"
    assert "inherits" in projected["reading"]["read_semantics_inheritance"]
    for old, new in zip(original["reading"]["series"], projected["reading"]["series"], strict=True):
        reconstructed = {
            **new,
            "read_semantics": {**projected["reading"]["read_semantics"], **new["read_semantics"]},
        }
        assert canonical_json(reconstructed) == canonical_json(old)
    projected["reading"]["series"][0]["notes"].append("changed")
    assert original == before


def test_market_display_serializes_common_semantics_once_per_projection(monkeypatch):
    from baibai_engine.investment_judgment.workflow import generated_inputs

    serialize = generated_inputs.canonical_json
    calls = []

    def counted(value):
        calls.append(value)
        return serialize(value)

    monkeypatch.setattr(generated_inputs, "canonical_json", counted)
    for mode in ("saved", "other_saved_slice"):
        calls.clear()
        common = {"mode": mode, "known_at_applied": False}
        original = {
            "reading": {
                "read_semantics": common,
                "series": [
                    {"read_semantics": {**common, "vintage_cutoff": None}} for _ in range(4)
                ],
            }
        }
        result = generated_inputs._project_market_context(original, full_result_ref="saved")
        assert result["reading"]["read_semantics"] == common
        assert all(
            row["read_semantics"] == {"vintage_cutoff": None} for row in result["reading"]["series"]
        )
        # One encoding per common value and per corresponding row value, not
        # another copy of every common value for every series.
        assert len(calls) == len(common) * (1 + len(original["reading"]["series"]))


def test_market_display_checks_all_rows_before_encoding_common_semantics(monkeypatch):
    from baibai_engine.investment_judgment.workflow import generated_inputs

    def unexpected(value):
        raise AssertionError("partial saved rows must remain untouched")

    monkeypatch.setattr(generated_inputs, "canonical_json", unexpected)
    original = {
        "reading": {
            "read_semantics": {"known_at_applied": False},
            "series": [{"read_semantics": {"known_at_applied": False}}, {}],
        }
    }
    assert generated_inputs._project_market_context(original, full_result_ref="unused") == original


@pytest.mark.parametrize("row", [{"series_id": "a"}, {"read_semantics": {}}, None])
def test_market_display_does_not_invent_metadata_for_partial_rows(row):
    from baibai_engine.investment_judgment.workflow.generated_inputs import _project_market_context

    original = {"reading": {"read_semantics": {"known_at_applied": False}, "series": [row]}}
    assert _project_market_context(original, full_result_ref="unused") == original


@pytest.mark.parametrize("schema_version", [1, 2])
def test_saved_generation_market_view_uses_exact_full_payload_reference(tmp_path, schema_version):
    from baibai_engine.machine_analysis.generation.contracts import (
        GenerationSubject,
        ModelInputSlice,
    )

    runs = tmp_path / "runs"
    seed_generation(runs, now=NOW, as_of=AS_OF)
    saved = read_model_inputs("fixed-synthetic", subjects=("1234", "market"), path=runs)
    common = {"known_at_applied": False, "point_in_time_guaranteed": False}
    market = {
        "reading": {
            "read_semantics": common,
            "series": [
                {
                    "series_id": "synthetic",
                    "latest_value": 0,
                    "read_semantics": {**common, "vintage_cutoff": None},
                }
            ],
        }
    }
    additional_tickers = tuple(str(ticker) for ticker in range(2000, 2011))
    subjects = (*saved.subjects, *additional_tickers)
    models = tuple(
        model.model_copy(update={"payload": market})
        if model.subject == "market" and model.model_id == "market_context"
        else model
        for model in saved.models
    ) + tuple(
        GeneratedModel(
            model_id=model.model_id,
            subject=ticker,
            calculation_revision=model.calculation_revision,
            payload=model.payload,
        )
        for ticker in additional_tickers
        for model in saved.models
        if model.subject == "1234" and model.model_id != "company_growth"
    )
    plan = {
        subject: GenerationSubject(
            scope="market" if subject == "market" else "stock",
            model_ids=tuple(model.model_id for model in models if model.subject == subject),
        )
        for subject in subjects
    }
    saved = ModelInputSlice.model_validate(
        {
            **saved.model_dump(),
            "subjects": subjects,
            "models": models,
            "schema_version": schema_version,
            "subject_plan": plan if schema_version == 2 else None,
        }
    )
    before = saved.model_dump_json()
    visits = 0

    class CountedModels(tuple):
        def __iter__(self):
            nonlocal visits
            for row in super().__iter__():
                visits += 1
                yield row

    view = project_generated_inputs(
        saved.model_copy(update={"models": CountedModels(saved.models)})
    )
    assert visits == len(saved.models)
    assert set(view["securities"]) == {"1234", *additional_tickers}
    projected = (
        view["market_context"]
        if schema_version == 1
        else view["shared_subjects"]["market"]["models"]["market_context"]
    )
    index = next(i for i, m in enumerate(saved.models) if m.subject == "market")
    assert projected["full_result_ref"] == f"/inputs/generation/models/{index}/payload"
    assert projected["reading"]["series"][0]["read_semantics"] == {"vintage_cutoff": None}
    assert saved.models[index].payload == market
    assert saved.model_dump_json() == before


def test_old_full_market_workspace_requires_explicit_display_repair_and_keeps_authored_work(
    tmp_path,
):
    from baibai_engine.investment_judgment.workflow.workspace.files import (
        ResearchWorkspaceConflictError,
    )

    runs = tmp_path / "runs"
    original = seed_generation(runs, now=NOW, as_of=AS_OF)
    common = {"known_at_applied": False, "point_in_time_guaranteed": False}
    market = {
        "reading": {
            "read_semantics": common,
            "series": [
                {
                    "series_id": "synthetic",
                    "latest_value": 0,
                    "read_semantics": {**common, "vintage_cutoff": None},
                }
            ],
        }
    }
    generation = original.model_copy(
        update={
            "generation_id": "display-repair-synthetic",
            "models": tuple(
                model.model_copy(update={"payload": market}) if model.subject == "market" else model
                for model in original.models
            ),
        }
    )
    publish_generation(generation, path=runs)
    draft = GeneratedResearchSelectionDraft(
        schema_version=2,
        request=ResearchRequest(text="調査", scope="specified_stocks", requested_tickers=("1234",)),
        research_as_of=AS_OF,
        input_known_at=NOW,
        generation_id=generation.generation_id,
        selection_summary="固定モデルの表示だけを更新",
        targets=(selected_target(),),
    )
    workspace = tmp_path / "workspace"
    db = tmp_path / "app.sqlite"
    prepared = prepare_selected_workspace(
        draft=draft, db_path=db, workspace=workspace, runs_path=runs, now=NOW
    )
    before = OperationService(db).get(prepared.operation_id).payload.model_dump_json()
    inputs = workspace / "domain-inputs.yaml"
    old_view = yaml.safe_load(inputs.read_text())
    old_view["market_context"] = market
    inputs.write_text(yaml.safe_dump(old_view, allow_unicode=True))
    authored = workspace / "authored-review.yaml"
    authored.write_text("author: keep this analysis\n")
    with pytest.raises(ResearchWorkspaceConflictError, match="generated input drift"):
        resume_selected_workspace(
            operation_id=prepared.operation_id, db_path=db, workspace=workspace, now=NOW
        )
    repaired = resume_selected_workspace(
        operation_id=prepared.operation_id, db_path=db, workspace=workspace, now=NOW, force=True
    )
    assert repaired.selection_sha256 == prepared.selection_sha256
    assert OperationService(db).get(prepared.operation_id).payload.model_dump_json() == before
    assert authored.read_text() == "author: keep this analysis\n"
    assert (
        "read_semantics_inheritance"
        in yaml.safe_load(inputs.read_text())["market_context"]["reading"]
    )


@pytest.mark.parametrize("schema_version", [1, 2])
@pytest.mark.parametrize("shared_input", [False, True])
def test_native_descriptor_is_compact_in_l3_and_exact_reference_survives_resume(
    tmp_path, schema_version, shared_input
):
    import hashlib
    import json

    from baibai_engine.machine_analysis.generation.contracts import GenerationSubject, InputSnapshot
    from baibai_engine.primitives.json import canonical_json

    runs = tmp_path / "runs"
    original = seed_generation(runs, now=NOW, as_of=AS_OF)
    days = [(date(2020, 1, 1) + timedelta(days=index)).isoformat() for index in range(2201)]
    descriptor = {
        "head_sha256": "b" * 64,
        "scopes": {
            day: {
                "adopted": day,
                "confirmed_at": NOW.isoformat(),
                "changed_at": NOW.isoformat(),
                "last_attempt_at": NOW.isoformat(),
                "failure": None,
                "held": None,
            }
            for day in days
        },
        "receipts": {day: {"pack": "c" * 64, "fingerprint": "d" * 64} for day in days},
        "receipt_status": {day: {"status": "ok", "incomplete": 0} for day in days},
        "summary": {
            "retained_source_days": {"start": days[0], "end": days[-1]},
            "normal_empty_days": 2201,
            "unavailable_days": 0,
            "partial_days": 0,
            "failed_days": 0,
            "held_days": 0,
            "unresolved_ranges": [],
            "additional_unresolved_ranges": 0,
        },
    }
    assert len(canonical_json(descriptor)) > 800_000
    if shared_input:
        from tests.helpers.r2_store import MemoryR2Store

        from baibai_engine.machine_analysis.generation.financial_inputs import (
            read_financial_input,
            retain_financial_input,
        )

        store = MemoryR2Store()
        original_descriptor = descriptor
        descriptor = retain_financial_input(store, {**descriptor, "as_of": AS_OF.isoformat()})
        assert len(canonical_json(descriptor)) < 1000
        assert (
            read_financial_input(store, descriptor, days=(date.fromisoformat(days[0]),))["scopes"][
                days[0]
            ]
            == original_descriptor["scopes"][days[0]]
        )
    financial = InputSnapshot(
        kind="native_l1",
        reference="fixed-financial",
        sha256=hashlib.sha256(canonical_json(descriptor).encode()).hexdigest(),
        descriptor=descriptor,
    )
    plan = {
        subject: GenerationSubject(
            scope="market" if subject == "market" else "stock",
            model_ids=tuple(
                model.model_id for model in original.models if model.subject == subject
            ),
        )
        for subject in ("1234", "market")
    }
    generation = original.model_copy(
        update={
            "generation_id": "native-input-reference",
            "inputs": {**original.inputs, "financial": financial},
            "schema_version": schema_version,
            "subject_plan": plan if schema_version == 2 else None,
        }
    )
    publish_generation(generation, path=runs)
    draft = GeneratedResearchSelectionDraft(
        schema_version=2,
        request=ResearchRequest(
            text="調査する", scope="specified_stocks", requested_tickers=("1234",)
        ),
        research_as_of=AS_OF,
        input_known_at=NOW,
        generation_id=generation.generation_id,
        selection_summary="固定入力を確認",
        targets=(selected_target(),),
    )
    workspace, app = tmp_path / "workspace", tmp_path / "app"
    prepared = prepare_selected_workspace(
        draft=draft, db_path=app, workspace=workspace, runs_path=runs, now=NOW
    )
    saved = selection_binding(OperationService(app).get(prepared.operation_id).payload)
    digest = selection_sha256(saved)
    if shared_input:
        import sqlite3

        with closing(sqlite3.connect(app)) as connection:
            stored_payload = connection.execute("SELECT payload FROM operation_session").fetchone()[
                0
            ]
        assert '"scopes"' not in stored_payload
        assert '"receipts"' not in stored_payload
        # Resume needs saved models and identity only, not the retained input tree.
        store.values.clear()
    projection = project_research_inputs(saved)
    entry = projection["analysis_source"]["inputs"]["financial"]
    assert "descriptor" not in entry
    assert entry["summary"]["normal_empty_days"] == 2201
    assert len(json.dumps(projection["analysis_source"])) < 3000
    exact = saved.model_dump(mode="json")
    for part in entry["full_result_ref"].strip("/").split("/"):
        exact = exact[part]
    assert exact == descriptor
    assert hashlib.sha256(canonical_json(exact).encode()).hexdigest() == entry["sha256"]
    runs.unlink()
    resumed = resume_selected_workspace(
        operation_id=prepared.operation_id, db_path=app, workspace=workspace, now=NOW
    )
    assert resumed.selection_sha256 == digest
    rebound = selection_binding(OperationService(app).get(prepared.operation_id).payload)
    assert rebound.inputs.generation.inputs["financial"].descriptor == descriptor
    assert yaml.safe_load((workspace / "domain-inputs.yaml").read_text()) == projection


def test_market_display_keeps_retained_tradingview_evidence():
    from baibai_engine.investment_judgment.workflow.generated_inputs import _project_market_context

    source = {
        "reading": None,
        "tradingview_market": {
            "coverage": "partial",
            "quotes": [
                {
                    "symbol": "OSE:SYNTH",
                    "received_at": "2026-01-05T04:00:00+00:00",
                    "last_trade_at": None,
                    "delay_seconds": 900,
                }
            ],
        },
    }
    projected = _project_market_context(
        source, full_result_ref="/inputs/generation/models/0/payload"
    )
    assert projected["tradingview_market"] == source["tradingview_market"]
    assert projected is not source
