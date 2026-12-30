"""Native EDINET identity and status decoding, without projection or transport."""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import date, datetime
from typing import Any, NamedTuple
from zoneinfo import ZoneInfo

from baibai_engine.data_collection.providers.edinet.models import EDINETProviderError
from baibai_engine.primitives.stocks import normalize_ticker

_DOC_ID_RE = re.compile(r"S[0-9A-Z]{3,32}")
_ISSUER_REPORT_QNAME_RE = re.compile(
    r"jpcrp[0-9]{6}-(?:asr|ssr)_(E[0-9]{5})-[0-9]{3}:[A-Za-z_][A-Za-z0-9_.-]*"
)


def issuer_code_in_report_qname(qname: str) -> str | None:
    """Recognize the issuer code in an annual/interim report's literal QName."""
    # EDINET issuer taxonomy guideline 4-5-2, not an interpretation of its local name.
    match = _ISSUER_REPORT_QNAME_RE.fullmatch(qname)
    return match[1] if match is not None else None


def safe_error_value(value: object, *, max_length: int = 80) -> str:
    text = str(value)
    sanitized = "".join(
        char if char.isprintable() and char not in "\r\n\t" else "?" for char in text
    )
    if len(sanitized) > max_length:
        sanitized = sanitized[:max_length] + "..."
    return repr(sanitized)


def coalesce_field(record: Mapping[str, Any], *keys: str) -> Any:
    """Return first key with a non-None/non-empty value, preserving legitimate zeros."""
    for key in keys:
        if key not in record:
            continue
        value = record[key]
        if value is None or (isinstance(value, str) and value == ""):
            continue
        return value
    return None


def text_or_none(value: Any) -> str | None:
    if value in (None, ""):
        return None
    return str(value)


def parse_doc_id(value: object) -> str:
    raw = str(value or "").strip()
    if not raw.isascii() or not _DOC_ID_RE.fullmatch(raw.upper()):
        raise ValueError(f"invalid EDINET docID: {safe_error_value(value)}")
    return raw.upper()


def _document_status(document: Mapping[str, Any], name: str, key: str, alias: str) -> str | None:
    value = text_or_none(coalesce_field(document, key, alias))
    if value not in (None, "0", "1", "2") and not (name == "disclosure" and value == "3"):
        raise ValueError(f"unknown EDINET {name} status: {value!r}")
    return value


class DocumentOperation(NamedTuple):
    edit: str | None
    withdrawal: str | None
    disclosure: str | None


def validated_document_operation(document: Mapping[str, Any]) -> DocumentOperation | None:
    """Reject unknown flags, whether the source row is an operation or a filing."""
    _document_status(document, "legal", "legalStatus", "legal_status")
    withdrawal = _document_status(document, "withdrawal", "withdrawalStatus", "withdrawal_status")
    edit = _document_status(document, "edit", "docInfoEditStatus", "doc_info_edit_status")
    disclosure = _document_status(document, "disclosure", "disclosureStatus", "disclosure_status")
    if edit == "1" or withdrawal == "1" or disclosure in {"1", "3"}:
        return DocumentOperation(edit, withdrawal, disclosure)
    return None


def is_usable_filing_status(legal: object, disclosure: object, withdrawal: object) -> bool:
    """Require explicit published, non-withdrawn status; missing flags are unknown."""
    return str(legal) in {"1", "2"} and str(disclosure) == "0" and str(withdrawal) == "0"


def parse_optional_date(value: Any) -> date | None:
    if value in (None, ""):
        return None
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


_DOCUMENT_DESCRIPTION_PERIOD_RE = re.compile(
    r"(\d{4}/\d{2}/\d{2})\s*[－~～-]\s*(\d{4}/\d{2}/\d{2})"
)


def explicit_document_period(document: Mapping[str, Any]) -> tuple[date, date] | None:
    """Require the EDINET period fields, not a date inferred from the title."""
    raw_start = text_or_none(coalesce_field(document, "periodStart", "period_start"))
    raw_end = text_or_none(coalesce_field(document, "periodEnd", "period_end"))
    start = parse_optional_date(raw_start)
    end = parse_optional_date(raw_end)
    if start is None or end is None or start >= end:
        return None
    if raw_start != start.isoformat() or raw_end != end.isoformat():
        return None
    return start, end


def document_period(document: Mapping[str, Any]) -> tuple[date | None, date | None]:
    start = parse_optional_date(coalesce_field(document, "periodStart", "period_start"))
    end = parse_optional_date(coalesce_field(document, "periodEnd", "period_end"))
    if start is not None and end is not None:
        return start, end
    description = text_or_none(coalesce_field(document, "docDescription", "doc_description"))
    fallback_start, fallback_end = _parse_document_description_period(description)
    return start or fallback_start, end or fallback_end


def _parse_document_description_period(value: str | None) -> tuple[date | None, date | None]:
    if not value:
        return None, None
    match = _DOCUMENT_DESCRIPTION_PERIOD_RE.search(value)
    if match is None:
        return None, None
    return (
        _parse_slash_date(match.group(1)),
        _parse_slash_date(match.group(2)),
    )


def _parse_slash_date(value: str) -> date | None:
    try:
        return date.fromisoformat(value.replace("/", "-"))
    except ValueError:
        return None


def parse_sec_code(sec_code: Any) -> str:
    raw = str(sec_code or "").strip()
    if len(raw) == 5:
        if raw[-1] != "0":
            raise EDINETProviderError(
                f"unsupported EDINET secCode suffix: {safe_error_value(sec_code)}"
            )
        raw = raw[:4]
    try:
        return normalize_ticker(raw)
    except ValueError as exc:
        raise EDINETProviderError(f"invalid EDINET secCode: {safe_error_value(sec_code)}") from exc


def filing_submitted_at(submitted: str) -> datetime:
    """Interpret a native submission timestamp in the EDINET disclosure time zone."""
    stamp = datetime.fromisoformat(submitted)
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=ZoneInfo("Asia/Tokyo"))
    return stamp.astimezone(ZoneInfo("Asia/Tokyo"))
