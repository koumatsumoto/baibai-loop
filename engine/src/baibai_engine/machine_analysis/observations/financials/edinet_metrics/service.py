"""保存済みEDINET CSVから指標を抽出・保存する。通信はJobsの取得入口が所有する。"""

from __future__ import annotations

import json
import sqlite3
import sys
from collections.abc import Generator
from contextlib import closing
from dataclasses import asdict
from datetime import date, timedelta
from itertools import chain
from pathlib import Path
from typing import Any, Protocol, TextIO

from baibai_engine.data_collection.providers.edinet.archive_native import (
    FixedEdinetArchives,
    read_archive_batches,
)
from baibai_engine.data_collection.providers.edinet.models import EDINETProviderError
from baibai_engine.data_collection.providers.edinet.selection import (
    EdinetDocumentCandidate,
    select_document_candidates,
)
from baibai_engine.machine_analysis.observations.disclosures.edinet_document_store import (
    read_observed_documents,
)
from baibai_engine.machine_analysis.observations.financials.edinet_decode import (
    encode_cash_currency_contrast,
    encode_ordinary_share_basis,
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.csv import (
    parse_csv_zip_metric_record,
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.planning import (
    MetricExtractionPlan,
    make_metric_extraction_plan,
    read_retained_metric_document_tickers,
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.revision import (
    DEFERRED_CSV_REASON,
    EDINET_METRIC_REVISION,
    PARTIAL_CSV_COVERAGE,
    has_hard_metric_failure,
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.store import (
    EDINETMetricBaselineError,
    read_edinet_metric_baseline,
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.write import (
    store_edinet_metrics,
)
from baibai_engine.machine_analysis.observations.financials.edinet_models import (
    EdinetMetricRecord,
)
from baibai_engine.storage.sqlite.source_cache.schema import SQLiteSchemaError, connect_current


class EdinetMetricArchiveReader(Protocol):
    """Selected CSV originals, independent of where list rows are projected."""

    def read_csv_zip(self, doc_id: str) -> bytes: ...


class EdinetMetricReader(EdinetMetricArchiveReader, Protocol):
    """Stored document and archive inputs for offline metric extraction."""

    def list_documents(self, on_date: date) -> list[dict[str, Any]]: ...


def extract_edinet_metrics_command(
    *,
    asof_date: date,
    lookback_days: int,
    reader: EdinetMetricReader,
    sqlite_path: Path,
    stdout: TextIO | None = None,
) -> int:
    out = stdout if stdout is not None else sys.stdout
    plan = prepare_edinet_metric_plan(
        asof_date=asof_date,
        lookback_days=lookback_days,
        reader=reader,
        sqlite_path=sqlite_path,
        stdout=out,
    )
    if plan is None:
        return 1
    return extract_edinet_metrics_from_plan(
        asof_date=asof_date,
        plan=plan,
        reader=reader,
        sqlite_path=sqlite_path,
        stdout=out,
    )


def prepare_edinet_metric_plan(
    *,
    asof_date: date,
    lookback_days: int,
    reader: EdinetMetricReader,
    sqlite_path: Path,
    stdout: TextIO | None = None,
) -> MetricExtractionPlan | None:
    out = stdout if stdout is not None else sys.stdout
    start = asof_date - timedelta(days=lookback_days)
    documents: list[dict[str, Any]] = []
    cursor = start
    listed_days = 0
    print(
        "listing EDINET documents "
        f"{start.isoformat()}..{asof_date.isoformat()} ({lookback_days + 1} day(s))",
        file=out,
        flush=True,
    )
    try:
        while cursor <= asof_date:
            documents.extend(reader.list_documents(cursor))
            cursor += timedelta(days=1)
            listed_days += 1
            if listed_days % 30 == 0 or cursor > asof_date:
                print(
                    f"listed EDINET documents: {listed_days}/{lookback_days + 1} day(s), "
                    f"{len(documents)} document(s)",
                    file=out,
                    flush=True,
                )
    except (EDINETProviderError, SQLiteSchemaError, sqlite3.Error, OSError, ValueError) as exc:
        message = f"EDINET document listing failed: {type(exc).__name__}: {exc}"
        _record_edinet_extraction_failure(sqlite_path, asof_date, message)
        print(message, file=sys.stderr)
        return None

    try:
        # Required day lists still define acquisition completeness. Older retained
        # observations only resolve operation ancestry; never fetch their history
        # or admit them as extraction/archive candidates outside the window.
        connection = connect_current(sqlite_path)
        if connection is not None:
            with closing(connection):
                connection.execute("BEGIN")
                documents.extend(
                    read_observed_documents(connection, through=start - timedelta(days=1))
                )
        selection = select_document_candidates(documents, origin_start=start)
        retained_tickers = read_retained_metric_document_tickers(
            sqlite_path, selection=selection, through=asof_date
        )
    except (EDINETProviderError, SQLiteSchemaError, sqlite3.Error, OSError, ValueError) as exc:
        message = f"EDINET document selection failed: {type(exc).__name__}: {exc}"
        _record_edinet_extraction_failure(sqlite_path, asof_date, message)
        print(message, file=sys.stderr)
        return None
    candidates = selection.candidates
    if not candidates:
        message = (
            f"no EDINET filings selected for --asof {asof_date.isoformat()} "
            f"within {start.isoformat()}..{asof_date.isoformat()}"
        )
        _record_edinet_extraction_failure(sqlite_path, asof_date, message)
        print(message, file=sys.stderr)
        return None
    print(
        f"selected {len(candidates)} EDINET filing(s) from {len(documents)} document(s)",
        file=out,
        flush=True,
    )
    extractor_revision = EDINET_METRIC_REVISION
    try:
        baseline = read_edinet_metric_baseline(sqlite_path, asof_date)
    except (
        EDINETMetricBaselineError,
        SQLiteSchemaError,
        sqlite3.Error,
        OSError,
        ValueError,
    ) as exc:
        print(f"EDINET metric baseline is corrupt: {exc}", file=sys.stderr)
        return None
    return make_metric_extraction_plan(
        selection=selection,
        baseline=baseline,
        extractor_revision=extractor_revision,
        retained_tickers_by_doc=retained_tickers,
    )


def _metric_candidate_reads(
    plan: MetricExtractionPlan,
    reader: EdinetMetricArchiveReader,
    unavailable_doc_ids: frozenset[str],
) -> Generator[tuple[EdinetDocumentCandidate, bytes | Exception | None]]:
    candidates = sorted(plan.selection.candidates.values(), key=lambda item: item.ticker)
    if not isinstance(reader, FixedEdinetArchives) or not reader.allows_read_ahead:
        for candidate in candidates:
            yield candidate, None
        return

    retained = reader.archive_keys
    available = {
        candidate.ticker
        for candidate in plan.archive_candidates
        if candidate.doc_id not in unavailable_doc_ids and (candidate.doc_id, 5) in retained
    }

    def read(doc_id: str) -> bytes | Exception:
        # Keep every result in original issuer order. The metric owner alone
        # knows whether the original exception is a per-filing failure or fatal.
        try:
            return reader.read_csv_zip(doc_id)
        except Exception as error:
            return error

    with closing(
        read_archive_batches(
            reader,
            (candidate.doc_id for candidate in candidates if candidate.ticker in available),
            source_type=5,
            read=read,
        )
    ) as batches:
        bodies = chain.from_iterable(batches)
        for candidate in candidates:
            if candidate.ticker not in available:
                yield candidate, None
                continue
            doc_id, result = next(bodies)
            assert doc_id == candidate.doc_id
            yield candidate, result


def extract_edinet_metrics_from_plan(
    *,
    asof_date: date,
    plan: MetricExtractionPlan,
    reader: EdinetMetricArchiveReader,
    sqlite_path: Path,
    stdout: TextIO | None = None,
    unavailable_doc_ids: frozenset[str] = frozenset(),
) -> int:
    out = stdout if stdout is not None else sys.stdout
    candidates = plan.selection.candidates
    if not unavailable_doc_ids <= {item.doc_id for item in plan.archive_candidates}:
        raise ValueError("deferred CSV IDs must be selected, unreused archive inputs")
    quarantined_events = plan.selection.quarantined_events
    baseline = plan.baseline
    extractor_revision = plan.extractor_revision
    events_by_ticker = plan.events_by_ticker
    quarantined_tickers = set(events_by_ticker)
    quarantine_summary_sample = (
        ",".join(
            f"{event.doc_id}:{event.event_type}:{event.document_type or 'unknown'}"
            for event in quarantined_events[:5]
        )
        or "none"
    )
    if quarantined_events:
        sample = ", ".join(
            f"{event.doc_id}({event.event_type},type={event.document_type or 'unknown'},"
            f"ticker={event.ticker or 'unknown'})"
            for event in quarantined_events[:5]
        )
        print(
            "EDINET event quarantine: "
            f"events={len(quarantined_events)} affected_tickers={len(quarantined_tickers)}; "
            f"sample={sample}",
            file=sys.stderr,
            flush=True,
        )
    baseline_asof = baseline.asof_date.isoformat() if baseline is not None else "none"
    full_rebuild_reason = "no_baseline" if baseline is None else "none"
    if (
        baseline is not None
        and baseline.rows
        and all(row.extractor_revision != extractor_revision for row in baseline.rows.values())
    ):
        full_rebuild_reason = "incompatible_revision"
    records: list[EdinetMetricRecord] = []
    reused_count = 0
    parsed_count = 0
    hard_failure_count = 0
    quality_issue_count = 0
    for ticker in sorted(quarantined_tickers):
        candidate = candidates.get(ticker)
        baseline_record = (
            baseline.rows[ticker].record
            if baseline is not None and ticker in baseline.rows
            else None
        )
        events = tuple(
            sorted(
                events_by_ticker[ticker],
                key=lambda event: (event.doc_id, event.event_type, event.target_doc_id or ""),
            )
        )
        first_event = events[0]
        records.append(
            EdinetMetricRecord(
                ticker=ticker,
                source_doc_id=first_event.target_doc_id or first_event.doc_id,
                document_type=(
                    candidate.doc_type_code
                    if candidate is not None
                    else baseline_record.document_type
                    if baseline_record is not None
                    else first_event.document_type
                ),
                source_submit_datetime=(
                    candidate.submit_datetime
                    if candidate is not None
                    else baseline_record.source_submit_datetime
                    if baseline_record is not None
                    else None
                ),
                source_period_start=(
                    candidate.period_start
                    if candidate is not None
                    else baseline_record.source_period_start
                    if baseline_record is not None
                    else None
                ),
                source_period_end=(
                    candidate.period_end
                    if candidate is not None
                    else baseline_record.source_period_end
                    if baseline_record is not None
                    else None
                ),
                failure_reasons=tuple(
                    f"document_event_quarantined:{event.event_type}:{event.doc_id}"
                    for event in events
                ),
            )
        )
        quality_issue_count += 1
    processable_count = len(candidates) - len(quarantined_tickers & candidates.keys())
    processed_count = 0
    with closing(_metric_candidate_reads(plan, reader, unavailable_doc_ids)) as selected:
        for candidate, prefetched in selected:
            if candidate.ticker in quarantined_tickers:
                continue
            processed_count += 1
            if (record := plan.reusable_records.get(candidate.ticker)) is not None:
                reused_count += 1
                if record.failure_reasons:
                    quality_issue_count += 1
                records.append(record)
                continue
            if candidate.doc_id in unavailable_doc_ids:
                records.append(
                    EdinetMetricRecord(
                        ticker=candidate.ticker,
                        source_doc_id=candidate.doc_id,
                        document_type=candidate.doc_type_code,
                        source_submit_datetime=candidate.submit_datetime,
                        source_period_start=candidate.period_start,
                        source_period_end=candidate.period_end,
                        failure_reasons=(DEFERRED_CSV_REASON,),
                    )
                )
                continue
            parse_failed = False
            parsed_count += 1
            try:
                if isinstance(prefetched, Exception):
                    raise prefetched
                content = (
                    prefetched if prefetched is not None else reader.read_csv_zip(candidate.doc_id)
                )
                receipt = (
                    reader.metadata(candidate.doc_id, 5)
                    if isinstance(reader, FixedEdinetArchives)
                    else None
                )
                record = parse_csv_zip_metric_record(
                    ticker=candidate.ticker,
                    doc_id=candidate.doc_id,
                    doc_type_code=candidate.doc_type_code,
                    content=content,
                    submit_datetime=candidate.submit_datetime,
                    period_start=candidate.period_start,
                    period_end=candidate.period_end,
                    archive_received_at_utc=receipt.received_at_utc
                    if receipt is not None
                    else None,
                    hy_amendment_parent=candidate.hy_amendment_parent,
                )
            except (
                EDINETProviderError,
                SQLiteSchemaError,
                sqlite3.Error,
                OSError,
                ValueError,
            ) as exc:
                hard_failure_count += 1
                error_text = str(exc).replace("\n", " ").replace("\r", " ")[:160]
                record = EdinetMetricRecord(
                    ticker=candidate.ticker,
                    source_doc_id=candidate.doc_id,
                    document_type=candidate.doc_type_code,
                    source_submit_datetime=candidate.submit_datetime,
                    source_period_start=candidate.period_start,
                    source_period_end=candidate.period_end,
                    failure_reasons=(f"csv_parse_failed:{type(exc).__name__}:{error_text}",),
                )
                parse_failed = True
            if has_hard_metric_failure(record.failure_reasons) and not parse_failed:
                hard_failure_count += 1
                parse_failed = True
            if record.failure_reasons and not parse_failed:
                quality_issue_count += 1
            records.append(record)
            if processed_count % 50 == 0 or processed_count == processable_count:
                print(
                    f"parsed EDINET CSV metrics: {processed_count}/{processable_count} filing(s); "
                    f"{hard_failure_count} hard failure(s)",
                    file=out,
                    flush=True,
                )

    if hard_failure_count:
        _record_edinet_extraction_failure(
            sqlite_path,
            asof_date,
            f"{hard_failure_count} EDINET CSV hard failures",
        )
        print(
            "EDINET extraction summary: "
            f"selected={len(candidates)} reused={reused_count} parsed={parsed_count} "
            f"baseline_asof={baseline_asof} full_rebuild_reason={full_rebuild_reason} "
            f"extractor_revision={extractor_revision} "
            f"quarantined_events={len(quarantined_events)} "
            f"quarantined_tickers={len(quarantined_tickers)} "
            f"quarantine_sample={quarantine_summary_sample}; "
            f"hard_failures={hard_failure_count} deferred_archives={len(unavailable_doc_ids)} "
            f"quality_issues={quality_issue_count}; output=not-written",
            file=out,
        )
        return 1

    source_revisions = {
        candidate.ticker: candidate.source_document_revision for candidate in candidates.values()
    }
    payload = [
        _metric_record_payload(
            record,
            extractor_revision=extractor_revision,
            source_document_revision=source_revisions.get(record.ticker),
        )
        for record in records
    ]
    store_edinet_metrics(
        sqlite_path,
        asof_date,
        payload,
        status="partial" if unavailable_doc_ids else "ok",
        error=json.dumps({"reason": PARTIAL_CSV_COVERAGE, "doc_ids": sorted(unavailable_doc_ids)})
        if unavailable_doc_ids
        else None,
    )
    print(
        "EDINET extraction summary: "
        f"selected={len(candidates)} reused={reused_count} parsed={parsed_count} "
        f"baseline_asof={baseline_asof} full_rebuild_reason={full_rebuild_reason} "
        f"extractor_revision={extractor_revision} "
        f"quarantined_events={len(quarantined_events)} "
        f"quarantined_tickers={len(quarantined_tickers)} "
        f"quarantine_sample={quarantine_summary_sample}; "
        f"hard_failures={hard_failure_count} deferred_archives={len(unavailable_doc_ids)} "
        f"quality_issues={quality_issue_count}; output={sqlite_path}",
        file=out,
    )
    return 0


def _metric_record_payload(
    record: EdinetMetricRecord,
    *,
    extractor_revision: str,
    source_document_revision: str | None,
) -> dict[str, object]:
    return {
        "ticker": record.ticker,
        "sales_ttm": record.sales_ttm,
        "ocf_ttm": record.ocf_ttm,
        "debt": record.debt,
        "cash": record.cash,
        "investment_securities": record.investment_securities,
        "ebitda_ttm": record.ebitda_ttm,
        "consolidation_basis": record.consolidation_basis,
        "ttm_quality_ev_ebitda": record.ttm_quality_ev_ebitda.value
        if record.ttm_quality_ev_ebitda is not None
        else None,
        "ttm_quality_p_s": record.ttm_quality_p_s.value,
        "ttm_quality_pcfr": record.ttm_quality_pcfr.value,
        "operating_profit_ttm": record.operating_profit_ttm,
        "depreciation_and_amortization_ttm": record.depreciation_and_amortization_ttm,
        "capex_ttm": record.capex_ttm,
        "ocf_receivables_cash_effect": record.ocf_receivables_cash_effect,
        "ocf_inventories_cash_effect": record.ocf_inventories_cash_effect,
        "ocf_payables_cash_effect": record.ocf_payables_cash_effect,
        "ocf_contract_liabilities_cash_effect": record.ocf_contract_liabilities_cash_effect,
        "ocf_advances_received_cash_effect": record.ocf_advances_received_cash_effect,
        "ocf_unearned_revenue_cash_effect": record.ocf_unearned_revenue_cash_effect,
        "ocf_construction_advances_cash_effect": record.ocf_construction_advances_cash_effect,
        "ocf_other_payables_cash_effect": record.ocf_other_payables_cash_effect,
        "capex_ppe_reported": record.capex_ppe_reported,
        "capex_intangible_reported": record.capex_intangible_reported,
        "financing_lease_repayments_cash_effect": record.financing_lease_repayments_cash_effect,
        "financing_noncontrolling_dividends_cash_effect": (
            record.financing_noncontrolling_dividends_cash_effect
        ),
        "fcf_ttm": record.fcf_ttm,
        "net_cash": record.net_cash,
        "equity": record.equity,
        "total_assets": record.total_assets,
        "ttm_quality_fcf": record.ttm_quality_fcf.value
        if record.ttm_quality_fcf is not None
        else None,
        "ttm_quality_net_cash": record.ttm_quality_net_cash.value,
        "source_doc_id": record.source_doc_id,
        "document_type": record.document_type,
        "source_submit_datetime": record.source_submit_datetime,
        "source_period_start": _date_iso(record.source_period_start),
        "source_period_end": _date_iso(record.source_period_end),
        "capex_source": record.capex_source,
        "failure_reasons": list(record.failure_reasons),
        "reported_ordinary_share_basis": encode_ordinary_share_basis(
            record.reported_ordinary_share_basis
        )
        if record.reported_ordinary_share_basis is not None
        else None,
        "reported_cash_flow_evidence": [asdict(fact) for fact in record.reported_cash_flow_evidence]
        if record.reported_cash_flow_evidence is not None
        else None,
        "balance_sheet_date": _date_iso(record.balance_sheet_date),
        "reported_cash_currency_contrast": encode_cash_currency_contrast(
            record.reported_cash_currency_contrast
        )
        if record.reported_cash_currency_contrast is not None
        else None,
        "extractor_revision": extractor_revision,
        "source_document_revision": source_document_revision,
    }


def _record_edinet_extraction_failure(
    sqlite_path: Path,
    asof_date: date,
    message: str,
) -> None:
    """Record a failed attempt without destroying a usable target-day snapshot.

    Do not open a writer if the baseline is unreadable or already covers the
    target day. The writer separately checks for a concurrent commit before
    recording an empty failure marker; it never deletes metric rows.
    """
    try:
        baseline = read_edinet_metric_baseline(sqlite_path, asof_date)
    except (EDINETMetricBaselineError, SQLiteSchemaError, sqlite3.Error, OSError, ValueError):
        return
    if baseline is not None and baseline.asof_date == asof_date:
        return
    store_edinet_metrics(
        sqlite_path,
        asof_date,
        [],
        status="failed",
        error=message,
    )


def _date_iso(value: date | None) -> str | None:
    return value.isoformat() if value is not None else None
