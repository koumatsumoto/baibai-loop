"""Latest native-record confirmation, separate from change-only source content.

A confirmation points to the exact adopted change receipt. It is acquisition
state, not a new source payload or a claim of historical publication availability.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, date, datetime
from time import perf_counter

from baibai_engine.data_collection.catalog import DOCUMENT_PROVIDERS, load_sources
from baibai_engine.data_collection.receipts.native_sources.receipt_policy import retain_unchanged
from baibai_engine.data_collection.receipts.native_sources.records import (
    NativeRecords,
    store_snapshot,
)

TABLE = "economic_source_record_confirmations"
COLUMNS = ("source_id", "observed_at", "checked_at", "adopted_fetched_at", "content_sha256")


def scoped_record_sources() -> frozenset[str]:
    """Sources whose completed record days do not prove a full-source replacement."""
    return frozenset(
        source.source_id
        for source in load_sources().values()
        if source.provider not in DOCUMENT_PROVIDERS and source.provider != "fred_csv"
    )


def confirm_snapshot(
    connection: sqlite3.Connection,
    *,
    source_id: str,
    observed_at: date,
    fetched_at: datetime,
    records: Sequence[Mapping[str, object]],
) -> bool:
    """Record an actual successful response, including an unchanged confirmation."""
    # Unlike legacy scoped seeds, this path carries the actual recheck clock and
    # its content reference. The handoff can reconstruct A→B→A without copying A.
    has_confirmation = (
        connection.execute(
            "SELECT 1 FROM economic_source_record_confirmations "
            "WHERE source_id=? AND observed_at=?",
            (source_id, observed_at.isoformat()),
        ).fetchone()
        is not None
    )
    # A legacy [] may only be a calendar filler. Today's complete response can
    # establish disappearance, but cannot give that old [] a provider meaning.
    token = retain_unchanged.set(not records and not has_confirmation)
    try:
        changed = store_snapshot(
            connection,
            source_id=source_id,
            observed_at=observed_at,
            fetched_at=fetched_at,
            records=records,
        )
    finally:
        retain_unchanged.reset(token)
    key = (source_id, observed_at.isoformat())
    checked_at = fetched_at.astimezone(UTC).isoformat(timespec="microseconds")
    # An open transaction protects the selected anchor until the confirmation upsert.
    protected_anchor = connection.in_transaction
    adopted = connection.execute(
        "SELECT fetched_at, payload FROM economic_source_records "
        "WHERE source_id=? AND observed_at=? AND fetched_at=?",
        (*key, checked_at),
    ).fetchone()
    if adopted is None:
        adopted = connection.execute(
            "SELECT fetched_at, payload FROM economic_source_records "
            "WHERE source_id=? AND observed_at=? AND fetched_at=COALESCE("
            "(SELECT adopted_fetched_at FROM economic_source_record_confirmations "
            "WHERE source_id=? AND observed_at=?),"
            "(SELECT MAX(fetched_at) FROM economic_source_records "
            "WHERE source_id=? AND observed_at=?))",
            (*key, *key, *key),
        ).fetchone()
    assert adopted is not None
    if str(adopted[0]) > checked_at:
        raise ValueError("native confirmation predates the latest retained source receipt")
    _merge_confirmation(
        connection,
        (*key, checked_at, str(adopted[0]), hashlib.sha256(adopted[1]).hexdigest()),
        verify_saved_digest=not protected_anchor,
    )
    return changed


def save_confirmation(connection: sqlite3.Connection, row: tuple[str, ...]) -> None:
    """Merge one latest confirmation without rolling its clock or anchor backward."""
    _merge_confirmation(connection, row, verify_saved_digest=True)


def _merge_confirmation(
    connection: sqlite3.Connection, row: tuple[str, ...], *, verify_saved_digest: bool
) -> None:
    previous = connection.execute(
        "SELECT * FROM economic_source_record_confirmations WHERE source_id=? AND observed_at=?",
        row[:2],
    ).fetchone()
    if previous is not None:
        if row[2] < previous[2]:
            if row[2] > previous[3] and row[4] != previous[4]:
                raise ValueError("native confirmation requires fresh-canonical handoff acceptance")
            return
        if row[2] == previous[2] and tuple(row) != tuple(previous):
            raise ValueError("conflicting native confirmation at the same received time")
        if row[3] < previous[3]:
            raise ValueError("native confirmation requires fresh-canonical handoff acceptance")
    if verify_saved_digest:
        payload = connection.execute(
            "SELECT payload FROM economic_source_records "
            "WHERE source_id=? AND observed_at=? AND fetched_at=?",
            (*row[:2], row[3]),
        ).fetchone()
        if row[2] < row[3] or payload is None or hashlib.sha256(payload[0]).hexdigest() != row[4]:
            raise ValueError("native confirmation does not match its adopted source receipt")
    connection.execute(
        "INSERT INTO economic_source_record_confirmations VALUES (?,?,?,?,?) "
        "ON CONFLICT(source_id,observed_at) DO UPDATE SET checked_at=excluded.checked_at, "
        "adopted_fetched_at=excluded.adopted_fetched_at,content_sha256=excluded.content_sha256",
        row,
    )


def collection_digest(connection: sqlite3.Connection, source_id: str, checked_at: str) -> str:
    """Validate a complete native response using its self-contained period anchors."""
    if connection.execute(
        "SELECT observed_at FROM economic_source_records WHERE source_id=? AND record_count>0 "
        "EXCEPT SELECT observed_at FROM economic_source_record_confirmations WHERE source_id=?",
        (source_id, source_id),
    ).fetchone():
        raise ValueError("complete source confirmation is missing a known native period")
    periods = []
    # Keep missing anchors visible while streaming the same full-source proof.
    # A separate SQL lookup for every daily period adds no integrity information.
    for day, checked, adopted, digest, count, payload in connection.execute(
        "SELECT c.observed_at,c.checked_at,c.adopted_fetched_at,c.content_sha256,"
        "r.record_count,r.payload FROM economic_source_record_confirmations c "
        "LEFT JOIN economic_source_records r ON r.source_id=c.source_id "
        "AND r.observed_at=c.observed_at AND r.fetched_at=c.adopted_fetched_at "
        "WHERE c.source_id=? ORDER BY c.observed_at",
        (source_id,),
    ):
        if (
            checked != checked_at
            or adopted > checked
            or payload is None
            or hashlib.sha256(payload).hexdigest() != digest
        ):
            raise ValueError("complete source confirmation lost its period anchor")
        if count > 0:
            periods.append((day, digest))
    if not periods:
        raise ValueError("complete FRED response has no native periods")
    return hashlib.sha256(json.dumps(periods, separators=(",", ":")).encode()).hexdigest()


def save_collection_confirmation(connection: sqlite3.Connection, row: tuple[str, ...]) -> None:
    """Validate and merge a saved confirmation from another store."""
    _merge_collection_confirmation(connection, row, verify_saved_digest=True)


def merge_confirmations(
    connection: sqlite3.Connection,
    records: Iterable[tuple[str, ...]],
    collections: Iterable[tuple[str, ...]],
    *,
    validation_seconds: list[float] | None = None,
    source_ids: frozenset[str] | None = None,
) -> None:
    """Merge and validate the caller's required source scope inside its transaction."""
    if not connection.in_transaction:
        raise ValueError("merging complete source confirmations requires a transaction")
    # The final joins verify the required sources' retained and incoming anchors.
    for row in records:
        _merge_confirmation(connection, row, verify_saved_digest=False)
    for row in collections:
        _merge_collection_confirmation(connection, row, verify_saved_digest=False)
    started = perf_counter() if validation_seconds is not None else 0.0
    try:
        validate_collection_confirmations(connection, source_ids=source_ids)
    finally:
        if validation_seconds is not None:
            validation_seconds.append(perf_counter() - started)


