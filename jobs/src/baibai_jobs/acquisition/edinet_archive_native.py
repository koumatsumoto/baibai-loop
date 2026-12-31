"""固定一覧とsource scopeからZIPを取得し、L2を待たずに原本を確定する。"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from typing import Literal, Protocol

from baibai_engine.data_collection.providers.edinet.archive_input import read_archive_list_input
from baibai_engine.data_collection.providers.edinet.archive_native import (
    EdinetArchiveL1,
    NativeArchive,
    has_readable_zip_directory,
)
from baibai_engine.data_collection.providers.edinet.archive_plan import (
    needs_archive,
    prepare_fact_acquisition,
    select_metric_archives,
)
from baibai_engine.data_collection.providers.edinet.facts_scope import (
    FactsScope,
)
from baibai_engine.data_collection.providers.edinet.fields import (
    filing_submitted_at,
    is_usable_filing_status,
    parse_doc_id,
    parse_sec_code,
)
from baibai_engine.data_collection.providers.edinet.list_native import FixedEdinetLists
from baibai_engine.data_collection.providers.edinet.list_projection import project_document_list
from baibai_engine.data_collection.providers.edinet.models import (
    EdinetAccessDeniedError,
    EdinetAcquisitionError,
    EdinetRateLimitError,
    EdinetResponse,
)
from baibai_engine.data_collection.transport.http import AcquisitionDeadlineExceeded
from baibai_engine.storage.json import write_json_atomic


class ArchiveClient(Protocol):
    def fetch_archive(self, doc_id: str, source_type: int) -> EdinetResponse: ...


def acquire_capital_action_candidate(
    owner: EdinetArchiveL1,
    client: ArchiveClient,
    lists: FixedEdinetLists,
    *,
    doc_id: str,
    list_day: date,
    list_receipt_id: str,
) -> dict[str, object]:
    """Receive one explicitly requested major-shareholder report, not a completed action proof."""
    if parse_doc_id(doc_id) != doc_id:
        raise ValueError("capital action candidate requires a normalized docID")
    owner.require_clean_work()
    fixed = owner.freeze()
    receipts = tuple(lists.iter_receipts((list_day,)))
    projection = project_document_list([item.decoded() for item in receipts])
    selected = projection.selected_receipt
    if (
        projection.error is not None
        or selected is None
        or selected.receipt_id != list_receipt_id
        or selected.received_at > datetime.now(UTC)
        or projection.native_payload is None
    ):
        raise ValueError("capital action candidate requires the selected usable list receipt")
    raw = projection.native_payload["results"]
    matched = [row for row in raw if row.get("docID") == doc_id]
    if len(matched) != 1:
        raise ValueError("capital action candidate list identity is missing or ambiguous")
    row = matched[0]
    if (
        row.get("docTypeCode") != "180"
        or row.get("ordinanceCode") != "010"
        or row.get("formCode") != "053000"
        or row.get("currentReportReason") != "第19条第2項第4号"
        or row.get("parentDocID") is not None
        or row.get("docInfoEditStatus") != "0"
        or row.get("xbrlFlag") != "1"
        or not is_usable_filing_status(
            row.get("legalStatus"), row.get("disclosureStatus"), row.get("withdrawalStatus")
        )
        or any(
            other.get("parentDocID") == doc_id
            and (other.get("docTypeCode") == "190" or other.get("withdrawalStatus") == "1")
            for other in raw
        )
    ):
        raise ValueError("capital action candidate list source is unsupported")
    ticker = parse_sec_code(row.get("secCode"))
    issuer = row.get("edinetCode")
    if not isinstance(issuer, str) or re.fullmatch(r"E[0-9]{5}", issuer) is None:
        raise ValueError("capital action candidate issuer identity is missing")
    submitted_value = row.get("submitDateTime")
    if not isinstance(submitted_value, str):
        raise ValueError("capital action candidate submission is unknown")
    submitted = filing_submitted_at(submitted_value)
    if submitted.date() != list_day or submitted > selected.received_at:
        raise ValueError("capital action candidate list submission time mismatch")
    native_receipt = next(item for item in receipts if item.receipt_id == list_receipt_id)
    metadata = fixed.metadata(doc_id, 1)
    reused = metadata is not None
    if metadata is not None:
        if (
            metadata.received_at_utc is None
            or metadata.received_at_utc < submitted
            or metadata.received_at_utc > datetime.now(UTC)
        ):
            raise ValueError("capital action candidate retained archive receipt is unproven")
    else:
        response = client.fetch_archive(doc_id, 1)
        if (
            response.received_at.utcoffset() != timedelta(0)
            or response.received_at < selected.received_at
            or response.received_at > datetime.now(UTC)
            or not has_readable_zip_directory(response.body)
        ):
            raise ValueError("capital action candidate archive response is invalid")
        original = NativeArchive.from_response(doc_id, 1, response)
        # Only add the original; do not add this candidate to annual facts scope.
        fixed = owner.publish((original,))
        metadata = fixed.metadata(doc_id, 1)
        if metadata != original.metadata:
            raise ValueError("capital action candidate archive publication is unconfirmed")
    assert metadata is not None
    return {
        "status": "received",
        "source": "edinet-capital-action-candidate",
        "doc_id": doc_id,
        "ticker": ticker,
        "edinet_code": issuer,
        "submitted_at": submitted.isoformat(),
        "list_identity": lists.identity,
        "list_receipt_id": list_receipt_id,
        "list_day": list_day.isoformat(),
        "list_received_at_utc": selected.received_at.isoformat(),
        "list_sha256": sha256(native_receipt.body_gzip).hexdigest(),
        "archive_metadata": metadata.model_dump(mode="json"),
        "l1_identity": fixed.identity,
        "downloaded": int(not reused),
        "retained_archives_reused": int(reused),
        "read_semantics": "major_shareholder_report_candidate_not_completed_capital_action",
    }


def acquire_archives(
    owner: EdinetArchiveL1,
    client: ArchiveClient,
    lists: FixedEdinetLists,
    *,
    group: Literal["edinet-metrics", "edinet-facts"],
    asof: date,
    lookback_days: int = 540,
    initialize_facts: bool = False,
    tickers: tuple[str, ...] = (),
) -> dict[str, object]:
    if group not in {"edinet-metrics", "edinet-facts"}:
        raise ValueError("unsupported EDINET archive group")
    if lookback_days < 0:
        raise ValueError("EDINET lookback must not be negative")
    if group == "edinet-metrics" and (initialize_facts or tickers):
        raise ValueError("annual initialization and ticker selection require edinet-facts")
    owner.require_clean_work()
    fixed = owner.freeze()
    owner.directory.mkdir(parents=True, exist_ok=True)
    write_json_atomic(
        owner.directory / "input.json",
        {
            "group": group,
            "asof": asof.isoformat(),
            "lookback_days": lookback_days,
            "initialize_facts": initialize_facts,
            "tickers": list(tickers),
            "list_head": lists.value(),
            "archive_head": fixed.value(),
        },
    )
    retained = set(fixed.archive_keys)
    selected_ids: frozenset[str] = frozenset()
    report: dict[str, object] = {
        "source": group,
        "asof": asof.isoformat(),
        "list_identity": lists.identity,
    }
    plan_zips = group == "edinet-metrics" or fixed.scope.since is not None or initialize_facts
    inputs = read_archive_list_input(lists, through=asof if plan_zips else None)
    # Earlier lists still resolve edits/withdrawals outside the metric coverage window.
    start = asof - timedelta(days=lookback_days) if group == "edinet-metrics" else date.min
    list_failed_days = [day.isoformat() for day in inputs.failed_days if start <= day <= asof]
    report["list_failed_days"] = list_failed_days
    documents: list[tuple[str, Literal[1, 5]]]
    quarantined = 0
    if group == "edinet-metrics":
        unavailable_days = [
            (start + timedelta(days=offset)).isoformat()
            for offset in range(lookback_days + 1)
            if start + timedelta(days=offset) not in inputs.available_days
        ]
        report["list_unavailable_days"] = unavailable_days
        candidates, quarantined = select_metric_archives(inputs.documents, origin_start=start)
        documents = [(doc_id, 5) for doc_id in candidates]
    else:
        plan = prepare_fact_acquisition(
            inputs.documents,
            fixed.scope,
            initialize=initialize_facts,
            tickers=tickers,
        )
        selected = plan.documents
        selected_ids = frozenset(str(doc["docID"]) for doc in (selected or []))
        if plan.scope != fixed.scope:
            owner.publish((), scope=plan.scope)
        documents = [
            (str(doc["docID"]), 1) for doc in (selected or []) if needs_archive(doc, asof=asof)
        ]
        report["annual_archive_plan"] = (
            "available" if selected is not None else "skipped_not_initialized"
        )
    failed: list[dict[str, str]] = []
    # A gap does not invalidate known documents, but cannot complete annual initialization.
    annual_failed = bool(list_failed_days)
    downloaded = reused = 0
    for doc_id, source_type in documents:
        if (doc_id, source_type) in retained:
            reused += 1
            continue
        try:
            response = client.fetch_archive(doc_id, source_type)
            if not has_readable_zip_directory(response.body):
                raise ValueError("EDINET archive response is not a ZIP")
        except (EdinetAcquisitionError, AcquisitionDeadlineExceeded, ValueError, OSError) as error:
            failed.append({"doc_id": doc_id, "reason": type(error).__name__})
            annual_failed |= doc_id in selected_ids
            if isinstance(
                error, (AcquisitionDeadlineExceeded, EdinetRateLimitError, EdinetAccessDeniedError)
            ):
                break
        else:
            # 保存失敗は取得失敗に丸めずpendingを残す。次のHTTPより先に確定する。
            owner.publish([NativeArchive.from_response(doc_id, source_type, response)])
            retained.add((doc_id, source_type))
            downloaded += 1
    if initialize_facts and not tickers and selected_ids and not annual_failed:
        owner.publish((), scope=FactsScope(since=asof))
    report.update(
        status="failed"
        if failed or list_failed_days or report.get("list_unavailable_days")
        else "received",
        downloaded=downloaded,
        retained_archives_reused=reused,
        failed=failed,
        document_events_quarantined=quarantined,
        l1_identity=owner.freeze().identity,
    )
    return report
