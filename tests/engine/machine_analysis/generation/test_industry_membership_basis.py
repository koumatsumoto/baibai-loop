"""固定した業界の関連理由。曝露の計算や候補政策へ昇格させない。"""

import sqlite3
from pathlib import Path

import pytest
from pydantic import ValidationError
from tests.engine.machine_analysis.generation.test_generation_assembly import AS_OF, NOW, generate
from tests.helpers.model_generation import publish_generation
from tests.helpers.trends import generation_inputs

from baibai_engine.investment_judgment.workflow.generated_inputs import project_generated_inputs
from baibai_engine.machine_analysis.generation.contracts import GeneratedModel, GenerationSubject
from baibai_engine.machine_analysis.generation.query import read_research_model_inputs
from baibai_engine.machine_analysis.generation.runners import trend_inputs
from baibai_engine.machine_analysis.generation.runners.trend_inputs import TrendGenerationInputs
from baibai_engine.machine_analysis.observations.trends.inputs import TrendCoverage


def read_plans(monkeypatch, plans):
    monkeypatch.setattr(trend_inputs, "connect_read_only", lambda _: sqlite3.connect(":memory:"))
    monkeypatch.setattr(
        trend_inputs,
        "read_trend_source",
        lambda *args, **kwargs: ((), TrendCoverage(state="not_collected")),
    )
    return trend_inputs.read_trend_inputs(
        Path("unused.sqlite"),
        release_id="synthetic",
        release_sha256="a" * 64,
        cutoff=NOW,
        as_of=AS_OF,
        industries=plans,
    )


@pytest.mark.parametrize("basis", [None, "", "A group business; not whole-company exposure"])
def test_reader_preserves_recorded_basis_without_a_required_explanation(monkeypatch, basis):
    plan = trend_inputs.DEFAULT_INDUSTRIES[0].model_copy(update={"membership_basis": basis})
    fixed = read_plans(monkeypatch, (plan,))
    assert fixed.industry_links == ((plan.definition.scope_id, plan.related_tickers),)
    expected = None if basis is None else {plan.definition.scope_id: basis}
    assert fixed.industry_membership_basis == expected
    assert ("industry_membership_basis" in fixed.model_dump()) == (basis is not None)


def test_old_subject_and_trend_input_roundtrip_without_new_fields():
    old_subject = (
        '{"scope":"stock","model_ids":["company_financials"],'
        '"related_subjects":["industry:synthetic"]}'
    )
    restored = GenerationSubject.model_validate_json(old_subject)
    assert restored.related_subject_basis is None
    assert restored.model_dump_json() == old_subject
    old_inputs = generation_inputs().model_dump_json()
    assert '"industry_membership_basis"' not in old_inputs
    assert TrendGenerationInputs.model_validate_json(old_inputs).model_dump_json() == old_inputs


@pytest.mark.parametrize("basis", [None, "fixed original reason"])
def test_saved_generation_reaches_l3_without_using_current_defaults(tmp_path, monkeypatch, basis):
    plan = trend_inputs.DEFAULT_INDUSTRIES[0].model_copy(
        update={"related_tickers": ("1001",), "membership_basis": basis}
    )
    related = f"industry:{plan.definition.scope_id}"
    current = generate()
    shared = GeneratedModel(
        model_id="industry_trends",
        subject=related,
        calculation_revision="synthetic-archive",
        payload={"coverage": {"state": "not_collected"}, "observations": []},
    )
    recorded = current.model_copy(
        update={
            "subject_plan": {
                **current.subject_plan,
                "1001": current.subject_plan["1001"].model_copy(
                    update={
                        "related_subjects": (related,),
                        "related_subject_basis": None if basis is None else {related: basis},
                    }
                ),
                related: GenerationSubject(scope="sector", model_ids=("industry_trends",)),
            },
            "models": (*current.models, shared),
        }
    )
    path = tmp_path / "runs.sqlite"
    publish_generation(recorded, path=path)
    monkeypatch.setattr(
        trend_inputs,
        "read_trend_inputs",
        lambda *_args, **_kwargs: pytest.fail("saved context must not rebuild trend inputs"),
    )
    saved = read_research_model_inputs(recorded.generation_id, targets=("1001", "1002"), path=path)
    before = saved.model_dump_json()
    projection = project_generated_inputs(saved)
    subject_plan = projection["analysis_source"]["subject_plan"]
    assert projection["shared_subjects"][related]["models"] == {"industry_trends": shared.payload}
    assert subject_plan["1001"]["related_subjects"] == [related]
    if basis is None:
        assert "related_subject_basis" not in subject_plan["1001"]
    else:
        assert subject_plan["1001"]["related_subject_basis"] == {related: basis}
    assert "related_subject_basis" not in subject_plan["1002"]
    assert saved.model_dump_json() == before
    path.unlink()
    assert project_generated_inputs(saved) == projection


def test_optional_metadata_cannot_create_an_unrelated_subject():
    with pytest.raises(ValidationError, match="basis must refer to a related subject"):
        GenerationSubject(
            scope="stock", model_ids=(), related_subject_basis={"industry:unrelated": "reason"}
        )
    with pytest.raises(ValidationError, match="basis must refer to a linked industry scope"):
        TrendGenerationInputs.model_validate(
            generation_inputs().model_dump()
            | {"industry_membership_basis": {"unrelated": "reason"}}
        )
