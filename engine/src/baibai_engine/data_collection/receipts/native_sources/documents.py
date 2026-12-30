"""Retained external document bodies and request metadata, without L2 extraction."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime

from baibai_engine.data_collection.receipts.native_sources.receipt_policy import retain_unchanged


@dataclass(frozen=True, slots=True, kw_only=True)
class SourceDocumentMetadata:
    source_id: str
    request_key: str
    source_url: str
    content_type: str
    fetched_at: datetime
    metadata: Mapping[str, object]


@dataclass(frozen=True, slots=True, kw_only=True)
class SourceDocument(SourceDocumentMetadata):
    payload: bytes


PMI_INPUT_TABLE = "economic_pmi_input_documents"
PMI_INPUT_COLUMNS = (
    "source_id",
    "request_key",
    "fetched_at",
    "source_url",
    "content_type",
    "metadata",
)


def store_document(connection: sqlite3.Connection, document: SourceDocument) -> bool:
    """Stage one received body; the acquisition caller owns the transaction."""
    if document.fetched_at.tzinfo is None or document.fetched_at.utcoffset() is None:
        raise ValueError("source acquisition time must include a timezone")
    receipt_at = document.fetched_at.astimezone(UTC).isoformat(timespec="microseconds")
    metadata = json.dumps(
        dict(document.metadata), ensure_ascii=False, sort_keys=True, allow_nan=False
    )
    received = (document.source_url, document.content_type, document.payload, metadata)
    receipt = connection.execute(
        "SELECT source_url, content_type, payload, metadata FROM economic_source_documents "
        "WHERE source_id = ? AND request_key = ? AND fetched_at = ?",
        (document.source_id, document.request_key, receipt_at),
    ).fetchone()
    if receipt is not None:
        if tuple(receipt) == received:
            return False
        raise ValueError("conflicting source receipt identity for economic source documents")
    previous = connection.execute(
        "SELECT source_url, content_type, payload, metadata FROM economic_source_documents "
        "WHERE source_id = ? AND request_key = ? ORDER BY fetched_at DESC LIMIT 1",
        (document.source_id, document.request_key),
    ).fetchone()
    if previous is not None and tuple(previous) == received and not retain_unchanged.get():
        return False
    connection.execute(
        "INSERT INTO economic_source_documents "
        "(source_id, request_key, fetched_at, source_url, content_type, payload, metadata) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            document.source_id,
            document.request_key,
            receipt_at,
            *received,
        ),
    )
    return True


def latest_retained_document_date(
    connection: sqlite3.Connection,
    source_id: str,
    *,
    published_through: date,
    cutoff: datetime,
) -> date | None:
    """Find a retained date-keyed publication, excluding planning-only metadata."""
    if cutoff.utcoffset() is None:
        raise ValueError("latest retained publication requires a timezone-aware receipt cutoff")
    row = connection.execute(
        "SELECT request_key FROM economic_source_documents WHERE source_id=? "
        "AND request_key<=? AND fetched_at<=? ORDER BY request_key DESC, fetched_at DESC LIMIT 1",
        (
            source_id,
            published_through.isoformat(),
            cutoff.astimezone(UTC).isoformat(timespec="microseconds"),
        ),
    ).fetchone()
    if row is None:
        return None
    published_on = date.fromisoformat(row[0])
    if published_on.isoformat() != row[0]:
        raise ValueError("retained document publication key is not an ISO date")
    return published_on


def read_retained_document_receipts(
    connection: sqlite3.Connection, source_id: str, *, cutoff: datetime
) -> Iterator[SourceDocumentMetadata]:
    """Discover every actual document receipt by cutoff without reading document bodies."""
    if cutoff.utcoffset() is None:
        raise ValueError("retained document receipts require a timezone-aware cutoff")
    for stored_source, key, fetched_at, url, content_type, raw_metadata in connection.execute(
        "SELECT source_id, request_key, fetched_at, source_url, content_type, metadata "
        "FROM economic_source_documents WHERE source_id=? AND fetched_at<=? "
        "ORDER BY request_key, fetched_at DESC",
        (source_id, cutoff.astimezone(UTC).isoformat(timespec="microseconds")),
    ):
        yield SourceDocumentMetadata(
            source_id=stored_source,
            request_key=key,
            source_url=url,
            content_type=content_type,
            fetched_at=datetime.fromisoformat(fetched_at),
            metadata=_decode_metadata(raw_metadata),
        )


def read_documents(
    connection: sqlite3.Connection,
    source_id: str,
    *,
    request_key: str | None = None,
    cutoff: datetime | None = None,
) -> Iterator[SourceDocument]:
    """Read latest bodies, or one explicitly named request at its receipt cutoff."""
    if request_key is None and cutoff is None:
        rows = read_document_rows(connection, source_id)
    else:
        if not request_key or cutoff is None or cutoff.utcoffset() is None:
            raise ValueError(
                "an exact source request and timezone-aware receipt cutoff are required"
            )
        rows = iter(
            connection.execute(
                "SELECT source_id, request_key, fetched_at, source_url, "
                "content_type, payload, metadata "
                "FROM economic_source_documents WHERE source_id=? "
                "AND request_key=? AND fetched_at<=? "
                "ORDER BY fetched_at DESC LIMIT 1",
                (source_id, request_key, cutoff.astimezone(UTC).isoformat(timespec="microseconds")),
            )
        )
    for (
        stored_source,
        key,
        fetched_at,
        url,
        content_type,
        payload,
        raw_metadata,
    ) in rows:
        yield SourceDocument(
            source_id=stored_source,
            request_key=key,
            source_url=url,
            content_type=content_type,
            fetched_at=datetime.fromisoformat(fetched_at),
            payload=payload,
            metadata=_decode_metadata(raw_metadata),
        )


def read_document_rows(
    connection: sqlite3.Connection, source_id: str
) -> Iterator[tuple[str, str, str, str, str, bytes, str]]:
    """The same latest documents, preserving raw receipt identity and metadata."""
    rows = connection.execute(
        "SELECT c.source_id, c.request_key, c.fetched_at, c.source_url, "
        "c.content_type, c.payload, c.metadata FROM economic_source_documents c "
        "WHERE c.source_id = ? AND c.fetched_at = ("
        "SELECT MAX(n.fetched_at) FROM economic_source_documents n "
        "WHERE n.source_id = c.source_id AND n.request_key = c.request_key) "
        "ORDER BY c.request_key",
        (source_id,),
    )
    # Do not delegate Cursor.close after a consumer has already closed the DB.
    for row in rows:  # noqa: UP028
        yield row


def read_document_metadata(
    connection: sqlite3.Connection, source_id: str
) -> Iterator[SourceDocumentMetadata]:
    """Combine fixed planning metadata with newer real receipts, without reading bodies."""
    tables = ["economic_source_documents"]
    if connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (PMI_INPUT_TABLE,)
    ).fetchone():
        tables.insert(0, PMI_INPUT_TABLE)
    latest: dict[str, SourceDocumentMetadata] = {}
    for table in tables:
        rows = connection.execute(
            f"SELECT c.source_id, c.request_key, c.fetched_at, c.source_url, "  # nosec B608
            f"c.content_type, c.metadata FROM {table} c "
            "WHERE c.source_id = ? AND c.fetched_at = ("
            f"SELECT MAX(n.fetched_at) FROM {table} n "
            "WHERE n.source_id = c.source_id AND n.request_key = c.request_key)",
            (source_id,),
        )
        for stored_source, key, fetched_at, url, content_type, raw_metadata in rows:
            item = SourceDocumentMetadata(
                source_id=stored_source,
                request_key=key,
                source_url=url,
                content_type=content_type,
                fetched_at=datetime.fromisoformat(fetched_at),
                metadata=_decode_metadata(raw_metadata),
            )
            prior = latest.get(key)
            if prior is None or item.fetched_at >= prior.fetched_at:
                latest[key] = item
    yield from (latest[key] for key in sorted(latest))


def _decode_metadata(raw: str) -> Mapping[str, object]:
    metadata = json.loads(raw)
    if not isinstance(metadata, dict):
        raise ValueError("stored source document metadata must be a mapping")
    return metadata
