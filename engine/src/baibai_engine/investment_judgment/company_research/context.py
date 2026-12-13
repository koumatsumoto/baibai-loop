"""銘柄を再調査するための部分調査と、その発見表示。"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from baibai_engine.investment_judgment.company_research.contracts import (
    HypothesisCheck,
    Source,
)
from baibai_engine.investment_judgment.company_research.document import ResearchRecord


class _Context(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class NotFound(_Context):
    status: Literal["not_found"] = "not_found"


class Unreadable(_Context):
    status: Literal["unreadable"] = "unreadable"
    record_id: str | None
    reason: str = Field(min_length=1)


class AvailableResearch(_Context):
    status: Literal["available"] = "available"
    role: Literal["unreviewed_research"] = "unreviewed_research"
    record: ResearchRecord


class CompanyContext(_Context):
    research: Annotated[AvailableResearch | NotFound | Unreadable, Field(discriminator="status")]


def company_context_brief(context: CompanyContext) -> dict[str, object]:
    """有限の発見表示。直近資料日を全根拠の再確認済みとせず、全文はexact refで読む。"""
    research = context.research
    if isinstance(research, AvailableResearch):
        record = research.record
        document = record.document
        research_brief: dict[str, object] = {
            "status": research.status,
            "role": research.role,
            "reference": record.reference.model_dump(mode="json"),
            "as_of": document.as_of.isoformat(),
            "recorded_at": record.recorded_at.isoformat(),
            "investigated_scope": _excerpt(document.investigated_scope, 400),
            **_questions_brief(document.unresolved_questions),
            **_hypotheses_brief(document.hypotheses, document.sources),
            # Retained old sources must not hide newly added evidence on revisit.
            "source_dates": sorted({item.as_of.isoformat() for item in document.sources})[-3:],
            "display": "brief_only; use exact reference for all evidence and counterarguments",
        }
        # 発見表示は一件に絞り、価値仮説がまだなければ出典のある事業理解を示す。
        for field, note in (
            ("value_capture_hypothesis", document.value_capture_hypothesis),
            ("business_understanding", document.business_understanding),
        ):
            if note is None:
                continue
            research_brief[field] = {
                "text": note.text[:400],
                "text_truncated": len(note.text) > 400,
                **_source_brief(note.source_ids, document.sources),
            }
            break
        return {"research": research_brief}
    return {"research": _absence_brief(research)}


def _excerpt(text: str, limit: int) -> str:
    # 金額や末尾の限定で切れた抜粋を、完結した記述と誤認させない。
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _questions_brief(questions: tuple[str, ...]) -> dict[str, object]:
    return {
        "unresolved_questions": [_excerpt(text, 240) for text in questions[:3]],
        **({"unresolved_questions_omitted": len(questions) - 3} if len(questions) > 3 else {}),
    }


def _hypotheses_brief(
    hypotheses: tuple[HypothesisCheck, ...], sources: tuple[Source, ...]
) -> dict[str, object]:
    # 各結果の最初の例を含め、残枠は原順序で埋める。重要度や独立票の順位ではない。
    first_by_result: dict[str, int] = {}
    for index, item in enumerate(hypotheses):
        first_by_result.setdefault(item.result, index)
    selected = set(first_by_result.values())
    for index in range(len(hypotheses)):
        if len(selected) >= 3:
            break
        selected.add(index)
    result: dict[str, object] = {
        "hypotheses": [
            {
                "statement": item.statement[:240],
                "statement_truncated": len(item.statement) > 240,
                "result": item.result,
                "reason": item.reason[:240],
                "reason_truncated": len(item.reason) > 240,
                **_source_brief(item.source_ids, sources),
            }
            for index, item in enumerate(hypotheses)
            if index in selected
        ]
    }
    omitted = tuple(item for index, item in enumerate(hypotheses) if index not in selected)
    if omitted:
        # 表示した例だけを全体の結論にせず、残る論点は同じexactへ戻る。
        result.update(
            hypotheses_omitted=len(omitted),
            omitted_hypothesis_results=sorted({item.result for item in omitted}),
        )
    return result


def _source_brief(source_ids: tuple[str, ...], sources: tuple[Source, ...]) -> dict[str, object]:
    # 同じ出典の再引用で表示枠を埋めない。同じURLでも別IDの資料日・取得時刻は残す。
    source_ids = tuple(dict.fromkeys(source_ids))
    by_id = {source.source_id: source for source in sources}
    return {
        "sources": [
            {
                "source_id": source_id,
                "source_tier": by_id[source_id].source_tier,
                **_same_external_ref_brief(by_id[source_id], sources),
                "as_of": by_id[source_id].as_of.isoformat(),
                "retrieved_at": by_id[source_id].retrieved_at.isoformat(),
            }
            for source_id in source_ids[:3]
        ],
        "sources_omitted": max(0, len(source_ids) - 3),
    }


def _same_external_ref_brief(source: Source, sources: tuple[Source, ...]) -> dict[str, object]:
    if source.ref is None:
        return {}
    matching = [
        item.source_id
        for item in sources
        if item.source_id != source.source_id and item.ref == source.ref
    ]
    return (
        {
            "same_external_ref_source_ids": matching[:3],
            "same_external_ref_sources_omitted": max(0, len(matching) - 3),
        }
        if matching
        else {}
    )


def _absence_brief(value: NotFound | Unreadable) -> dict[str, object]:
    if isinstance(value, Unreadable):
        return {
            "status": value.status,
            "record_id": value.record_id,
            "reason": value.reason[:400],
            "display": "reason_excerpt; exact read reports the full error",
        }
    return value.model_dump(mode="json")
