"""市場の窓・絶対/相対騰落・売買代金を、指定した世代の比較銘柄から読む。"""

from datetime import UTC, datetime

import pytest
from tests.engine.machine_analysis.screening.test_activity_context import (
    ACTIVITY,
    FIELD,
    INCOMPLETE_ACTIVITY,
)
from tests.engine.machine_analysis.screening.test_technical_strategy import _strategy_models
from tests.helpers.model_generation import publish_generation
from tests.helpers.technical_discovery import _metadata

from baibai_engine.investment_judgment.workflow.selection import (
    ResearchRequest,
)
from baibai_engine.investment_judgment.workflow.selection_query import (
    load_generated_selection_context,
)
from baibai_engine.machine_analysis.generation.contracts import GenerationSubject, ModelGeneration
from baibai_engine.machine_analysis.screening.discovery_contract import discovery_publication_id
from baibai_engine.machine_analysis.screening.discovery_index import read_discovery_index
from baibai_engine.machine_analysis.screening.policies.discovery import (
    evaluate_discovery_rows,
    project_discovery_row,
)
from baibai_engine.machine_analysis.screening.selection_store import ScreeningSelectionStore


@pytest.mark.parametrize("source_kind", ["index", "generation"])
def test_detached_market_evidence_keeps_same_source_for_generation_and_index_reads(
    tmp_path, source_kind
):
    runs, app = tmp_path / "runs", tmp_path / "app"
    generation_only = source_kind == "generation"
    models = _strategy_models()
    activity = ACTIVITY if generation_only else INCOMPLETE_ACTIVITY
    models[1].payload["price"].update(
        {
            "close": 110.0,
            "resolved_date": "2026-11-13",
            "price_basis": "price_adjusted_close",
            FIELD: dict(activity),
        }
    )
    meta = _metadata().model_copy(
        update={
            "subject_plan": {
                "1234": GenerationSubject(
                    scope="stock", model_ids=tuple(m.model_id for m in models)
                )
            }
        }
    )
    publish_generation(ModelGeneration(**meta.model_dump(), models=models), path=runs)
    identity = discovery_publication_id(meta.generation_id)
    observed = project_discovery_row("1234", models=models, metadata=meta)
    if generation_only:
        now = datetime.now(UTC)
    else:
        source = evaluate_discovery_rows(meta, tickers=("1234",), rows={"1234": observed})
        ScreeningSelectionStore(runs).publish(identity, source)
        now = read_discovery_index(path=runs, selection_id=identity).published_at
    request = ResearchRequest(text="市場下落時の株価と売買代金の被覆を比較", scope="discover_new")
    context = dict(
        request=request,
        generation_id=meta.generation_id,
        screening_selection_id=identity,
        research_as_of=meta.as_of,
        known_at=now,
        runs_path=runs,
        db_path=app,
    )
    if generation_only:
        evidence = load_generated_selection_context(
            **(
                context
                | {
                    "request": ResearchRequest(
                        text="価格モデル本体を読む",
                        scope="specified_stocks",
                        requested_tickers=("1234",),
                    ),
                    "screening_selection_id": None,
                }
            )
        )
    else:
        evidence = load_generated_selection_context(**context, comparison_tickers=("1234",))
        assert evidence["discovery"]["rows"] == [observed]
        assert observed["technical_state"] == "matched"
        assert observed["price_ready"] is True
        assert observed["expected_price_date"] == observed["price_date"] == "2026-11-13"
    expected = {m.model_id: m.payload for m in models}
    actual = evidence["model_inputs"]["securities"]["1234"]["models"]
    assert actual == expected
    assert evidence["input_known_at"] == now.isoformat()
    assert (
        actual["technical_analysis"]["price_path"]["observations"]["R20"]["window_end_date"]
        == "2026-11-13"
    )
    conditions = actual["market_context"]["relative"]["market_conditioned_60d"]
    assert conditions["window_start_date"] == "2026-08-14"
    assert conditions["benchmarks"]["1321"]["down"]["own_mean_return"] > 0
    assert conditions["benchmarks"]["1306"]["down"]["own_mean_return"] < 0
    assert conditions["benchmarks"]["1321"]["down"]["days"] == 25

    average = actual["technical_analysis"]["moving_averages"]["sma_75bar"]
    assert (
        average["value"],
        average["window_bars"],
        average["window_start_date"],
        average["window_end_date"],
    ) == (105.0, 75, "2026-07-28", "2026-11-13")
    turnover = actual["market_context"]["price"][FIELD]
    assert turnover == activity
    amounts = (400_000, 20, 100_000) if generation_only else (0, 9, None)
    assert (
        turnover["current_yen"],
        turnover["prior_valid_days"],
        turnover["prior_mean_yen"],
    ) == amounts
    assert turnover["basis"] == "traded_value_yen_not_share_volume"
    assert (turnover["current_date"], turnover["prior_end_date"]) == (
        average["window_end_date"],
        "2026-11-12",
    )
    assert not app.exists()
