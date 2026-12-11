"""候補にない指定銘柄でも、同じ世代の観測から調べられる。"""

from datetime import UTC, datetime

from tests.helpers.model_generation import generation, indexed_fixture_selection, publish_generation

from baibai_engine.investment_judgment.workflow.selection import ResearchRequest
from baibai_engine.investment_judgment.workflow.selection_query import (
    load_generated_selection_context,
)
from baibai_engine.machine_analysis.generation.contracts import GeneratedModel
from baibai_engine.machine_analysis.screening.selection_store import ScreeningSelectionStore


def test_named_company_read_keeps_negative_profit_distinct_from_unknown_cash(tmp_path):
    runs, app = tmp_path / "runs", tmp_path / "app"
    source = generation().model_copy(
        update={
            "models": (
                GeneratedModel(
                    model_id="company_financials",
                    subject="9999",
                    calculation_revision="synthetic-financial-v1",
                    payload={
                        "financial": {"ocf_ttm": None},
                        "earnings_price": {"profit_ttm_yen": -7.0},
                    },
                ),
            ),
        }
    )
    publish_generation(source, path=runs)
    index_id, published = indexed_fixture_selection(source, ("1234",))
    ScreeningSelectionStore(runs).publish(index_id, published)
    assert published.universe_tickers == ("1234",)
    before = runs.read_bytes()
    result = load_generated_selection_context(
        request=ResearchRequest(
            text="候補外の回復仮説", scope="specified_stocks", requested_tickers=("9999",)
        ),
        generation_id=source.generation_id,
        screening_selection_id=None,
        research_as_of=source.as_of,
        known_at=datetime(2026, 10, 25, 9, tzinfo=UTC),
        runs_path=runs,
        db_path=app,
    )
    assert result["requested_tickers"] == ("9999",)
    assert not result["candidate_tickers"]
    assert result["screening_selection_id"] is None
    financial = result["model_inputs"]["securities"]["9999"]["company_financials"]
    assert financial["financial"]["ocf_ttm"] is None
    assert financial["earnings_price"]["profit_ttm_yen"] == -7.0
    assert runs.read_bytes() == before
    assert not app.exists()
