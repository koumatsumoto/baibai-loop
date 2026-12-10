"""資本異動後に株数が確定しない理由を、固定世代の個社明細で読める。"""

from tests.engine.machine_analysis.screening.test_capital_action_input_review import (
    REASON,
    native_generation,
)
from tests.helpers.model_generation import publish_generation

from baibai_engine.investment_judgment.workflow.selection import ResearchRequest
from baibai_engine.investment_judgment.workflow.selection_query import (
    load_generated_selection_context,
)


def test_named_generation_keeps_capital_action_without_inventing_market_cap(tmp_path):
    path, app = tmp_path / "runs", tmp_path / "app"
    fixed = native_generation(completed_action=True)
    publish_generation(fixed, path=path)
    before = path.read_bytes()
    detail = load_generated_selection_context(
        request=ResearchRequest(
            text="資本観測を照合", scope="specified_stocks", requested_tickers=("1001",)
        ),
        generation_id=fixed.generation_id,
        screening_selection_id=None,
        research_as_of=fixed.as_of,
        known_at=fixed.evaluation_time,
        runs_path=path,
        db_path=app,
    )
    cf = detail["model_inputs"]["securities"]["1001"]["models"]["company_financials"]
    assert cf["earnings_price"]["unavailable_reason"] == REASON
    assert cf["earnings_price"]["market_cap_yen"] is None
    assert cf["capital_action_evidence"][0]["issued_shares"] == 130
    assert cf["generation_model_ref"] == {
        "generation_id": fixed.generation_id,
        "subject": "1001",
        "model_id": "company_financials",
    }
    assert path.read_bytes() == before
    assert not app.exists()
