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


def test_nonselected_and_capacity_outside_detail_reads_original_policy_and_full_models(tmp_path):
    path = tmp_path / "runs"
    fixed, _, now = seed_archived_context(path)

    context = load_generated_selection_context(
        **archived_context_args(path, now), comparison_tickers=("2345", "6789")
    )
    records = {row["ticker"]: row for row in context["screening"]["comparison_rows"]}
    assert records["2345"]["financial_gate"]["state"] == "not_selected"
    assert records["6789"]["financial_gate"]["state"] == "input_unresolved"
    growth = next(
        model.payload
        for model in fixed.models
        if model.subject == "2345" and model.model_id == "company_growth"
    )
    assert context["model_inputs"]["securities"]["2345"]["models"]["company_growth"] == growth
    assert context["generation_id"] == fixed.generation_id


@pytest.mark.parametrize(
    ("target", "state"), [("3456", "input_unresolved"), ("5678", "research_candidate")]
)
def test_named_comparison_reads_its_published_financial_state(tmp_path, target, state):
    path = tmp_path / "runs"
    _, _, now = seed_archived_context(path)
    before = path.read_bytes()
    context = load_generated_selection_context(
        **archived_context_args(path, now), comparison_tickers=(target,)
    )
    (row,) = context["screening"]["comparison_rows"]
    assert (row["ticker"], row["financial_gate"]["state"]) == (target, state)
    assert set(context["model_inputs"]["securities"]) == {target}
    assert path.read_bytes() == before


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
    assert result["generation_id"] == fixed.generation_id
    assert tuple(result["requested_tickers"]) == ("1234",)
    securities = result["model_inputs"]["securities"]
    assert set(securities) == {"1234", "5678", "9999"}
    assert (
        securities["5678"]["models"]["company_growth"]
        == fixed.result("company_growth", "5678").payload
    )
    if indexed:
        rows = result["discovery"]["rows"]
        assert rows == [row for row in source.result.rows if row["ticker"] in {"1234", "5678"}]
    else:
        screen = result["screening"]
        assert [r["ticker"] for r in screen["comparison_rows"]] == ["1234", "5678"]
        assert screen["not_in_saved_rows"] == screen["outside_universe"] == ["9999"]
    assert runs.read_bytes() == before
    assert not app.exists()
