"""個社から関連する業種の資料だけを、選択した世代で参照する。"""

from copy import deepcopy

from tests.engine.investment_judgment.workflow.test_financial_input_review_context import (
    financial_generation,
)
from tests.helpers.discovery_source_examples import BASIS, SUBJECT
from tests.helpers.model_generation import publish_generation

from baibai_engine.investment_judgment.workflow.selection import ResearchRequest
from baibai_engine.investment_judgment.workflow.selection_query import (
    load_generated_selection_context,
)
from baibai_engine.machine_analysis.generation.contracts import GeneratedModel, GenerationSubject


def test_named_detail_preserves_related_sector_and_its_basis(tmp_path):
    path, app = tmp_path / "runs", tmp_path / "app"
    original = financial_generation(path)
    plan = deepcopy(original.subject_plan)
    plan["1234"] = plan["1234"].model_copy(
        update={"related_subjects": (SUBJECT,), "related_subject_basis": {SUBJECT: BASIS}}
    )
    plan[SUBJECT] = GenerationSubject(scope="sector", model_ids=("industry_trends",))
    shared = GeneratedModel(
        model_id="industry_trends",
        subject=SUBJECT,
        calculation_revision="synthetic-v1",
        payload={"coverage": "partial", "observations": []},
    )
    fixed = original.model_copy(
        update={
            "generation_id": "related-context-fixed",
            "subject_plan": plan,
            "models": (*original.models, shared),
        }
    )
    publish_generation(fixed, path=path)
    before = path.read_bytes()
    detail = load_generated_selection_context(
        request=ResearchRequest(
            text="関連業種を照合", scope="specified_stocks", requested_tickers=("1234",)
        ),
        generation_id=fixed.generation_id,
        screening_selection_id=None,
        research_as_of=fixed.as_of,
        known_at=fixed.evaluation_time,
        runs_path=path,
        db_path=app,
    )
    inputs = detail["model_inputs"]
    assert set(inputs["securities"]) == {"1234"}
    assert inputs["analysis_source"]["subject_plan"]["1234"]["related_subject_basis"] == {
        SUBJECT: BASIS
    }
    assert inputs["shared_subjects"][SUBJECT]["models"] == {"industry_trends": shared.payload}
    assert path.read_bytes() == before
    assert not app.exists()
