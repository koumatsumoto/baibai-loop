"""株数確認の予備調査を同じ保存入力で読む。G・価格・採否は補わない。"""

from datetime import timedelta

import pytest
from tests.engine.machine_analysis.screening.test_financial_input_review import case
from tests.engine.machine_analysis.screening.test_unresolved_financial_input_review import (
    unresolved_case,
)
from tests.helpers.model_generation import publish_generation
from tests.helpers.technical_discovery import _metadata

from baibai_engine.investment_judgment.workflow.selection import ResearchRequest
from baibai_engine.investment_judgment.workflow.selection_query import (
    load_generated_selection_context,
)
from baibai_engine.machine_analysis.generation.contracts import (
    GeneratedModel,
    GenerationSubject,
    ModelGeneration,
)
from baibai_engine.machine_analysis.screening.discovery_contract import discovery_publication_id
from baibai_engine.machine_analysis.screening.policies.discovery import (
    evaluate_discovery_rows,
    project_discovery_row,
)
from baibai_engine.machine_analysis.screening.selection_query import read_publication
from baibai_engine.machine_analysis.screening.selection_store import ScreeningSelectionStore


def financial_generation(path, *, stale=False, unresolved=False):
    payloads = {
        "1234": case(reason="missing_capital_basis", technical=False),
        "2345": case(expansion=True, reason="missing_capital_basis", technical=False),
        "3456": case(),
        "4567": case(reason="unknown_reason", technical=False),
    }
    payloads["2345"]["company_growth"]["periods"][-1]["observations"][-1]["metrics"]["net_assets"][
        "value"
    ] = -22.0
    if stale:
        for ticker in ("1234", "2345"):
            payloads[ticker]["company_financials"]["earnings_price"].update(
                unavailable_reason="stale_price",
                price_date="2026-11-12",
                shares_ex_treasury=100.0,
                market_cap_yen=10000.0,
            )
    if unresolved:
        payloads["1234"] = unresolved_case(stale=stale)
    generated = []
    for ticker, data in payloads.items():
        data["company_growth"]["ticker"] = ticker
        for period in data["company_growth"]["periods"]:
            for observation in period["observations"]:
                if observation["measurement"] == "reported":
                    for metric in ("parent_profit", "reported_basic_eps", "operating_cash_flow"):
                        observation["metrics"].setdefault(
                            metric, {"value": None, "reason": "not_observed", "documents": []}
                        )
        generated.extend(
            GeneratedModel(
                model_id=name, subject=ticker, calculation_revision="test-v1", payload=payload
            )
            for name, payload in data.items()
        )
    metadata = _metadata().model_copy(
        update={
            "subject_plan": {
                ticker: GenerationSubject(scope="stock", model_ids=tuple(data))
                for ticker, data in payloads.items()
            }
        }
    )
    fixed = ModelGeneration(**dict(metadata), models=tuple(generated))
    publish_generation(fixed, path=path)
    return fixed


@pytest.mark.parametrize("stale", [False, True])
@pytest.mark.parametrize("unresolved", [False, True])
def test_indexed_details_preserve_price_reason_and_separate_known_negative_growth(
    tmp_path, stale, unresolved
):
    path, app = tmp_path / "runs", tmp_path / "app"
    fixed = financial_generation(path, stale=stale, unresolved=unresolved)
    assert fixed.subject_plan is not None
    rows = {
        ticker: project_discovery_row(
            ticker, models=tuple(m for m in fixed.models if m.subject == ticker), metadata=fixed
        )
        for ticker in fixed.subject_plan
    }
    identity = discovery_publication_id(fixed.generation_id)
    ScreeningSelectionStore(path).publish(
        identity, evaluate_discovery_rows(fixed, tickers=tuple(rows), rows=rows)
    )
    published = read_publication(path=path, selection_id=identity).published_at
    before = path.read_bytes()
    kwargs = dict(
        request=ResearchRequest(text="株数基準の確認", scope="discover_new"),
        generation_id=fixed.generation_id,
        screening_selection_id=identity,
        research_as_of=fixed.as_of,
        known_at=published,
        runs_path=path,
        db_path=app,
        comparison_tickers=("1234", "2345"),
    )
    with pytest.raises(ValueError, match="not yet published"):
        load_generated_selection_context(**{**kwargs, "known_at": published - timedelta(seconds=1)})
    with pytest.raises(ValueError, match="differs"):
        load_generated_selection_context(**{**kwargs, "generation_id": "different"})
    detail = load_generated_selection_context(**kwargs)
    observed = {row["ticker"]: row for row in detail["discovery"]["rows"]}
    assert set(observed) == {"1234", "2345"}
    assert observed["1234"]["financial_state"] == (
        "input_unresolved" if unresolved else "not_selected"
    )
    assert observed["2345"]["financial_state"] == "not_selected"
    assert all(row["matched_paths"]["financial"] == [] for row in observed.values())
    reason = "stale_price" if stale else "missing_capital_basis"
    assert "financial:" + reason in observed["1234"]["missing"]
    securities = detail["model_inputs"]["securities"]
    assert (
        securities["1234"]["models"]["company_financials"]["earnings_price"]["unavailable_reason"]
        == reason
    )
    growth = securities["2345"]["models"]["company_growth"]
    assert growth["periods"][-1]["observations"][-1]["metrics"]["net_assets"]["value"] == -22.0
    assert path.read_bytes() == before
    assert not app.exists()
