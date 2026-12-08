"""Offline EDINET integration distinguishes absent inputs from broken inputs."""

from __future__ import annotations

import sys
from collections import Counter
from collections.abc import Set
from contextlib import closing
from dataclasses import asdict
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from baibai_engine.data_collection.providers.edinet.annual_filings import (
    annual_documents,
)
from baibai_engine.data_collection.providers.edinet.archive_native import FixedEdinetArchives
from baibai_engine.data_collection.providers.edinet.archives import archive_keys
from baibai_engine.data_collection.providers.edinet.facts_scope import read_scope
from baibai_engine.data_collection.providers.edinet.list_projection import (
    FixedEdinetListEvidence,
    project_document_list,
)
from baibai_engine.data_collection.providers.edinet.receipts import read_list_responses
from baibai_engine.data_collection.providers.edinet.selection import (
    select_document_candidates,
)
from baibai_engine.machine_analysis.observations.disclosures.edinet_document_store import (
    read_observed_documents,
)
from baibai_engine.machine_analysis.observations.disclosures.edinet_list_rebuild import (
    pending_edinet_document_dates,
)
from baibai_engine.machine_analysis.observations.financials.edinet_facts.planning import (
    plan_fact_item,
)
from baibai_engine.machine_analysis.observations.financials.edinet_facts.service import (
    XbrlReader,
    finish_edinet_facts,
    process_edinet_fact_item,
)
from baibai_engine.machine_analysis.observations.financials.edinet_facts.store import (
    extraction_status,
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.planning import (
    make_metric_extraction_plan,
    read_retained_metric_document_tickers,
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.revision import (
    EDINET_METRIC_REVISION,
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.service import (
    extract_edinet_metrics_from_plan,
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.store import (
    read_edinet_metric_baseline,
)
from baibai_engine.machine_analysis.observations.financials.edinet_reader import EDINETReader
from baibai_engine.storage.sqlite.source_cache.coverage import range_covered
from baibai_engine.storage.sqlite.source_cache.read import connect_read_only


def extract_saved_edinet(
    database: Path,
    *,
    asof: date,
    lookback_days: int = 540,
    metric_archives: FixedEdinetArchives | None = None,
    fact_archives: FixedEdinetArchives | None = None,
    fixed_list_evidence: FixedEdinetListEvidence | None = None,
) -> dict[str, dict[str, Any]]:
    """Use saved source dates; never turn missing acquisition into extraction failure.

    The strict acquisition/manual extraction CLIs retain their requested-date
    contract. Only the independent integration selects available saved inputs.
    Validation/parse/storage failures are not classified as missing acquisition.
    An explicit fixed metric archive input reads selected ZIPs without copying
    them into SQLite. It does not alter the existing warm baseline contract.
    A separate fixed facts reader does not initialize the SQL acquisition scope.
    If a fixed list projection was just applied, use its failure days and any
    required historical receipt evidence rather than a raw SQL copy.
    """
    baseline = read_edinet_metric_baseline(database, asof)
    with closing(connect_read_only(database)) as conn:
        conn.execute("BEGIN")
        documents = read_observed_documents(conn, through=asof)
        failed_list_days: list[str] = []
        if fixed_list_evidence is None:
            for day in pending_edinet_document_dates(conn, through=asof):
                if project_document_list(read_list_responses(conn, doc_date=day)).error is not None:
                    failed_list_days.append(day.isoformat())
        else:
            cutoff = asof.isoformat()
            failed_list_days = [day for day in fixed_list_evidence.failed_days if day <= cutoff]
        row = conn.execute(
            "SELECT MAX(coverage_end) FROM source_coverage "
            "WHERE source = 'edinet_documents' AND status = 'ok' AND coverage_end <= ?",
            (asof.isoformat(),),
        ).fetchone()
        available = date.fromisoformat(row[0]) if row[0] is not None else None
        covered = available is not None and range_covered(
            conn, "edinet_documents", available - timedelta(days=lookback_days), available
        )
    retained: Set[tuple[str, int]] = frozenset()
    if metric_archives is None or fact_archives is None:
        with closing(connect_read_only(database)) as archive_connection:
            retained = archive_keys(archive_connection)
    retained_metrics = metric_archives.archive_keys if metric_archives is not None else retained
    retained_facts = fact_archives.archive_keys if fact_archives is not None else retained
    reader = EDINETReader(database)
    metrics: dict[str, Any] = {
        "exit_code": 0,
        "status": "deferred_input",
        "input_asof": available.isoformat() if available else None,
        "snapshot_asof": baseline.asof_date.isoformat() if baseline else None,
        "deferred_inputs": [],
    }
    if available is None:
        metrics["deferred_inputs"].append("document_list_unavailable")
    elif not covered:
        metrics["deferred_inputs"].append("document_window_incomplete")
    elif baseline is not None and available < baseline.asof_date:
        metrics["deferred_inputs"].append("document_list_behind_saved_snapshot")
    else:
        assert available is not None
        window_start = available - timedelta(days=lookback_days)
        # The extraction window is not the operation-resolution window: a recent
        # edit/withdrawal may target a retained origin or ancestor from years ago.
        selection = select_document_candidates(
            [doc for doc in documents if str(doc["doc_date"]) <= available.isoformat()],
            origin_start=window_start,
        )
        plan = make_metric_extraction_plan(
            selection=selection,
            baseline=baseline,
            extractor_revision=EDINET_METRIC_REVISION,
            retained_tickers_by_doc=read_retained_metric_document_tickers(
                database,
                selection=selection,
                through=available,
                fixed_list_evidence=fixed_list_evidence,
            ),
        )
        if selection.quarantined_events:
            metrics["quarantined_events"] = [
                {
                    key: value
                    for key, value in asdict(event).items()
                    if key != "edited_period_end" or value is not None
                }
                for event in selection.quarantined_events
            ]
        missing = [
            item.doc_id
            for item in plan.archive_candidates
            if (item.doc_id, 5) not in retained_metrics
        ]
        # A fresh cold candidate can represent known quarantine without pretending
        # that empty/missing input is success. Do not replace a warm good snapshot
        # merely because no current filing is selectable.
        if not selection.candidates and (baseline is not None or not plan.events_by_ticker):
            metrics["deferred_inputs"].append("no_selected_filings")
        elif missing and len(missing) == len(plan.archive_candidates):
            metrics["deferred_inputs"].append("csv_archives_unavailable")
            metrics["missing_archive_count"] = len(missing)
        elif (
            baseline is not None
            and baseline.asof_date == available
            and not plan.archive_candidates
            and not plan.events_by_ticker
        ):
            metrics["status"] = "unchanged"
        else:
            if missing:
                metrics["deferred_inputs"].append("csv_archives_unavailable")
                metrics["missing_archive_count"] = len(missing)
            code = extract_edinet_metrics_from_plan(
                asof_date=available,
                plan=plan,
                reader=metric_archives if metric_archives is not None else reader,
                sqlite_path=database,
                unavailable_doc_ids=frozenset(missing),
            )
            metrics.update(
                exit_code=code,
                status="failed" if code else "partial" if missing else "completed",
            )
            if not code:
                metrics["snapshot_asof"] = available.isoformat()
    if available is not None and available < asof:
        metrics["deferred_inputs"].append("latest_document_list_delayed")
    results = {
        "edinet-metrics": metrics,
        "edinet-facts": _extract_saved_facts(
            database,
            asof,
            available,
            documents,
            retained_facts,
            fact_archives if fact_archives is not None else reader,
        ),
    }
    if failed_list_days:
        results["edinet-list"] = {
            "exit_code": 1,
            "status": "failed",
            "reason": "retained_document_list_validation_failed",
            "failed_days": failed_list_days,
        }
    return results


def _extract_saved_facts(
    database: Path,
    asof: date,
    available: date | None,
    documents: list[dict[str, Any]],
    retained: Set[tuple[str, int]],
    reader: XbrlReader,
) -> dict[str, Any]:
    statuses = extraction_status(database)
    result: dict[str, Any] = {
        "exit_code": 0,
        "status": "skipped_not_initialized",
        "input_asof": available.isoformat() if available else None,
        "deferred_inputs": [],
    }
    with closing(connect_read_only(database)) as connection:
        scope = read_scope(connection)
    if scope.since is None:
        return result
    selected = annual_documents(
        documents, retained=set(scope.doc_ids), since=scope.since.isoformat()
    )
    counts: Counter[str] = Counter(selected=len(selected))
    reasons: Counter[str] = Counter()
    missing = 0
    for document in selected:
        item = plan_fact_item(document, statuses=statuses, asof=asof)
        if item.action == "extract" and (item.doc_id, 1) not in retained:
            missing += 1
            continue
        process_edinet_fact_item(
            item=item,
            reader=reader,
            sqlite_path=database,
            counts=counts,
            reasons=reasons,
            stdout=sys.stdout,
        )
    if not selected:
        result.update(status="deferred_input", deferred_inputs=["no_selected_filings"])
    else:
        code = finish_edinet_facts(
            counts=counts,
            reasons=reasons,
            stdout=sys.stdout,
        )
        status = "completed"
        if missing:
            status = "partial" if counts["extracted"] or counts["reused"] else "deferred_input"
        result.update(exit_code=code, status="failed" if code else status, counts=dict(counts))
    if missing:
        result["deferred_inputs"].append("xbrl_archives_unavailable")
        result["missing_archive_count"] = missing
    if available is None or available < asof:
        result["deferred_inputs"].append("latest_document_list_delayed")
    return result
