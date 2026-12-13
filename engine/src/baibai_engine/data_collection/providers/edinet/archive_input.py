"""Reconstruct ZIP planning evidence from one fixed list head, without market/L2 state."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from typing import Any

from baibai_engine.data_collection.providers.edinet.document_rows import (
    native_document_index,
    observed_document,
    projected_documents,
)
from baibai_engine.data_collection.providers.edinet.list_native import (
    FixedEdinetLists,
    NativeListReceipt,
)
from baibai_engine.data_collection.providers.edinet.list_projection import project_document_list


@dataclass(frozen=True, slots=True)
class ArchiveListInput:
    documents: list[dict[str, Any]]
    available_days: frozenset[date]
    failed_days: tuple[date, ...]


def read_archive_list_input(fixed: FixedEdinetLists, *, through: date | None) -> ArchiveListInput:
    """Resolve native rows one day at a time; None requests list coverage only."""
    by_day: dict[date, list[NativeListReceipt]] = defaultdict(list)
    for item in fixed.iter_receipts():
        by_day[item.doc_date].append(item)
    documents: list[dict[str, Any]] = []
    available: set[date] = set()
    failed: list[date] = []
    for day in sorted(by_day):
        projection = project_document_list([item.decoded() for item in by_day[day]])
        if projection.error is not None:
            failed.append(day)
        if projection.selected_receipt is None:
            continue
        # A failed latest receipt remains reported. An eligible prior is the
        # same source evidence used by cold/warm list materialization.
        available.add(day)
        if through is None or day > through:
            continue
        day_iso = day.isoformat()
        projected = projected_documents(day_iso, projection.documents)
        projected.sort(key=lambda doc: int(doc["seqNumber"]))
        native = native_document_index(projection.native_payload, doc_date=day_iso)
        documents.extend(observed_document(doc, native) for doc in projected)
    return ArchiveListInput(documents, frozenset(available), tuple(failed))
