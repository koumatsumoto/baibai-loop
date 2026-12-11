"""旧ヘッダーがあっても、現行のモデルを当時の候補に仕立て直さない。"""

from datetime import UTC, datetime, timedelta

from baibai_engine.investment_judgment.workflow.selection import ResearchRequest
from tests.helpers.model_generation import (
    indexed_fixture_selection,
    publish_generation,
    seed_retired_header,
)
from tests.helpers.technical_financial import build_generation


def seed_archived_context(path):
    fixed = build_generation().model_copy(update={"generation_id": "technical-context-fixed"})
    for model in fixed.models:
        if model.model_id == "company_growth":
            for period in model.payload["periods"]:
                for observation in period["observations"]:
                    if observation["measurement"] == "reported":
                        for metric in (
                            "parent_profit",
                            "reported_basic_eps",
                            "operating_cash_flow",
                        ):
                            observation["metrics"].setdefault(
                                metric, {"value": None, "reason": "not_observed", "documents": []}
                            )
    publish_generation(fixed, path=path)
    clock = datetime.now(UTC)
    seed_retired_header(path, fixed.generation_id, "technical-policy", clock)
    stocks = tuple(sorted(t for t, plan in fixed.subject_plan.items() if plan.scope == "stock"))
    return fixed, indexed_fixture_selection(fixed, stocks)[1], clock + timedelta(seconds=1)


def archived_context_args(path, now):
    return dict(
        request=ResearchRequest(text="Tから深掘り", scope="discover_new"),
        generation_id=None,
        screening_selection_id="technical-policy",
        research_as_of=None,
        known_at=now,
        runs_path=path,
        db_path=path.parent / "absent-app",
    )
