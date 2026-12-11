"""保存済みの市場Readingの前年比不足を、指定銘柄の調査でも見失わない。"""

from datetime import UTC, date, datetime
from hashlib import sha256

from tests.helpers.indicator_store import observations, store_reader
from tests.helpers.model_generation import publish_generation

from baibai_engine.investment_judgment.workflow.selection import ResearchRequest
from baibai_engine.investment_judgment.workflow.selection_query import (
    load_generated_selection_context,
)
from baibai_engine.machine_analysis.generation.contracts import (
    GeneratedModel,
    GenerationSubject,
    InputSnapshot,
    ModelGeneration,
)
from baibai_engine.machine_analysis.generation.query import read_generation
from baibai_engine.machine_analysis.generation.runners.reading_rules import (
    DEFAULT_RULES_PATH,
    load_reading_rules,
)
from baibai_engine.machine_analysis.models.market_context.reading.compute import compute_reading
from baibai_engine.machine_analysis.models.market_context.reading.models import snapshot_payload
from baibai_engine.machine_analysis.observations.economic_indicators.definitions import (
    load_definitions,
)
from baibai_engine.primitives.json import canonical_json

ASOF = date(2026, 11, 16)
NOW = datetime(2026, 11, 17, tzinfo=UTC)


def test_named_company_reads_current_yoy_availability_note(tmp_path):
    definition = load_definitions().by_id()["us.cpi.headline"]
    reading = snapshot_payload(
        compute_reading(
            series=(definition,),
            reader=store_reader(
                observations(definition, [(date(2025, 9, 1), 100.0), (date(2026, 10, 1), 110.0)])
            ),
            rules=load_reading_rules(DEFAULT_RULES_PATH),
            rules_revision="test",
            asof=ASOF,
        )
    )
    assert reading["series"][0]["notes"]
    descriptor = {"format": "economic-input-v2", "selection_sha256": "a" * 64}
    digest = sha256(canonical_json(descriptor).encode()).hexdigest()
    generation = ModelGeneration(
        schema_version=2,
        generation_id="current-reading",
        as_of=ASOF,
        evaluation_time=NOW,
        inputs={
            "economic": InputSnapshot(
                kind="native_l1",
                reference="economic-" + digest,
                sha256=digest,
                descriptor=descriptor,
            )
        },
        subject_plan={
            "1234": GenerationSubject(scope="stock", model_ids=()),
            "market": GenerationSubject(scope="market", model_ids=("market_context",)),
        },
        models=(
            GeneratedModel(
                model_id="market_context",
                subject="market",
                calculation_revision="shared-market-context-v18-yoy-availability-note",
                payload={"reading": reading},
            ),
        ),
    )
    runs = tmp_path / "runs.sqlite"
    publish_generation(generation, path=runs)
    before = runs.read_bytes()
    assert read_generation(generation.generation_id, path=runs) == generation
    assert not publish_generation(generation, path=runs)
    result = load_generated_selection_context(
        request=ResearchRequest(
            text="直近の前年比の不足を調べる", scope="specified_stocks", requested_tickers=("1234",)
        ),
        generation_id=generation.generation_id,
        screening_selection_id=None,
        research_as_of=ASOF,
        known_at=NOW,
        runs_path=runs,
        db_path=tmp_path / "app",
    )
    projected = result["model_inputs"]["shared_subjects"]["market"]["models"]["market_context"][
        "reading"
    ]
    assert projected["series"][0]["notes"] == reading["series"][0]["notes"]
    assert runs.read_bytes() == before
    assert not (tmp_path / "app").exists()
