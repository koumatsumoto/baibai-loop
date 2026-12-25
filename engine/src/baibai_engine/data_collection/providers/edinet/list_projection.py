"""Reconstruct one EDINET document list using retained receipts, never prior L2 rows."""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from functools import cache
from itertools import groupby
from math import isfinite
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from baibai_engine.data_collection.providers.edinet.fields import (
    parse_doc_id,
    validated_document_operation,
)
from baibai_engine.data_collection.providers.edinet.receipts import EdinetListReceipt
from baibai_engine.primitives.json import unique_json_object

if TYPE_CHECKING:
    from baibai_engine.data_collection.providers.edinet.list_native import NativeListReceipt

_RETAINED_NATIVE_FIELDS = (
    "secCode",
    "docTypeCode",
    "parentDocID",
    "submitDateTime",
    "docDescription",
    "edinetCode",
    "issuerEdinetCode",
    "subjectEdinetCode",
)
_JST = ZoneInfo("Asia/Tokyo")


@dataclass(frozen=True, slots=True)
class DocumentListProjection:
    doc_date: date
    latest_received_at: datetime
    selected_receipt: EdinetListReceipt | None
    native_payload: dict[str, Any] | None
    documents: tuple[dict[str, Any], ...]
    error: str | None


@dataclass(frozen=True, slots=True)
class FixedEdinetListEvidence:
    """Same-run read of one fixed L1 list head, never a persisted cache."""

    receipts: tuple[NativeListReceipt, ...]
    failed_days: tuple[str, ...]


def project_document_list(receipts: Sequence[EdinetListReceipt]) -> DocumentListProjection:
    if not receipts:
        raise ValueError("EDINET projection requires at least one receipt")
    doc_date = receipts[0].doc_date
    if any(receipt.doc_date != doc_date for receipt in receipts):
        raise ValueError("EDINET projection requires receipts for one requested day")
    if any(receipt.received_at.utcoffset() != timedelta(0) for receipt in receipts):
        raise ValueError("EDINET projection receipt times must be UTC")
    ordered = sorted(receipts, key=lambda receipt: receipt.received_at)
    selected: EdinetListReceipt | None = None
    payload: dict[str, Any] | None = None
    documents: tuple[dict[str, Any], ...] = ()
    observed: dict[tuple[int, str], dict[str, Any]] = {}
    error: str | None = None
    day = doc_date.isoformat()
    for stamp, same_time in groupby(ordered, key=lambda receipt: receipt.received_at):
        group = list(same_time)
        if len(group) > 1 and any(item.body != group[0].body for item in group[1:]):
            error = "EDINET receipt order is ambiguous at the same received time"
            break
        # Identical bytes have identical source meaning. This only chooses a stable
        # provenance reference; UUID order is never treated as acquisition chronology.
        receipt = min(group, key=lambda receipt: receipt.receipt_id)
        # Repeating the last valid body changes its provenance, not the projected rows.
        if selected is not None and receipt.body == selected.body:
            selected = receipt
            error = None
            continue
        try:
            candidate_payload, candidate_documents, keys = decode_list_response(
                receipt.body, doc_date=receipt.doc_date
            )
            for key, projected in zip(keys, candidate_documents, strict=True):
                previous = observed.get(key)
                if previous is not None and _is_unavailable_origin(projected):
                    for field in _RETAINED_NATIVE_FIELDS:
                        if projected.get(field) in (None, "") and field in previous:
                            projected[field] = previous[field]
                projected["doc_date"] = day
        except (ValueError, UnicodeError) as exc:
            error = f"EDINET list projection failed: {type(exc).__name__}: {exc}"
            continue
        selected = receipt
        payload = candidate_payload
        documents = tuple(candidate_documents)
        if stamp != ordered[-1].received_at:
            observed = dict(zip(keys, documents, strict=True))
        error = None
    return DocumentListProjection(
        doc_date=doc_date,
        latest_received_at=ordered[-1].received_at,
        selected_receipt=selected,
        native_payload=payload,
        documents=documents,
        error=error,
    )


def current_list_unavailable(receipts: Sequence[EdinetListReceipt]) -> bool:
    """Recognize the provider's explicit unavailable current-day file, not an empty list."""
    if not receipts:
        return False
    expected = {
        "metadata": {
            "title": "提出された書類を把握するためのAPI",
            "status": "404",
            "message": "Not Found",
        }
    }
    bodies: dict[datetime, bytes] = {}
    for receipt in receipts:
        if receipt.doc_date != receipt.received_at.astimezone(_JST).date():
            return False
        if bodies.setdefault(receipt.received_at, receipt.body) != receipt.body:
            return False
        try:
            if json.loads(receipt.body, object_pairs_hook=unique_json_object) != expected:
                return False
        except (ValueError, UnicodeError):
            return False
    return True


