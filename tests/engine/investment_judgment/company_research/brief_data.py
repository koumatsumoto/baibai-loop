"""企業調査・評価の両側で同じ資料と仮説を保存する合成データ。"""

from datetime import datetime

from tests.helpers.assessment_v1 import assessment_id, pair_payload, update_review_hash

from baibai_engine.investment_judgment.company_research.document import ResearchDraft
from baibai_engine.investment_judgment.company_research.query import read_company_contexts
from baibai_engine.investment_judgment.company_research.store import ResearchStoreService
from baibai_engine.investment_judgment.stock_assessment.store import AssessmentStoreService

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


def save_evidence_context(path, kind, sources, hypotheses):
    if kind == "research":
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
    else:
        document, review = pair_payload()
        document["input_snapshot"]["sources"].extend(sources)
        document["findings"]["hypotheses"] = hypotheses
        review["checked_source_ids"].extend(item["source_id"] for item in sources)
        update_review_hash(document, review)
        AssessmentStoreService(path, clock=lambda: NOW).publish_reviewed_assessment(
            assessment_id(), document, review
        )
    return read_company_contexts(path, tickers=("1234",), as_of=NOW.date(), known_at=NOW)["1234"]