def _merge_collection_confirmation(
    connection: sqlite3.Connection, row: tuple[str, ...], *, verify_saved_digest: bool
) -> None:
    previous = connection.execute(
        "SELECT * FROM economic_source_collection_confirmations WHERE source_id=?", row[:1]
    ).fetchone()
    if previous is not None:
        if row[1] < previous[1]:
            return
        if row[1] == previous[1] and tuple(row) != tuple(previous):
            raise ValueError("conflicting complete source confirmation at the same received time")
    if verify_saved_digest and collection_digest(connection, row[0], row[1]) != row[2]:
        raise ValueError("complete source confirmation differs from its period set")
    connection.execute(
        "INSERT INTO economic_source_collection_confirmations VALUES (?,?,?) "
        "ON CONFLICT(source_id) DO UPDATE SET checked_at=excluded.checked_at, "
        "content_sha256=excluded.content_sha256",
        row,
    )


def confirm_source_response(
    connection: sqlite3.Connection,
    *,
    source_id: str,
    fetched_at: datetime,
    records_by_day: NativeRecords,
) -> None:
    """Confirm one actual complete FRED response, never a range/run reconstruction."""
    if not records_by_day or any(not rows for rows in records_by_day.values()):
        raise ValueError("complete FRED response requires its native nonempty periods")
    periods = set(records_by_day) | {
        date.fromisoformat(row[0])
        for row in connection.execute(
            "SELECT DISTINCT observed_at FROM economic_source_records "
            "WHERE source_id=? AND record_count>0",
            (source_id,),
        )
    }
    for day in sorted(periods):
        confirm_snapshot(
            connection,
            source_id=source_id,
            observed_at=day,
            fetched_at=fetched_at,
            records=records_by_day.get(day, ()),
        )
    checked = fetched_at.astimezone(UTC).isoformat(timespec="microseconds")
    # Only reuse the proof while the acquisition's write transaction protects its anchors.
    _merge_collection_confirmation(
        connection,
        (source_id, checked, collection_digest(connection, source_id, checked)),
        verify_saved_digest=not connection.in_transaction,
    )


