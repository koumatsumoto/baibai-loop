"""Exact local EDINET Type 1 form/issuer/filing-context source boundary."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from baibai_engine.data_collection.providers.edinet.archive_native import NativeArchive
from baibai_engine.data_collection.providers.edinet.fields import (
    filing_submitted_at,
    is_usable_filing_status,
    parse_sec_code,
)
from baibai_engine.data_collection.providers.edinet.list_native import NativeListReceipt
from baibai_engine.data_collection.providers.edinet.list_projection import decode_list_response
from baibai_engine.data_collection.providers.edinet.models import EDINETProviderError
from baibai_engine.machine_analysis.observations.financials.edinet_facts.xbrl import (
    XSI,
    Instance,
    SourceFormatError,
    read_instance,
    xml_root,
)

if TYPE_CHECKING:
    from xml.etree.ElementTree import Element  # nosec B405 -- type only

_JST = ZoneInfo("Asia/Tokyo")
_CONTEXT = "FilingDateInstant"


def compact_text(text: str) -> str:
    return "".join(unicodedata.normalize("NFKC", text).split())


def element_text(element: Element) -> str:
    return compact_text("".join(element.itertext()))


def text_block_fragment(value: str) -> Element:
    # Escaped XHTML is a second XML document. Use the same bounded, DTD-free parser.
    return xml_root(("<root>" + value + "</root>").encode("utf-8"))[0]


@dataclass(frozen=True, slots=True)
class ExplicitReportForm:
    """Form-specific constants for an explicit original or linked correction read."""

    doc_type: str
    form_code: str
    correction_type: str
    error_prefix: str
    expected_reason: str | None = None

    def security_code(self, value: object) -> str:
        try:
            return parse_sec_code(value)
        except EDINETProviderError as exc:
            raise SourceFormatError(self.error_prefix + "_security_identity_invalid") from exc

    def source(
        self,
        receipt: NativeListReceipt,
        archive: NativeArchive,
        as_of: date,
        known_at: datetime,
        *,
        parent_doc_id: str | None = None,
        linked_correction_doc_id: str | None = None,
    ) -> tuple[str, str, datetime]:
        meta = archive.metadata
        received = meta.received_at_utc
        if (
            known_at.utcoffset() is None
            or as_of > known_at.astimezone(_JST).date()
            or received is None
            or received > known_at
            or receipt.received_at > known_at
            or meta.source_type != 1
        ):
            raise SourceFormatError(self.error_prefix + "_source_time_or_type_invalid")
        rows = decode_list_response(receipt.decoded().body, doc_date=receipt.doc_date)[1]
        matched = [row for row in rows if row.get("docID") == meta.doc_id]
        if len(matched) != 1:
            raise SourceFormatError(self.error_prefix + "_list_identity_missing_or_ambiguous")
        row = matched[0]
        if (
            row.get("docTypeCode") != self.doc_type
            or row.get("ordinanceCode") != "010"
            or row.get("formCode") != self.form_code
            or (
                self.expected_reason is not None
                and row.get("currentReportReason") != self.expected_reason
            )
            or row.get("parentDocID") != parent_doc_id
            or row.get("docInfoEditStatus") != "0"
            or row.get("xbrlFlag") != "1"
            or not is_usable_filing_status(
                row.get("legalStatus"), row.get("disclosureStatus"), row.get("withdrawalStatus")
            )
        ):
            raise SourceFormatError(self.error_prefix + "_list_source_unsupported")
        if any(
            other.get("parentDocID") == meta.doc_id
            and (
                other.get("withdrawalStatus") == "1"
                or (
                    other.get("docTypeCode") == self.correction_type
                    and other.get("docID") != linked_correction_doc_id
                )
            )
            for other in rows
        ):
            raise SourceFormatError(self.error_prefix + "_known_correction_or_withdrawal")
        ticker = self.security_code(row.get("secCode"))
        edinet, submitted_value = row.get("edinetCode"), row.get("submitDateTime")
        if not isinstance(edinet, str) or not re.fullmatch(r"E[0-9]{5}", edinet):
            raise SourceFormatError(self.error_prefix + "_issuer_identity_missing")
        if not isinstance(submitted_value, str):
            raise SourceFormatError(self.error_prefix + "_submission_unknown")
        submitted = filing_submitted_at(submitted_value)
        if (
            submitted.date() != receipt.doc_date
            or submitted.date() > as_of
            or submitted > receipt.received_at
            or submitted > received
        ):
            raise SourceFormatError(self.error_prefix + "_submission_time_mismatch")
        return ticker, edinet, submitted

    def instance(self, archive: NativeArchive, edinet: str, submitted: datetime) -> Instance:
        instance = read_instance(archive.content, include_labels=False)
        context = instance.contexts.get(_CONTEXT)
        if (
            context is None
            or context.issuer_id != edinet + "-000"
            or context.period_start is not None
            or context.period_end != submitted.date().isoformat()
            or context.dimensions
        ):
            raise SourceFormatError(self.error_prefix + "_filing_context_mismatch")
        return instance

    def namespace(self, instance: Instance, prefix: str, taxonomy: str) -> str:
        uri = instance.namespaces.get(prefix, "")
        if not re.fullmatch(
            rf"http://disclosure\.edinet-fsa\.go\.jp/taxonomy/{taxonomy}/[0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}}/{prefix}",
            uri,
        ):
            raise SourceFormatError(self.error_prefix + "_taxonomy_unsupported")
        return uri

    def fact(self, instance: Instance, uri: str, name: str) -> str:
        facts = instance.root.findall(f"{{{uri}}}{name}")
        if (
            len(facts) != 1
            or facts[0].get("contextRef") != _CONTEXT
            or facts[0].get(f"{{{XSI}}}nil") in {"true", "1"}
            or len(facts[0]) != 0
            or not facts[0].text
        ):
            raise SourceFormatError(self.error_prefix + "_fact_absent_or_ambiguous:" + name)
        return facts[0].text or ""
