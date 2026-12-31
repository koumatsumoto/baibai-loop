"""Fetch an exact public SEC filing index or the native Submissions primary document."""

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from hashlib import sha256
from typing import Literal
from uuid import UUID

from httpx2 import BaseTransport

from baibai_engine.data_collection.providers.sec_edgar import (
    SecEdgarQuery,
    SecEdgarReceipt,
    SecPeriodicSubmissionMetadata,
    _capture_sec_response,
)
from baibai_engine.primitives.json import canonical_json

_ACCESSION = re.compile(r"[0-9]{10}-[0-9]{2}-[0-9]{6}")
_PRIMARY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,199}\.html?")
_SEC_ARCHIVE = "https://www.sec.gov/Archives/edgar/data/"


@dataclass(frozen=True, slots=True)
class SecFilingDocumentQuery:
    issuer_cik: str
    accession: str
    primary_document: str | None = None  # absent means the official filing detail index

    def __post_init__(self) -> None:
        issuer = SecEdgarQuery("submissions", self.issuer_cik).cik
        accession: object = self.accession
        if not isinstance(accession, str) or not _ACCESSION.fullmatch(accession):
            raise ValueError("SEC document requires an exact accession")
        name: object = self.primary_document
        if name is not None and (not isinstance(name, str) or not _PRIMARY.fullmatch(name)):
            raise ValueError("SEC primary document requires a native HTML filename")
        object.__setattr__(self, "issuer_cik", issuer)

    @property
    def url(self) -> str:
        archive = self.accession.replace("-", "")
        name = self.primary_document or f"{self.accession}-index.htm"
        return f"{_SEC_ARCHIVE}{self.issuer_cik.lstrip('0')}/{archive}/{name}"


@dataclass(frozen=True, slots=True)
class SecFilingDocumentReceipt:
    query: SecFilingDocumentQuery
    attempt_id: UUID
    received_at: datetime
    status_code: int
    body: bytes = field(repr=False)
    transfer_failure: str | None
    headers: tuple[tuple[str, str], ...]
    body_sha256: str = field(init=False)
    receipt_id: str = field(init=False)

    def __post_init__(self) -> None:
        if self.received_at.utcoffset() is None or self.attempt_id.int == 0:
            raise ValueError("SEC archive receipt requires an actual clock and attempt")
        received = self.received_at.astimezone(UTC)
        digest = sha256(self.body).hexdigest()
        identity = canonical_json(
            [
                "sec-edgar-archive-original-v1",
                self.query.url,
                self.attempt_id.hex,
                received.isoformat(),
                self.status_code,
                self.transfer_failure,
                digest,
            ]
        )
        object.__setattr__(self, "received_at", received)
        object.__setattr__(self, "body_sha256", digest)
        object.__setattr__(
            self, "receipt_id", "sec-document:" + sha256(identity.encode()).hexdigest()
        )


def capture_sec_filing_document(
    query: SecFilingDocumentQuery,
    *,
    transport: BaseTransport,
    contact_email: str,
    attempt_id: UUID,
    clock: Callable[[], datetime],
) -> SecFilingDocumentReceipt | Literal["transport_error"]:
    """No inherited authentication, arbitrary URL, redirect, or response decoding."""
    wire = _capture_sec_response(
        query.url,
        transport=transport,
        contact_email=contact_email,
        attempt_id=attempt_id,
        clock=clock,
        accept="text/html",
        response_media=frozenset({"text/html", "application/xhtml+xml"}),
    )
    if isinstance(wire, str):
        return wire
    return SecFilingDocumentReceipt(
        query,
        attempt_id,
        wire.received_at,
        wire.status_code,
        wire.body,
        wire.transfer_failure,
        wire.headers,
    )


def available_sec_companyfacts_accessions(
    receipt: SecEdgarReceipt,
    submissions: Mapping[str, SecPeriodicSubmissionMetadata],
    *,
    cutoff: datetime,
) -> frozenset[str]:
    """Distinguish a received CompanyFacts envelope from arrival of the requested filing.

    This does not admit a balance sheet or a comparative column. It only avoids
    marking an accession acquired during the native dissemination gap.
    """
    if (
        receipt.request.endpoint != "companyfacts"
        or receipt.state != "received"
        or receipt.received_at > cutoff
    ):
        return frozenset()
    try:
        facts = receipt.companyfacts_capture()._document.get("facts")
    except ValueError:
        return frozenset()
    seen: set[str] = set()
    if not isinstance(facts, dict):
        return frozenset()
    for concepts in facts.values():
        if not isinstance(concepts, dict):
            continue
        for concept in concepts.values():
            units = concept.get("units") if isinstance(concept, dict) else None
            if not isinstance(units, dict):
                continue
            for rows in units.values():
                if not isinstance(rows, list):
                    continue
                for row in rows:
                    accession = row.get("accn") if isinstance(row, dict) else None
                    if not isinstance(accession, str):
                        continue
                    native = submissions.get(accession)
                    if (
                        native is not None
                        and row.get("form") == native.form
                        and row.get("end") == native.report_end.isoformat()
                    ):
                        seen.add(accession)
    return frozenset(seen)
