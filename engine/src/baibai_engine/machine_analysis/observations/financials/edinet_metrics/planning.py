"""Determine extraction inputs from one document selection and metric baseline."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass
from datetime import date
from itertools import groupby
from pathlib import Path
from typing import TYPE_CHECKING

from baibai_engine.data_collection.providers.edinet.document_events import (
    QuarantinedDocumentEvent,
)
from baibai_engine.data_collection.providers.edinet.fields import parse_sec_code, text_or_none
from baibai_engine.data_collection.providers.edinet.list_projection import (
    FixedEdinetListEvidence,
    project_document_list,
)
from baibai_engine.data_collection.providers.edinet.models import EDINETProviderError
from baibai_engine.data_collection.providers.edinet.receipts import (
    EdinetListReceipt,
    read_list_responses,
)
from baibai_engine.data_collection.providers.edinet.selection import (
    TARGET_DOC_TYPE_CODES,
    DocumentSelection,
    EdinetDocumentCandidate,
    metric_event_may_affect_current,
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.revision import (
    DEFERRED_CSV_REASON,
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.store import (
    EDINETMetricBaseline,
    EDINETMetricBaselineRow,
)
from baibai_engine.storage.sqlite.source_cache.read import connect_read_only

if TYPE_CHECKING:
    from baibai_engine.data_collection.providers.edinet.list_native import NativeListReceipt
    from baibai_engine.machine_analysis.observations.financials.edinet_models import (
        EdinetMetricRecord,
    )


@dataclass(frozen=True, slots=True)
class MetricExtractionPlan:
    selection: DocumentSelection
    baseline: EDINETMetricBaseline | None
    extractor_revision: str
    events_by_ticker: Mapping[str, frozenset[QuarantinedDocumentEvent]]
    reusable_records: Mapping[str, EdinetMetricRecord]
    archive_candidates: tuple[EdinetDocumentCandidate, ...]


def read_retained_metric_document_tickers(
    sqlite_path: Path,
    *,
    selection: DocumentSelection,
    through: date,
    fixed_list_evidence: FixedEdinetListEvidence | None = None,
) -> dict[str, frozenset[str]]:
    """Identify unresolved targets from original receipts, never revive omitted filings.

    A refreshed day can omit a formerly observed origin while a later withdrawal
    names only its docID. Its old receipt still establishes the affected ticker,
    not present eligibility, financial values or a past extraction timestamp.
    Read history only for unresolved targets; the normal no-event path is free.
    A fixed daily input uses already verified bodies, not a second L1 or SQL read.
    """
    targets = {
        event.target_doc_id
        for event in selection.quarantined_events
        if event.target_doc_id is not None
    }
    if not targets:
        return {}
    if fixed_list_evidence is not None:
        by_date: dict[date, list[NativeListReceipt]] = defaultdict(list)
        for receipt in fixed_list_evidence.receipts:
            if receipt.doc_date <= through:
                by_date[receipt.doc_date].append(receipt)
        return _retained_metric_document_tickers(
            targets, ([receipt.decoded() for receipt in day] for day in by_date.values())
        )
    if not sqlite_path.is_file():
        return {}
    with closing(connect_read_only(sqlite_path)) as connection:
        connection.execute("BEGIN")
        days = connection.execute(
            "SELECT DISTINCT doc_date FROM edinet_list_responses "
            "WHERE doc_date <= ? ORDER BY doc_date",
            (through.isoformat(),),
        ).fetchall()
        return _retained_metric_document_tickers(
            targets,
            (read_list_responses(connection, doc_date=date.fromisoformat(day)) for (day,) in days),
        )


def _retained_metric_document_tickers(
    targets: set[str], receipts_by_day: Iterable[Sequence[EdinetListReceipt]]
) -> dict[str, frozenset[str]]:
    tickers: dict[str, set[str]] = {}
    for receipts in receipts_by_day:
        ordered = sorted(receipts, key=lambda receipt: receipt.received_at)
        for _, group in groupby(ordered, key=lambda receipt: receipt.received_at):
            same_time = tuple(group)
            # Match the source projection: a conflicting same-time group
            # makes later ordering unknowable, rather than ordering by UUID.
            if len({receipt.body for receipt in same_time}) != 1:
                break
            projection = project_document_list(same_time)
            for document in projection.documents:
                doc_id = str(document["docID"])
                if (
                    doc_id not in targets
                    or text_or_none(document.get("docTypeCode")) not in TARGET_DOC_TYPE_CODES
                ):
                    continue
                try:
                    ticker = parse_sec_code(document.get("secCode"))
                except EDINETProviderError:
                    continue
                tickers.setdefault(doc_id, set()).add(ticker)
    return {doc_id: frozenset(values) for doc_id, values in tickers.items()}


def make_metric_extraction_plan(
    *,
    selection: DocumentSelection,
    baseline: EDINETMetricBaseline | None,
    extractor_revision: str,
    retained_tickers_by_doc: Mapping[str, frozenset[str]] | None = None,
) -> MetricExtractionPlan:
    events: dict[str, set[QuarantinedDocumentEvent]] = {}
    for event in selection.quarantined_events:
        if (
            event.ticker is not None
            and event.document_type in TARGET_DOC_TYPE_CODES
            and metric_event_may_affect_current(event, selection.candidates.get(event.ticker))
        ):
            events.setdefault(event.ticker, set()).add(event)
    tickers_by_doc = {
        doc_id: set(values) for doc_id, values in (retained_tickers_by_doc or {}).items()
    }
    targets = {e.target_doc_id for e in selection.quarantined_events if e.target_doc_id is not None}
    if targets and baseline is not None:
        # Retained receipts need not include a legacy baseline's original input.
        # Preserve that existing safety evidence even when L1 names another ticker.
        for ticker, row in baseline.rows.items():
            record = row.record
            if (
                record.source_doc_id is not None
                and record.source_doc_id in targets
                and record.document_type in TARGET_DOC_TYPE_CODES
            ):
                tickers_by_doc.setdefault(record.source_doc_id, set()).add(ticker)
    for event in selection.quarantined_events:
        if event.target_doc_id is not None:
            for ticker in tickers_by_doc.get(event.target_doc_id, ()):
                if metric_event_may_affect_current(event, selection.candidates.get(ticker)):
                    events.setdefault(ticker, set()).add(event)
    reusable: dict[str, EdinetMetricRecord] = {}
    archives: list[EdinetDocumentCandidate] = []
    for candidate in selection.candidates.values():
        ticker = candidate.ticker
        if ticker in events:
            continue
        saved = baseline.rows.get(ticker) if baseline is not None else None
        if saved is not None and _can_reuse_edinet_metric(
            candidate=candidate, baseline_row=saved, extractor_revision=extractor_revision
        ):
            reusable[ticker] = saved.record
        else:
            archives.append(candidate)
    return MetricExtractionPlan(
        selection=selection,
        baseline=baseline,
        extractor_revision=extractor_revision,
        events_by_ticker={ticker: frozenset(items) for ticker, items in events.items()},
        reusable_records=reusable,
        archive_candidates=tuple(sorted(archives, key=lambda item: item.ticker)),
    )


def _can_reuse_edinet_metric(
    *,
    candidate: EdinetDocumentCandidate,
    baseline_row: EDINETMetricBaselineRow,
    extractor_revision: str,
) -> bool:
    record = baseline_row.record
    return (
        DEFERRED_CSV_REASON not in record.failure_reasons
        and not any(
            reason.startswith("document_event_quarantined:") for reason in record.failure_reasons
        )
        and baseline_row.extractor_revision == extractor_revision
        and baseline_row.source_document_revision == candidate.source_document_revision
        and candidate.source_document_revision is not None
        and record.ticker == candidate.ticker
        and record.source_doc_id == candidate.doc_id
        and record.document_type == candidate.doc_type_code
        and record.source_submit_datetime == candidate.submit_datetime
        and record.source_period_start == candidate.period_start
        and record.source_period_end == candidate.period_end
    )
