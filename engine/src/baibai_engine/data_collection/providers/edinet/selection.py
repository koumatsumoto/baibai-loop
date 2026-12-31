"""Pure EDINET filing candidate selection from native document evidence."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from datetime import date
from typing import Any

from pydantic import ConfigDict, field_validator
from pydantic.dataclasses import dataclass

from baibai_engine.data_collection.providers.edinet.document_events import (
    QuarantinedDocumentEvent,
    canonicalize_document_events,
    parse_doc_id,
)
from baibai_engine.data_collection.providers.edinet.fields import (
    coalesce_field,
    document_period,
    explicit_document_period,
    filing_submitted_at,
    is_usable_filing_status,
    parse_sec_code,
    text_or_none,
)
from baibai_engine.primitives.stocks import normalize_ticker

_MODEL_CONFIG = ConfigDict(strict=True, arbitrary_types_allowed=False)


TARGET_DOC_TYPE_CODES = frozenset({"120", "130", "140", "150", "160", "170"})


CORRECTION_DOC_TYPE_CODES = frozenset({"130", "150", "170"})


@dataclass(frozen=True, slots=True, config=_MODEL_CONFIG)
class EdinetDocumentCandidate:
    ticker: str
    doc_id: str
    doc_type_code: str
    submit_datetime: str | None = None
    period_start: date | None = None
    period_end: date | None = None
    source_document_revision: str | None = None
    independent_period_start: date | None = None
    # Exact original HY parent and issuer, for a corrected statement date only.
    hy_amendment_parent: tuple[str, str] | None = None

    @field_validator("ticker", mode="before")
    @classmethod
    def _normalize_ticker_field(cls, value: str) -> str:
        return normalize_ticker(value)


@dataclass(frozen=True, slots=True, config=_MODEL_CONFIG)
class DocumentSelection:
    """Selected filings plus operation rows quarantined without an origin filing.

    EDINET lists an edit or withdrawal on the day it happens. Retained origins
    outside the candidate window still resolve those operations. If the origin
    is genuinely absent, the structured quarantine keeps the event identity and
    any usable ticker visible so extraction can fail-close that ticker without
    letting one external inconsistency stop the whole batch.
    """

    candidates: dict[str, EdinetDocumentCandidate]
    quarantined_events: tuple[QuarantinedDocumentEvent, ...] = ()


def select_document_candidates(
    documents: Sequence[Mapping[str, Any]],
    *,
    origin_start: date | None = None,
) -> DocumentSelection:
    """Select the latest usable EDINET CSV-capable filing per ticker."""
    return select_folded_candidates(
        *canonicalize_document_events(documents, origin_start=origin_start)
    )


def select_folded_candidates(
    folded: Sequence[Mapping[str, Any]], quarantined: tuple[QuarantinedDocumentEvent, ...]
) -> DocumentSelection:
    candidates: dict[str, EdinetDocumentCandidate] = {}
    hy_roots = {
        str(coalesce_field(document, "docID", "doc_id")): document
        for document in folded
        if text_or_none(coalesce_field(document, "docTypeCode", "doc_type_code")) == "160"
        and text_or_none(coalesce_field(document, "parentDocID", "parent_doc_id")) is None
    }
    for document in folded:
        raw_doc_id = coalesce_field(document, "docID", "doc_id")
        raw_type = text_or_none(coalesce_field(document, "docTypeCode", "doc_type_code"))
        if raw_doc_id is None or raw_type not in TARGET_DOC_TYPE_CODES:
            continue
        if text_or_none(coalesce_field(document, "csvFlag", "csv_flag")) != "1":
            continue
        if text_or_none(coalesce_field(document, "xbrlFlag", "xbrl_flag")) != "1":
            continue
        if _is_unusable_status(document):
            continue
        doc_id = parse_doc_id(raw_doc_id)
        raw_sec_code = coalesce_field(document, "secCode", "sec_code")
        if text_or_none(raw_sec_code) is None:
            continue
        ticker = parse_sec_code(raw_sec_code)
        period_start, period_end = document_period(document)
        independent_period = (
            explicit_document_period(document)
            if raw_type not in CORRECTION_DOC_TYPE_CODES
            and text_or_none(coalesce_field(document, "parentDocID", "parent_doc_id")) is None
            else None
        )
        hy_amendment_parent = (
            _qualified_hy_amendment_parent(document, hy_roots, period_start, period_end)
            if raw_type == "170"
            else None
        )
        candidate = EdinetDocumentCandidate(
            ticker=ticker,
            doc_id=doc_id,
            doc_type_code=raw_type,
            submit_datetime=text_or_none(coalesce_field(document, "submitDateTime")),
            period_start=period_start,
            period_end=period_end,
            source_document_revision=_source_document_revision(
                document, hy_amendment_parent=hy_amendment_parent
            ),
            independent_period_start=independent_period[0] if independent_period else None,
            hy_amendment_parent=hy_amendment_parent,
        )
        current = candidates.get(ticker)
        if current is None or _document_sort_key(candidate) > _document_sort_key(current):
            candidates[ticker] = candidate
    return DocumentSelection(candidates=candidates, quarantined_events=quarantined)


def _qualified_hy_amendment_parent(
    document: Mapping[str, Any],
    roots: Mapping[str, Mapping[str, Any]],
    period_start: date | None,
    period_end: date | None,
) -> tuple[str, str] | None:
    parent_id = text_or_none(coalesce_field(document, "parentDocID", "parent_doc_id"))
    parent = roots.get(parent_id or "")
    issuer = text_or_none(coalesce_field(document, "edinetCode", "edinet_code"))
    sec_code = text_or_none(coalesce_field(document, "secCode", "sec_code"))
    if (
        parent_id is None
        or parent is None
        or _is_unusable_status(parent)
        or not issuer
        or not sec_code
        or issuer != text_or_none(coalesce_field(parent, "edinetCode", "edinet_code"))
        or sec_code != text_or_none(coalesce_field(parent, "secCode", "sec_code"))
        or period_start is None
        or period_end is None
        or explicit_document_period(parent) != (period_start, period_end)
    ):
        return None
    # Require the explicit submitted minutes of the original and amendment.
    original_stamp = text_or_none(coalesce_field(parent, "submitDateTime", "submit_datetime"))
    correction_stamp = text_or_none(coalesce_field(document, "submitDateTime", "submit_datetime"))
    if not original_stamp or not correction_stamp:
        return None
    try:
        original, correction = (
            filing_submitted_at(stamp) for stamp in (original_stamp, correction_stamp)
        )
    except ValueError:
        return None
    if (
        original >= correction
        or period_end > original.date()
        or original.strftime("%Y-%m-%d %H:%M") != original_stamp
        or correction.strftime("%Y-%m-%d %H:%M") != correction_stamp
    ):
        return None
    return parent_id, issuer


def metric_event_may_affect_current(
    event: QuarantinedDocumentEvent, candidate: EdinetDocumentCandidate | None
) -> bool:
    """An explicitly older metadata edit cannot displace a distinct current original."""
    # EDINET API v2 §3-1-6 describes the changed metadata, not a new filing.
    # Never infer a period from the edit date or a title; preserve current
    # corrections, withdrawals, suspension and unknown/overlapping periods.
    return not (
        candidate is not None
        and event.ticker == candidate.ticker
        and event.document_type in TARGET_DOC_TYPE_CODES
        and event.target_doc_id is not None
        and event.target_doc_id != candidate.doc_id
        and event.edited_period_end is not None
        and candidate.independent_period_start is not None
        and event.edited_period_end < candidate.independent_period_start.isoformat()
    )


def _source_document_revision(
    document: Mapping[str, Any], *, hy_amendment_parent: tuple[str, str] | None = None
) -> str:
    """Identify the canonical EDINET document state that drives extraction."""
    field_aliases = {
        "doc_id": ("docID", "doc_id"),
        "security_code": ("secCode", "sec_code"),
        "document_type_code": ("docTypeCode", "doc_type_code"),
        "csv_flag": ("csvFlag", "csv_flag"),
        "xbrl_flag": ("xbrlFlag", "xbrl_flag"),
        "legal_status": ("legalStatus", "legal_status"),
        "disclosure_status": ("disclosureStatus", "disclosure_status"),
        "withdrawal_status": ("withdrawalStatus", "withdrawal_status"),
        "edit_status": ("docInfoEditStatus", "doc_info_edit_status"),
        "parent_doc_id": ("parentDocID", "parent_doc_id"),
        "operation_datetime": ("opeDateTime", "operation_datetime"),
        "submit_datetime": ("submitDateTime", "submit_datetime"),
        "description": ("docDescription", "description"),
        "period_start": ("periodStart", "period_start"),
        "period_end": ("periodEnd", "period_end"),
        "sequence_number": ("seqNumber", "sequence_number"),
    }
    payload: dict[str, object] = {
        name: next(
            (
                str(document[alias]).strip()
                for alias in aliases
                if document.get(alias) not in (None, "")
            ),
            None,
        )
        for name, aliases in field_aliases.items()
    }
    if hy_amendment_parent is not None:
        # Invalidate reuse if the selected parent/issuer proof later changes.
        payload["qualified_hy_amendment_parent"] = hy_amendment_parent
    encoded = json.dumps(
        payload,
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _is_unusable_status(document: Mapping[str, Any]) -> bool:
    return not is_usable_filing_status(
        coalesce_field(document, "legalStatus", "legal_status"),
        coalesce_field(document, "disclosureStatus", "disclosure_status"),
        coalesce_field(document, "withdrawalStatus", "withdrawal_status"),
    )


def _document_sort_key(
    candidate: EdinetDocumentCandidate,
) -> tuple[int, date, int, date, int, str, int, str]:
    correction = 1 if candidate.doc_type_code in CORRECTION_DOC_TYPE_CODES else 0
    return (
        1 if candidate.period_end is not None else 0,
        candidate.period_end or date.min,
        1 if candidate.period_start is not None else 0,
        candidate.period_start or date.min,
        # Interim metadata can describe the whole fiscal year. For a known
        # window, a late interim correction must not replace annual statements.
        # Missing or invalid metadata cannot establish that window.
        int(
            candidate.doc_type_code in {"120", "130"}
            and candidate.period_start is not None
            and candidate.period_end is not None
            and candidate.period_start < candidate.period_end
        ),
        candidate.submit_datetime or "",
        correction,
        candidate.doc_id,
    )