def document_list_rechecker(
    receipts_for: Callable[[date], Sequence[EdinetListReceipt] | None],
) -> Callable[[DocumentListProjection], date | None]:
    """Resolve prior official updates from this pass's receipts only."""

    # Many historical days can share one proof. Only its decoding is independent
    # of the selected historical receipt's clock.
    @cache
    def valid(receipt: EdinetListReceipt) -> bool:
        try:
            decode_list_response(receipt.body, doc_date=receipt.doc_date)
        except (ValueError, UnicodeError):
            return False
        return True

    def rechecked_asof(projection: DocumentListProjection) -> date | None:
        selected = projection.selected_receipt
        if projection.error is not None or selected is None:
            return None
        recheck_day = selected.received_at.astimezone(_JST).date()
        if projection.doc_date >= recheck_day:
            return None
        for receipt in receipts_for(recheck_day) or ():
            if (
                receipt.doc_date == recheck_day
                and receipt.received_at.utcoffset() == timedelta(0)
                and receipt.received_at.astimezone(_JST).date() == recheck_day
                and receipt.received_at < selected.received_at
                and valid(receipt)
            ):
                return recheck_day
        return None

    return rechecked_asof


def _reject_nonfinite_constant(value: str) -> None:
    raise ValueError(f"EDINET response JSON contains nonfinite constant: {value}")


def _parse_finite_float(value: str) -> float:
    parsed = float(value)
    if not isfinite(parsed):
        raise ValueError(f"EDINET response JSON contains nonfinite float: {value}")
    return parsed


def _require_unicode_scalars(value: object) -> None:
    """Reject decoded text that cannot be persisted as SQLite UTF-8."""
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, str):
            if not item.isascii():
                item.encode("utf-8")
        elif isinstance(item, dict):
            pending.extend(item)
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)


def decode_list_response(
    source: bytes | str,
    *,
    doc_date: date,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[tuple[int, str]]]:
    """Validate a list body or its retained JSON projection without inventing a receipt."""
    payload = json.loads(
        source,
        object_pairs_hook=unique_json_object,
        parse_constant=_reject_nonfinite_constant,
        parse_float=_parse_finite_float,
    )
    if not isinstance(payload, dict):
        raise ValueError("EDINET response JSON must be an object")
    # A decoded non-scalar can come from an escape or a UTF-8 surrogate byte.
    # Other JSON byte encodings contain NUL; str itself can hold a raw surrogate.
    if isinstance(source, str):
        source.encode("utf-8")
        if "\\u" in source:
            _require_unicode_scalars(payload)
    elif b"\\u" in source or b"\xed" in source or b"\0" in source:
        _require_unicode_scalars(payload)
    results = payload.get("results")
    if not isinstance(results, list) or any(not isinstance(item, dict) for item in results):
        raise ValueError("EDINET results must be a list of document objects")
    metadata = payload.get("metadata")
    if not isinstance(metadata, dict) or not isinstance(metadata.get("resultset"), dict):
        raise ValueError("EDINET response is missing resultset metadata")
    count = metadata["resultset"].get("count")
    try:
        valid_count = int(str(count))
    except ValueError:
        raise ValueError("EDINET resultset count is invalid") from None
    if valid_count != len(results):
        raise ValueError("EDINET resultset count does not match the result rows")
    if "status" in metadata and str(metadata["status"]) != "200":
        raise ValueError("EDINET metadata status is not successful")
    if "parameter" in metadata:
        parameter = metadata["parameter"]
        if not isinstance(parameter, dict) or parameter.get("date") != doc_date.isoformat():
            raise ValueError("EDINET response date does not match the requested day")
    records = [dict(item) for item in results]
    for record in records:
        validated_document_operation(record)
    keys: list[tuple[int, str]] = []
    sequences: set[int] = set()
    for record in records:
        raw_sequence = record.get("seqNumber")
        if isinstance(raw_sequence, bool):
            raise ValueError("EDINET seqNumber must be a positive integer")
        if isinstance(raw_sequence, int):
            sequence = raw_sequence
        elif isinstance(raw_sequence, str) and raw_sequence.isascii() and raw_sequence.isdecimal():
            sequence = int(raw_sequence)
        else:
            raise ValueError("EDINET seqNumber must be a positive integer")
        if sequence <= 0 or sequence in sequences:
            raise ValueError("EDINET seqNumber must be positive and unique within the list")
        sequences.add(sequence)
        keys.append((sequence, parse_doc_id(record.get("docID"))))
    return payload, records, keys


def _is_unavailable_origin(record: dict[str, Any]) -> bool:
    edit = str(record.get("docInfoEditStatus"))
    withdrawal = str(record.get("withdrawalStatus"))
    disclosure = str(record.get("disclosureStatus"))
    if edit == "1" or withdrawal == "1" or disclosure in {"1", "3"}:
        return False
    return str(record.get("legalStatus")) == "0" or withdrawal == "2"
