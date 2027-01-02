"""固定した一覧と原本の組を共有し、受領時計とscopeをそのまま保持する。"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import sqlite3
import tempfile
import unicodedata
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any, Final, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, field_validator

from baibai_engine.data_collection.providers.edinet.archive_native import (
    FixedEdinetArchives,
    NativeArchive,
)
from baibai_engine.data_collection.providers.edinet.fields import (
    filing_submitted_at,
    is_usable_filing_status,
    parse_sec_code,
)
from baibai_engine.data_collection.providers.edinet.list_native import (
    FixedEdinetLists,
    NativeListReceipt,
    canonical_list_head_bytes,
)
from baibai_engine.data_collection.providers.edinet.list_projection import project_document_list
from baibai_engine.data_collection.providers.edinet.models import EDINETProviderError
from baibai_engine.machine_analysis.generation.contracts import Digest, InputSnapshot
from baibai_engine.machine_analysis.observations.disclosures.edinet_document_store import (
    ObservedFilingHistory,
)
from baibai_engine.machine_analysis.observations.financials.capital_action_pdf import (
    CompletedCapitalAction,
    CompletedStockExchange,
    EdinetCompletedCapitalAction,
    EdinetCompletedOrdinaryIssueAction,
    EdinetCompletedTreasuryDisposalAction,
    ExistingConsolidationEvidence,
)
from baibai_engine.machine_analysis.observations.financials.edinet_capital_action_report import (
    read_completed_ordinary_capital_report,
)
from baibai_engine.machine_analysis.observations.financials.edinet_cash_bridge import (
    Filing,
    SelectedEdinetResearchReader,
    read_selected_edinet_fields,
)
from baibai_engine.machine_analysis.observations.financials.edinet_facts.xbrl import (
    SourceFormatError,
)
from baibai_engine.machine_analysis.observations.financials.edinet_models import (
    EdinetCompletedOrdinaryReport,
    EdinetCompletedPostPeriodIssue,
    EdinetCompletedPostPeriodTreasuryDisposal,
    EdinetMetricRecord,
    EdinetPaidPairCorrectionBarrier,
)
from baibai_engine.primitives.json import canonical_json
from baibai_engine.primitives.time import JST
from baibai_engine.storage.objects.r2 import LakePublishError, ObjectMetadataReader, ObjectStore

INPUT_FORMAT: Final = "edinet-input-v1"
INPUT_PREFIX = "fixed-inputs/edinet/v1/"


class _Descriptor(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    format: Literal["edinet-input-v1"] = INPUT_FORMAT
    selection_sha256: Digest


class _Selection(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    format: Literal["edinet-selection-v1"] = "edinet-selection-v1"
    list_sha256: Digest
    archive_sha256: Digest
    selected_at: AwareDatetime

    @field_validator("selected_at")
    @classmethod
    def utc_clock(cls, value: datetime) -> datetime:
        if value.utcoffset() != timedelta(0):
            raise ValueError("EDINET selection clock must be UTC")
        return value


@dataclass(frozen=True, slots=True)
class EdinetModelInput:
    identity: InputSnapshot
    lists: FixedEdinetLists
    archives: FixedEdinetArchives
    selected_at: datetime


def bind_completed_edinet_capital_action(
    record: EdinetMetricRecord | None, archives: FixedEdinetArchives | None, cutoff: datetime
) -> EdinetCompletedCapitalAction | None:
    """Use the same fixed source receipt, not the extraction or publication clock."""
    if cutoff.utcoffset() is None:
        raise ValueError("EDINET completed capital action cutoff requires a timezone")
    if record is None or archives is None:
        return None
    issue = record.reported_ordinary_share_basis
    if not isinstance(
        issue, EdinetCompletedPostPeriodIssue | EdinetCompletedPostPeriodTreasuryDisposal
    ):
        return None
    if (
        not record.source_doc_id
        or not record.source_submit_datetime
        or issue.archive_received_at_utc > cutoff
    ):
        return None
    receipt = archives.metadata(record.source_doc_id, 5)
    if receipt is None:
        return None
    if (
        receipt.sha256 != issue.archive_sha256
        or receipt.received_at_utc != issue.archive_received_at_utc
    ):
        raise ValueError("EDINET completed capital action differs from its fixed type=5 source")
    if isinstance(issue, EdinetCompletedPostPeriodTreasuryDisposal):
        return EdinetCompletedTreasuryDisposalAction(
            ticker=record.ticker,
            source_doc_id=record.source_doc_id,
            source_submit_datetime=record.source_submit_datetime,
            disposal=issue,
        )
    return EdinetCompletedOrdinaryIssueAction(
        ticker=record.ticker,
        source_doc_id=record.source_doc_id,
        source_submit_datetime=record.source_submit_datetime,
        issue=issue,
    )


def _selected_paid_pair_list(
    day: date, receipts: Sequence[NativeListReceipt], connection: sqlite3.Connection
) -> tuple[NativeListReceipt, list[dict[str, Any]]] | None:
    projection = project_document_list([r.decoded() for r in receipts])
    source = projection.selected_receipt
    if projection.error is not None or source is None or projection.native_payload is None:
        return None
    projected = connection.execute(
        "SELECT selected_receipt_id,selected_received_at_utc "
        "FROM edinet_document_lists WHERE doc_date=?",
        (day.isoformat(),),
    ).fetchone()
    if (
        projected is None
        or projected[0] != source.receipt_id
        or projected[1] is None
        or datetime.fromisoformat(projected[1]) != source.received_at
    ):
        return None
    return (
        next(r for r in receipts if r.receipt_id == source.receipt_id),
        projection.native_payload["results"],
    )


def _paid_pair_original_row(rows: Sequence[dict[str, Any]], doc_id: str) -> bool:
    raw = [r for r in rows if r.get("docID") == doc_id]
    return (
        len(raw) == 1
        and raw[0].get("currentReportReason") == "第19条第2項第4号"
        and raw[0].get("formCode") == "053000"
        and raw[0].get("ordinanceCode") == "010"
    )


def _usable_paid_pair_correction(row: dict[str, Any]) -> bool:
    return (
        row.get("docTypeCode") == "190"
        and isinstance(row.get("docID"), str)
        and isinstance(row.get("parentDocID"), str)
        and row.get("docInfoEditStatus") == "0"
        and is_usable_filing_status(
            row.get("legalStatus"), row.get("disclosureStatus"), row.get("withdrawalStatus")
        )
    )


def _paid_pair_correction(
    row: dict[str, Any],
    selected: tuple[NativeListReceipt, list[dict[str, Any]]],
    doc_id: str,
    ticker: str,
    edinet_code: str,
) -> tuple[datetime, NativeListReceipt, str] | None:
    receipt, rows = selected
    raw = [r for r in rows if r.get("docID") == row.get("docID")]
    if len(raw) != 1:
        return None
    candidate = raw[0]
    if (
        not _usable_paid_pair_correction(candidate)
        or candidate.get("parentDocID") != doc_id
        or candidate.get("edinetCode") != edinet_code
        or row.get("edinetCode") != edinet_code
        or not isinstance(candidate.get("submitDateTime"), str)
        or candidate.get("submitDateTime") != row.get("submitDateTime")
    ):
        return None
    try:
        submitted = filing_submitted_at(candidate["submitDateTime"])
        if (
            parse_sec_code(candidate.get("secCode")) != ticker
            or parse_sec_code(row.get("secCode")) != ticker
            or submitted.date() != receipt.doc_date
            or submitted > receipt.received_at
        ):
            return None
    except (ValueError, EDINETProviderError):
        return None
    return submitted, receipt, candidate["docID"]


def bind_completed_edinet_capital_reports(
    fixed: EdinetModelInput,
    history: ObservedFilingHistory,
    connection: sqlite3.Connection,
    *,
    tickers: Sequence[str],
    as_of: date,
    cutoff: datetime,
) -> dict[str, tuple[EdinetCompletedOrdinaryReport | EdinetPaidPairCorrectionBarrier, ...]]:
    """Read retained Type 1 candidates; a proved linked correction is uncertainty only."""
    if cutoff.utcoffset() is None or fixed.selected_at > cutoff or history.through != as_of:
        raise ValueError("EDINET paid-pair input clocks differ")
    selected = set(tickers)
    if not selected:
        return {}
    quarantined = {event.target_doc_id for event in history.quarantined}
    corrected = {
        row.get("parentDocID") for row in history.filings if row.get("docTypeCode") == "190"
    }
    corrections: dict[str, list[dict[str, Any]]] = {}
    for row in history.filings:
        if _usable_paid_pair_correction(row):
            corrections.setdefault(row["parentDocID"], []).append(row)
    candidates: dict[date, list[tuple[str, str, str, list[dict[str, Any]]]]] = {}
    archive_keys = fixed.archives.archive_keys
    correction_days: set[date] = set()
    for row in history.filings:
        doc_id = row.get("docID")
        if (
            not isinstance(doc_id, str)
            or row.get("docTypeCode") != "180"
            or (doc_id, 1) not in archive_keys
            or doc_id in quarantined
            or (doc_id in corrected and doc_id not in corrections)
            or row.get("parentDocID") is not None
            or row.get("docInfoEditStatus") != "0"
            or not is_usable_filing_status(
                row.get("legalStatus"), row.get("disclosureStatus"), row.get("withdrawalStatus")
            )
        ):
            continue
        try:
            ticker = parse_sec_code(row.get("secCode"))
        except EDINETProviderError:
            continue
        edinet_code = row.get("edinetCode")
        if ticker not in selected or not isinstance(edinet_code, str):
            continue
        metadata = fixed.archives.metadata(doc_id, 1)
        assert metadata is not None
        if (
            metadata.received_at_utc is None
            or metadata.received_at_utc > cutoff
            or metadata.received_at_utc.astimezone(JST).date() > as_of
        ):
            continue
        linked = corrections.get(doc_id, [])
        candidates.setdefault(date.fromisoformat(str(row["doc_date"])), []).append(
            (doc_id, ticker, edinet_code, linked)
        )
        correction_days.update(date.fromisoformat(str(item["doc_date"])) for item in linked)
    if not candidates:
        return {}
    by_day: dict[date, list[NativeListReceipt]] = {}
    for receipt in fixed.lists.iter_receipts(set(candidates) | correction_days):
        if receipt.received_at <= cutoff and receipt.received_at.astimezone(JST).date() <= as_of:
            by_day.setdefault(receipt.doc_date, []).append(receipt)
    chosen_lists = {
        day: selected_list
        for day, receipts in by_day.items()
        if (selected_list := _selected_paid_pair_list(day, receipts, connection)) is not None
    }
    result: dict[str, list[EdinetCompletedOrdinaryReport | EdinetPaidPairCorrectionBarrier]] = {}
    for day, rows in sorted(candidates.items()):
        current = chosen_lists.get(day)
        if current is None:
            continue
        chosen, raw = current
        for doc_id, ticker, edinet_code, linked in rows:
            metadata = fixed.archives.metadata(doc_id, 1)
            assert metadata is not None
            correction: tuple[datetime, NativeListReceipt, str] | None = None
            if not linked:
                if not _paid_pair_original_row(raw, doc_id):
                    continue
                origins = [chosen]
            else:
                witnesses = []
                for row in linked:
                    correction_list = chosen_lists.get(date.fromisoformat(str(row["doc_date"])))
                    if correction_list is None:
                        continue
                    proof = _paid_pair_correction(row, correction_list, doc_id, ticker, edinet_code)
                    if proof is None:
                        continue
                    # The chosen list may be a refresh of a correction already
                    # observed earlier. Use its first exact retained witness.
                    for earlier in sorted(
                        by_day[proof[1].doc_date],
                        key=lambda receipt: (receipt.received_at, receipt.receipt_id),
                    ):
                        if earlier.received_at >= proof[1].received_at:
                            break
                        projection = project_document_list([earlier.decoded()])
                        if projection.error is not None or projection.native_payload is None:
                            continue
                        first = _paid_pair_correction(
                            row,
                            (earlier, projection.native_payload["results"]),
                            doc_id,
                            ticker,
                            edinet_code,
                        )
                        if first is not None:
                            proof = first
                            break
                    witnesses.append(proof)
                # A historical original is uncertainty, not an accepted corrected count.
                # Only an original retained before the first linked correction observation
                # can prevent an already observed barrier from disappearing.
                if not witnesses:
                    continue
                correction = max(
                    witnesses, key=lambda item: (item[0], item[1].received_at, item[2])
                )
                first_observation = min(item[1].received_at for item in witnesses)
                if (
                    metadata.received_at_utc is None
                    or metadata.received_at_utc >= first_observation
                ):
                    continue
                origins = []
                for receipt in sorted(
                    by_day[day], key=lambda r: (r.received_at, r.receipt_id), reverse=True
                ):
                    if receipt.received_at >= first_observation:
                        continue
                    projected = project_document_list([receipt.decoded()])
                    if (
                        projected.error is None
                        and projected.native_payload is not None
                        and _paid_pair_original_row(projected.native_payload["results"], doc_id)
                    ):
                        origins.append(receipt)
                if not origins:
                    continue
            archive = NativeArchive(metadata, fixed.archives.read_xbrl_zip(doc_id))
            for origin in origins:
                try:
                    report = read_completed_ordinary_capital_report(
                        origin, archive, as_of=as_of, known_at=cutoff
                    )
                except SourceFormatError:
                    continue
                if (
                    report.ticker != ticker
                    or report.edinet_code != edinet_code
                    or report.after_as_of(as_of)
                ):
                    continue
                if correction is None:
                    result.setdefault(ticker, []).append(report)
                else:
                    submitted, receipt, correction_doc_id = correction
                    if submitted < report.submitted_at:
                        continue
                    result.setdefault(ticker, []).append(
                        EdinetPaidPairCorrectionBarrier(
                            ticker=report.ticker,
                            edinet_code=report.edinet_code,
                            doc_id=report.doc_id,
                            original_submitted_at=report.submitted_at,
                            original_completed_on=report.completed_on,
                            original_list_receipt_id=report.list_receipt_id,
                            original_list_received_at=report.list_received_at,
                            original_list_sha256=report.list_sha256,
                            original_archive_sha256=report.archive_sha256,
                            original_archive_received_at=report.archive_received_at,
                            correction_doc_id=correction_doc_id,
                            correction_submitted_at=submitted,
                            correction_list_receipt_id=receipt.receipt_id,
                            correction_list_received_at=receipt.received_at,
                            correction_list_sha256=hashlib.sha256(receipt.body_gzip).hexdigest(),
                        )
                    )
                break
    return {
        ticker: tuple(sorted(rows, key=lambda row: (row.effective_date, row.doc_id)))
        for ticker, rows in result.items()
    }


_EXCHANGE_NOTE = (
    "jpcrp_cor:NotesSignificantEventsAfterReportingPeriodConsolidatedFinancialStatementsTextBlock"
)
_EXCHANGE_NOTE_CONTEXT = "CurrentYearDuration"
_EXCHANGE_DAY = r"20[0-9]{2}年[0-9]{1,2}月[0-9]{1,2}日"


def _note_text(value: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", value)).replace("\u2212", "-")


def _note_day(value: str) -> date:
    year, month, day = value.rstrip("日").replace("年", "-").replace("月", "-").split("-")
    return date(int(year), int(month), int(day))


def _existing_group_contract(
    text: str, *, action: CompletedStockExchange
) -> tuple[date, str] | None:
    """Exact retained signed contract note, not an ownership or accounting-flag inference."""
    text = _note_text(text)
    parent, child = map(
        re.escape, map(_note_text, (action.parent_legal_name, action.child_legal_name))
    )
    heading = r"\(重要な後発事象\)\(株式交換契約の締結\)"
    party = r"\(以下「([^」]+)」といいます。\)"
    names = re.match(heading + parent + party + "及び" + child + party + "は、", text)
    if names is None:
        return None
    parent_alias, child_alias = names.groups()
    p, c = map(re.escape, (parent_alias, child_alias))
    role = (
        p
        + r"を株式交換完全親会社、"
        + c
        + r"を株式交換完全子会社とする株式交換\(以下「本株式交換」といいます。\)"
    )
    agreement = re.match(
        r"("
        + _EXCHANGE_DAY
        + r")開催の取締役会において、"
        + role
        + r"を行うことを決議し、("
        + _EXCHANGE_DAY
        + r")付で株式交換契約を締結いたしました。",
        text[names.end() :],
    )
    purpose = re.findall(r"1\.本株式交換の目的(.*?)2\.本株式交換の要旨", text)
    schedule = re.findall(
        r"2\.本株式交換の要旨\(1\)本株式交換の日程(.*?)\(2\)本株式交換の方式", text
    )
    relationship = f"{parent_alias}は{child_alias}を連結子会社としております。"
    if (
        agreement is None
        or len(purpose) != 1
        or len(schedule) != 1
        or purpose[0].count(relationship) != 1
    ):
        return None
    contracts = re.findall(
        r"株式交換契約締結日(" + _EXCHANGE_DAY + r")(" + _EXCHANGE_DAY + r")", schedule[0]
    )
    effective = re.findall(
        r"本株式交換の効力発生日(" + _EXCHANGE_DAY + r")\(予定\)(" + _EXCHANGE_DAY + r")\(予定\)",
        schedule[0],
    )
    if len(contracts) != 1 or len(effective) != 1:
        return None
    try:
        contract = _note_day(agreement[1])
        if (
            _note_day(agreement[2]) != contract
            or any(_note_day(value) != contract for value in contracts[0])
            or any(_note_day(value) != action.effective_date for value in effective[0])
        ):
            return None
    except ValueError:
        return None
    return contract, relationship


def bind_existing_consolidated_exchanges(
    actions: Sequence[CompletedCapitalAction],
    record: EdinetMetricRecord | None,
    archives: FixedEdinetArchives | None,
    *,
    cutoff: datetime,
    as_of: date,
    preceding_annual: Filing | None = None,
    preceding_period: tuple[date, date] | None = None,
) -> tuple[CompletedCapitalAction, ...]:
    """Bind a same-event prior-group note only to an independently completed exchange."""
    if cutoff.utcoffset() is None:
        raise ValueError("EDINET cutoff must be timezone-aware")
    if record is None or archives is None or record.consolidation_basis != "consolidated":
        return tuple(actions)
    unresolved = tuple(
        action
        for action in actions
        if isinstance(action, CompletedStockExchange)
        and action.ticker == record.ticker
        and action.new_consolidation is None
        and not action.after_as_of(as_of)
        and action.received_at <= cutoff
        and not any(
            isinstance(other, CompletedStockExchange)
            and other.legal_event_identity == action.legal_event_identity
            and other.new_consolidation is not None
            for other in actions
        )
    )
    if not unresolved:
        return tuple(actions)
    if record.document_type == "120":
        if not (
            record.source_doc_id
            and record.source_submit_datetime
            and record.source_period_start
            and record.source_period_end
        ):
            return tuple(actions)
        doc_id = record.source_doc_id
        try:
            submitted = filing_submitted_at(record.source_submit_datetime)
        except ValueError:
            return tuple(actions)
        period = record.source_period_start, record.source_period_end
        pinned = None
    elif (
        record.document_type == "160"
        and preceding_annual is not None
        and preceding_period is not None
    ):
        doc_id, submitted = preceding_annual.doc_id, preceding_annual.submitted_at
        period = preceding_period
        pinned = preceding_annual
    else:
        return tuple(actions)
    eligible = tuple(
        a
        for a in unresolved
        if period[1] < a.effective_date and submitted.astimezone(JST).date() < a.effective_date
    )
    receipt = archives.metadata(doc_id, 5)
    if (
        not eligible
        or receipt is None
        or receipt.received_at_utc is None
        or (
            receipt.received_at_utc > cutoff
            or receipt.received_at_utc.astimezone(JST).date() > as_of
        )
    ):
        return tuple(actions)
    try:
        source = read_selected_edinet_fields(
            record.ticker,
            SelectedEdinetResearchReader(archives, doc_id),
            doc_id=doc_id,
            document_type="120",
            submitted_at=submitted,
            expected_period=period,
            basis="consolidated",
            cutoff=cutoff,
            requests=((_EXCHANGE_NOTE, _EXCHANGE_NOTE_CONTEXT),),
            pinned_source=pinned,
        )
    except (EDINETProviderError, LakePublishError, OSError, ValueError):
        # Optional corroboration must not convert an unavailable original into
        # a fact or prevent the existing unknown-scope generation.
        return tuple(actions)
    if source is None:
        return tuple(actions)
    fields = source.get("fields")
    if not isinstance(fields, list) or len(fields) != 1 or not isinstance(fields[0], dict):
        return tuple(actions)
    field = fields[0]
    rows = field.get("rows")
    if (
        field.get("source_concept") != _EXCHANGE_NOTE
        or field.get("source_context") != _EXCHANGE_NOTE_CONTEXT
        or not isinstance(rows, list)
        or len(rows) != 1
        or not isinstance(rows[0], dict)
        or rows[0].get("unit_id") != "－"
        or not isinstance((raw := rows[0].get("raw_value")), str)
    ):
        return tuple(actions)
    replacements = {}
    for action in eligible:
        evidence = _existing_group_contract(raw, action=action)
        if evidence is None:
            continue
        contract, relationship = evidence
        if not period[1] < contract <= submitted.astimezone(JST).date():
            continue
        replacements[action] = replace(
            action,
            new_consolidation=False,
            existing_consolidation_evidence=ExistingConsolidationEvidence(
                source_doc_id=doc_id,
                source_archive_sha256=receipt.sha256,
                source_submitted_at=submitted,
                source_received_at=receipt.received_at_utc,
                source_concept=_EXCHANGE_NOTE,
                source_context=_EXCHANGE_NOTE_CONTEXT,
                source_value_sha256=hashlib.sha256(raw.encode()).hexdigest(),
                source_period_start=period[0],
                source_period_end=period[1],
                contract_on=contract,
                planned_effective_on=action.effective_date,
                reported_relationship=relationship,
            ),
        )
    return tuple(
        replacements.get(action, action) if isinstance(action, CompletedStockExchange) else action
        for action in actions
    )


def _key(kind: str, digest: str) -> str:
    return INPUT_PREFIX + kind + "/" + digest + ".json"


def _read_if_present(store: ObjectStore, key: str, digest: str) -> bytes | None:
    # 固定データは、同じ GET の本文とメタデータを照合すればよい。
    if isinstance(store, ObjectMetadataReader):
        response = store.get_bytes_with_metadata(key)
        if response is None:
            return None
        payload, metadata = response
    else:
        before = store.head(key)
        if before is None:
            return None
        metadata = before
        payload = store.get_bytes(key)
    if (
        metadata.metadata.get("sha256") != digest
        or len(payload) != metadata.size
        or hashlib.sha256(payload).hexdigest() != digest
    ):
        raise LakePublishError("fixed EDINET input failed integrity")
    return payload


def _read(store: ObjectStore, kind: str, digest: str) -> bytes:
    payload = _read_if_present(store, _key(kind, digest), digest)
    if payload is None:
        raise LakePublishError("fixed EDINET input is unavailable")
    return payload


def _retain(store: ObjectStore, kind: str, value: dict[str, Any]) -> str:
    payload = canonical_json(value).encode()
    digest = hashlib.sha256(payload).hexdigest()
    key = _key(kind, digest)
    retained = _read_if_present(store, key, digest)
    if retained is None:
        with tempfile.TemporaryDirectory(prefix=".edinet-input-") as temporary:
            path = Path(temporary) / "input.json"
            path.write_bytes(payload)
            try:
                store.put_file(
                    key,
                    path,
                    sha256=digest,
                    content_md5=base64.b64encode(
                        hashlib.md5(payload, usedforsecurity=False).digest()
                    ).decode(),
                    content_type="application/json",
                    if_none_match=True,
                )
            except LakePublishError:
                # A lost acknowledgement only succeeds when these exact bytes survived.
                retained = _read_if_present(store, key, digest)
                if retained is None:
                    raise
            else:
                retained = _read(store, kind, digest)
    if retained != payload:
        raise LakePublishError("fixed EDINET input conflicts with retained bytes")
    return digest


def _validate_receipt_clocks(
    list_receipts: Sequence[dict[str, str]], archives: FixedEdinetArchives, selected_at: datetime
) -> None:
    for receipt in list_receipts:
        if datetime.fromisoformat(receipt["received_at_utc"]) > selected_at:
            raise ValueError("EDINET list receipt is later than its selection")
    for doc_id, source_type in archives.archive_keys:
        metadata = archives.metadata(doc_id, source_type)
        assert metadata is not None
        if metadata.stored_on > selected_at.date() or (
            metadata.received_at_utc is not None and metadata.received_at_utc > selected_at
        ):
            raise ValueError("EDINET archive receipt is later than its selection")


def retain_edinet_input(
    store: ObjectStore,
    lists: FixedEdinetLists,
    archives: FixedEdinetArchives,
    *,
    selected_at: datetime,
) -> InputSnapshot:
    """Retain metadata only; the two owners need not have matching receipt clocks."""
    if selected_at.utcoffset() is None:
        raise ValueError("EDINET selection clock requires a timezone")
    selected_at = selected_at.astimezone(UTC)
    _validate_receipt_clocks(lists.value()["receipts"], archives, selected_at)
    selection = _Selection(
        list_sha256=_retain(store, "lists", lists.value()),
        archive_sha256=_retain(store, "archives", archives.value()),
        selected_at=selected_at,
    )
    descriptor = _Descriptor(
        selection_sha256=_retain(store, "selections", selection.model_dump(mode="json"))
    ).model_dump(mode="json")
    digest = hashlib.sha256(canonical_json(descriptor).encode()).hexdigest()
    return InputSnapshot(
        kind="native_l1", reference="edinet-" + digest, sha256=digest, descriptor=descriptor
    )


def _read_selection(saved: InputSnapshot, read: Callable[[str, str], bytes]) -> _Selection:
    saved = InputSnapshot.model_validate(vars(saved))
    if saved.kind != "native_l1" or saved.reference != "edinet-" + saved.sha256:
        raise ValueError("a digest-verified native EDINET input is required")
    descriptor = _Descriptor.model_validate(saved.descriptor)
    return _Selection.model_validate_json(read("selections", descriptor.selection_sha256))


def same_edinet_membership(
    store: ObjectStore, previous: InputSnapshot, current: EdinetModelInput
) -> bool:
    """Selection clocks differ on every freeze; the two native heads determine membership."""
    selection = _read_selection(previous, partial(_read, store))
    return (
        selection.list_sha256 == current.lists.identity
        and selection.archive_sha256 == current.archives.identity
    )


def _validate_fixed_heads(
    selection: _Selection, list_body: bytes, archives: FixedEdinetArchives
) -> None:
    if (
        hashlib.sha256(list_body).hexdigest() != selection.list_sha256
        or archives.identity != selection.archive_sha256
    ):
        raise ValueError("fixed EDINET heads are not canonical")
    _validate_receipt_clocks(json.loads(list_body)["receipts"], archives, selection.selected_at)


def read_edinet_input(store: ObjectStore, saved: InputSnapshot) -> EdinetModelInput:
    """現行head・L2・提供元の再取得に頼らず、保持済みobjectから組と時計を復元する。"""
    selection = _read_selection(saved, partial(_read, store))
    lists = FixedEdinetLists(store, _read(store, "lists", selection.list_sha256))
    archives = FixedEdinetArchives(store, _read(store, "archives", selection.archive_sha256))
    _validate_fixed_heads(selection, lists.body(), archives)
    return EdinetModelInput(saved, lists, archives, selection.selected_at)


@dataclass(frozen=True, slots=True)
class LocalEdinetResearchInput:
    """The fixed archive index and clock used by cash/source-field research."""

    archives: FixedEdinetArchives
    selected_at: datetime


@dataclass(frozen=True, slots=True)
class _LocalEdinetBytes:
    root: Path

    def get_bytes(self, key: str) -> bytes:
        # Keys are built by the fixed descriptor and archive owners from validated digests.
        path = (self.root / key).resolve()
        if not path.is_relative_to(self.root):
            raise LakePublishError("local EDINET object escapes the mirror")
        return path.read_bytes()

    def read_fixed(self, kind: str, digest: str) -> bytes:
        payload = self.get_bytes(_key(kind, digest))
        if hashlib.sha256(payload).hexdigest() != digest:
            raise LakePublishError("fixed EDINET input failed integrity")
        return payload


def read_local_edinet_research_input(
    mirror: Path, saved: InputSnapshot
) -> LocalEdinetResearchInput:
    """Read fixed retained bytes only, never a mutable local or remote head."""
    source = _LocalEdinetBytes(mirror.resolve())
    selection = _read_selection(saved, source.read_fixed)
    list_body = canonical_list_head_bytes(source.read_fixed("lists", selection.list_sha256))
    archives = FixedEdinetArchives(source, source.read_fixed("archives", selection.archive_sha256))
    _validate_fixed_heads(selection, list_body, archives)
    return LocalEdinetResearchInput(archives, selection.selected_at)
