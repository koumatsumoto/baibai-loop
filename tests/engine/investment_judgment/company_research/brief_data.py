"""部分調査の仮説と出典を保存するための合成データ。"""

from datetime import datetime

from baibai_engine.investment_judgment.company_research.document import ResearchDraft
from baibai_engine.investment_judgment.company_research.query import read_company_contexts
from baibai_engine.investment_judgment.company_research.store import ResearchStoreService
from baibai_engine.investment_judgment.workflow.selection import ResearchRequest
from baibai_engine.investment_judgment.workflow.selection_query import (
    load_generated_selection_context,
)

NOW = datetime.fromisoformat("2026-10-14T18:00:00+09:00")


def make_source(identity, *, day="2026-10-14", local=False):
    return {
        "source_id": identity,
        "ticker": "1234",
        "source_tier": "local_data" if local else "primary",
        **(
            {"provider": "synthetic", "dataset": "retained-external"}
            if local
            else {"ref": "https://example.test/ir"}
        ),
        "as_of": day,
        "retrieved_at": "2026-10-14T16:00:00+09:00",
        "used_for": "合成根拠。資料日・取得日は予想の対象期や更新時刻を保証しない",
    }


def make_hypothesis(statement, source_ids, *, result="unresolved"):
    return {
        "statement": statement,
        "origin": "research",
        "result": result,
        "reason": "対象期・提供元更新時刻は未確認。会社計画への独立した賛成票にはしない。",
        "source_ids": source_ids,
    }


def save_evidence_context(path, sources, hypotheses):
    ResearchStoreService(path, clock=lambda: NOW).save(
        ResearchDraft.model_validate(
            {
                "research_id": "synthetic-evidence-brief",
                "document": {
                    "ticker": "1234",
                    "as_of": "2026-10-14",
                    "investigated_scope": "出典共有と時計の違いを確認する合成研究",
                    "sources": sources,
                    "hypotheses": hypotheses,
                },
            }
        )
    )
    return read_company_contexts(path, tickers=("1234",), as_of=NOW.date(), known_at=NOW)["1234"]


def read_comparison_context(selection, *, app, runs):
    generation_id, selection_id = selection
    context = load_generated_selection_context(
        request=ResearchRequest(text="個社の調査を比較", scope="discover_new"),
        generation_id=generation_id,
        screening_selection_id=selection_id,
        research_as_of=NOW.date(),
        known_at=NOW,
        runs_path=runs,
        db_path=app,
        comparison_tickers=("1234",),
    )
    assert context["generation_id"] == generation_id
    assert context["screening_selection_id"] == selection_id
    return context
