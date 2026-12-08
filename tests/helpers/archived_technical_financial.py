"""合成の旧公表は順序を与えて組む。現在の市場から過去の注意順を再計算しない。"""

from datetime import timedelta

from baibai_engine.investment_judgment.workflow.selection import ResearchRequest
from baibai_engine.machine_analysis.screening.contracts import ScreeningSelection
from baibai_engine.machine_analysis.screening.policies.technical_financial import (
    TechnicalFinancialPolicy,
    TechnicalFinancialRow,
    TechnicalFinancialSelection,
)
from baibai_engine.machine_analysis.screening.selection_query import read_publication
from baibai_engine.machine_analysis.screening.selection_store import ScreeningSelectionStore
from tests.helpers.model_generation import publish_generation
from tests.helpers.technical_financial import build_generation

# 旧発行形式を読むための二つの固定例。入力の金額・評価値から順番は作らない。
SIX_STOCK_ORDER = ("4567", "5678", "6789", "3456", "1234")
FOUR_STOCK_ORDER = ("3456", "2345", "1234")


def stored_result(rows, *, order, policy=None):
    return TechnicalFinancialSelection(
        policy or TechnicalFinancialPolicy(),
        "technical-discovery-v1",
        "financial-growth-research-trial-v1",
        tuple(rows),
        order,
        {"planned_stocks": len(rows)},
    )


def stored_row(
    ticker, *, lane, technical=None, gate=None, paths=None, name=None, sector=None, related=None
):
    """合成の保存行。欠けた根拠をモデルや政策から復元しない。"""
    return TechnicalFinancialRow(
        ticker=ticker,
        name=name,
        sector=sector,
        technical={"state": "unavailable", "matched_routes": [], "routes": {}, **(technical or {})},
        financial_gate={
            "state": "input_unresolved",
            "matched_routes": [],
            "routes": {},
            "checks": {},
            **(gate or {}),
        },
        financial_paths={"matched_routes": [], "paths": [], **(paths or {})},
        screening_lane=lane,
        related_subject_context=related,
    )


def stored_publication(generation_id, rows, *, order, page_size=2, price_inputs=None):
    """当時受け取ったという明示的な入力。株別モデル評価は行わない。"""
    return ScreeningSelection(
        generation_id,
        tuple(r.ticker for r in rows),
        stored_result(rows, order=order, policy=TechnicalFinancialPolicy(page_size=page_size)),
        {} if price_inputs is None else price_inputs,
    )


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
    # Synthetic *published* facts, independent of the models returned on an explicit detail read.
    common = {
        "observation_failures": {},
        "market_relative_benchmark": "1321",
        "price_context": {"ready": True},
        "expected_price_date": "2026-11-13",
    }
    matched = {**common, "state": "matched", "matched_routes": ["trend_continuation"]}
    growth = {"state": "research_candidate"}
    excluded = {
        "state": "not_selected",
        "checks": {"positive_net_assets": {"value": -10.0, "state": "not_met"}},
    }
    rows = (
        stored_row("1234", lane="growth_research", technical=matched, gate=growth),
        stored_row("2345", lane="no_current_hypothesis", technical=matched, gate=excluded),
        stored_row(
            "3456",
            lane="input_review",
            technical=matched,
            gate={"missing_models": ["company_growth"]},
        ),
        stored_row("4567", lane="growth_research", technical=common, gate=growth),
        stored_row("5678", lane="growth_research", technical=common, gate=growth),
        stored_row(
            "6789",
            lane="input_review",
            technical=matched,
            gate={"missing_models": ["company_financials", "company_growth"]},
        ),
    )
    selected = stored_publication(fixed.generation_id, rows, order=SIX_STOCK_ORDER)
    ScreeningSelectionStore(path).publish("technical-policy", selected)
    publication = read_publication(path=path, selection_id="technical-policy")
    now = publication.published_at + timedelta(seconds=1)
    return fixed, selected, now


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