def validate_collection_confirmations(
    connection: sqlite3.Connection, *, source_ids: frozenset[str] | None = None
) -> None:
    """Verify all confirmations, or the exact source IDs touched in a verified store."""
    scoped = scoped_record_sources()
    selection = (json.dumps(sorted(source_ids)) if source_ids is not None else None,)
    for source, checked, adopted, digest, payload in connection.execute(
        "SELECT c.source_id,c.checked_at,c.adopted_fetched_at,c.content_sha256,r.payload "
        "FROM economic_source_record_confirmations c "
        "LEFT JOIN economic_source_records r ON r.source_id=c.source_id "
        "AND r.observed_at=c.observed_at AND r.fetched_at=c.adopted_fetched_at "
        "WHERE (?1 IS NULL OR c.source_id IN (SELECT value FROM json_each(?1))) "
        "AND NOT EXISTS (SELECT 1 FROM economic_source_collection_confirmations complete "
        "WHERE complete.source_id=c.source_id)",
        selection,
    ):
        if source not in scoped:
            raise ValueError("period confirmation requires an explicit complete source recheck")
        if checked < adopted or payload is None or hashlib.sha256(payload).hexdigest() != digest:
            raise ValueError("scoped confirmation lost its period anchor")
    for source_id, checked, digest in connection.execute(
        "SELECT * FROM economic_source_collection_confirmations "
        "WHERE ?1 IS NULL OR source_id IN (SELECT value FROM json_each(?1))",
        selection,
    ):
        if collection_digest(connection, source_id, checked) != digest:
            raise ValueError("complete source confirmation differs from its period set")
