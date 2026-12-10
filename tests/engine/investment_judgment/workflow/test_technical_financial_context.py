"""指定企業と比較銘柄の保存行を、対応するモデルの世代から読む。"""

from datetime import timedelta

import pytest
from tests.helpers.archived_technical_financial import archived_context_args, seed_archived_context

from baibai_engine.investment_judgment.workflow.selection import (
    ResearchRequest,
)
from baibai_engine.investment_judgment.workflow.selection_query import (
    load_generated_selection_context,
)
from baibai_engine.machine_analysis.screening.selection_query import read_publication
from baibai_engine.machine_analysis.screening.selection_store import ScreeningSelectionStore


def test_publication_cutoff_generation_and_page_are_enforced(tmp_path):
    path = tmp_path / "runs"
    _, _, now = seed_archived_context(path)
    publication = read_publication(path=path, selection_id="technical-policy")
    with pytest.raises(ValueError, match="not yet published"):
        load_generated_selection_context(
            **archived_context_args(path, publication.published_at - timedelta(microseconds=1))
        )
    changed = archived_context_args(path, now)
    changed["generation_id"] = "another-generation"
    with pytest.raises(ValueError, match="differs"):
        load_generated_selection_context(**changed)
    with pytest.raises(ValueError, match="nonnegative"):
        load_generated_selection_context(**archived_context_args(path, now), screening_page=-1)


@pytest.mark.parametrize("indexed", [False, True])
def test_named_comparison_uses_its_publication_without_promoting_the_comparison(
    tmp_path,
    indexed,
):
    runs, app = tmp_path / "runs", tmp_path / "app"
    fixed, source, now = seed_archived_context(runs)
    selection_id = "technical-policy"
    if indexed:
        from baibai_engine.machine_analysis.screening.policies.discovery import (
            evaluate_discovery_rows,
            project_discovery_row,
        )

        stocks = source.universe_tickers
        source = evaluate_discovery_rows(
            fixed,
            tickers=stocks,
            rows={
                t: project_discovery_row(
                    t, models=tuple(m for m in fixed.models if m.subject == t), metadata=fixed
                )
                for t in stocks
            },
        )
        selection_id = f"selection-{fixed.generation_id}-opportunity-discovery-v3"
        ScreeningSelectionStore(runs).publish(selection_id, source)
        now = read_publication(path=runs, selection_id=selection_id).published_at + timedelta(
            seconds=1
        )
    before = runs.read_bytes()
    result = load_generated_selection_context(
        request=ResearchRequest(
            text="同じ世代で比較する", scope="specified_stocks", requested_tickers=("1234",)
        ),
        generation_id=fixed.generation_id,
        screening_selection_id=selection_id,
        research_as_of=fixed.as_of,
        known_at=now,
        runs_path=runs,
        db_path=app,
        comparison_tickers=("5678", "9999"),
    )
    if not indexed:
        assert result["status"] == "inputs_required"
        assert result["missing_inputs"] == [{"code": "unindexed_legacy_publication"}]
        assert runs.read_bytes() == before
        return
    assert result["generation_id"] == fixed.generation_id
    assert tuple(result["requested_tickers"]) == ("1234",)
    securities = result["model_inputs"]["securities"]
    assert set(securities) == {"1234", "5678", "9999"}
    assert (
        securities["5678"]["models"]["company_growth"]
        == fixed.result("company_growth", "5678").payload
    )
    rows = result["discovery"]["rows"]
    assert rows == [row for row in source.result.rows if row["ticker"] in {"1234", "5678"}]
    assert runs.read_bytes() == before
    assert not app.exists()
