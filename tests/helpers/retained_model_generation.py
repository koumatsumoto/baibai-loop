"""個社モデルの読取テスト用に生成世代と現行索引を固定する。"""

import sqlite3
from contextlib import closing
from datetime import timedelta

from baibai_engine.machine_analysis.generation.contracts import (
    GeneratedModel,
    InputSnapshot,
    ModelGeneration,
)
from baibai_engine.machine_analysis.generation.runners.external_assessment import (
    generate_external_assessment,
)
from baibai_engine.machine_analysis.models.company_growth.models import (
    COHORT_COMPARISON_REVISION,
    CompanyGrowth,
)
from baibai_engine.machine_analysis.observations.external_assessments.history import (
    ObservationHistory,
)
from baibai_engine.machine_analysis.screening.selection_store import ScreeningSelectionStore
from tests.helpers.model_generation import (
    fixture_plan,
    indexed_fixture_selection,
    publish_generation,
)


def seed_generation(path, *, now, as_of, with_price_path=False):
    evaluated_at = now - timedelta(minutes=1)
    external = generate_external_assessment(
        ObservationHistory(ticker="1234", cutoff=evaluated_at), evaluated_at=evaluated_at
    )
    payloads = {
        "company_financials": {"earnings_price": {"earnings_yield": 0.12}, "financial": None},
        "technical_analysis": {"price_momentum": {"value": None, "reason": "missing_endpoint"}},
        "company_growth": CompanyGrowth(
            calculation_method=COHORT_COMPARISON_REVISION,
            ticker="1234",
            status="unavailable",
            requested_start=None,
            requested_end=as_of,
        ).model_dump(mode="json"),
        "external_assessment": external.model_dump(mode="json"),
        "market_context": {"price": {"avg_turnover_20d_oku": 1.25}},
    }
    if with_price_path:
        payloads["technical_analysis"]["price_path"] = {
            "calculation_revision": "synthetic-price-path",
            "annotation": {"status": "matched", "matched_refs": ["G60"]},
        }
        payloads["market_context"]["price_path_relative"] = {"comparisons": {}}
    models = [
        GeneratedModel(
            model_id=name,
            subject="1234",
            calculation_revision=external.method_version
            if name == "external_assessment"
            else "synthetic-v1",
            payload=payload,
        )
        for name, payload in payloads.items()
    ]
    models.append(
        GeneratedModel(
            model_id="market_context",
            subject="market",
            calculation_revision="synthetic-v1",
            payload={"reading": {"rates": 0.02}},
        )
    )
    generation = ModelGeneration(
        schema_version=2,
        subject_plan=fixture_plan(models),
        generation_id="fixed-synthetic",
        as_of=as_of,
        evaluation_time=evaluated_at,
        inputs={
            "market": InputSnapshot(kind="lake_release", reference="synthetic", sha256="a" * 64)
        },
        models=tuple(models),
    )
    publish_generation(generation, path=path)
    identity, selection = indexed_fixture_selection(generation, ("1234",))
    ScreeningSelectionStore(path).publish(identity, selection)
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(
            "UPDATE screening_selection SET published_at=?",
            ((now - timedelta(seconds=30)).isoformat(),),
        )
    return generation
