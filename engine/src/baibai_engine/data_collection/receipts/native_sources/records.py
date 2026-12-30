"""Native economic source responses retained before L2 interpretation."""

from __future__ import annotations

import gzip
import json
import sqlite3
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime

from baibai_engine.data_collection.receipts.native_sources.planning_inputs import covered_input_days
from baibai_engine.data_collection.receipts.native_sources.receipt_policy import retain_unchanged

# A complete source response grouped by its native observation dates.
type NativeRecords = Mapping[date, Sequence[Mapping[str, object]]]


@dataclass(frozen=True, slots=True)
class SourceSnapshot:
    observed_at: date
    fetched_at: datetime
    payload: bytes

    @property
    def records(self) -> tuple[Mapping[str, object], ...]:
        return decode_records(self.payload)


def decode_records(payload: bytes) -> tuple[Mapping[str, object], ...]:
    records = json.loads(gzip.decompress(payload))
    if not isinstance(records, list) or any(not isinstance(row, dict) for row in records):
        raise ValueError("stored source snapshot must contain native records")
    return tuple(records)


def store_snapshot(
    connection: sqlite3.Connection,
    *,
    source_id: str,
    observed_at: date,
    fetched_at: datetime,
    records: Sequence[Mapping[str, object]],
) -> bool:
    """Stage a changed complete day; the acquisition coordinator owns its commit.

    The payload is native provider-record JSON, not the original HTTP bytes.
    Empty records are an observed empty response, not a failed or unexamined day.
    """
    if fetched_at.tzinfo is None or fetched_at.utcoffset() is None:
        raise ValueError("source acquisition time must include a timezone")
    receipt_at = fetched_at.astimezone(UTC).isoformat(timespec="microseconds")
    observed_day = observed_at.isoformat()
    payload = gzip.compress(
        json.dumps(records, ensure_ascii=False, sort_keys=True, allow_nan=False).encode("utf-8"),
        mtime=0,
    )
    receipt = connection.execute(
        "SELECT record_count, payload FROM economic_source_records "
        "WHERE source_id = ? AND observed_at = ? AND fetched_at = ?",
        (source_id, observed_day, receipt_at),
    ).fetchone()
    if receipt is not None:
        if tuple(receipt) == (len(records), payload):
            return False
        raise ValueError("conflicting source receipt identity for economic source records")
    latest = connection.execute(
        "SELECT payload FROM economic_source_records WHERE source_id = ? AND observed_at = ? "
        "AND fetched_at = COALESCE("
        "(SELECT adopted_fetched_at FROM economic_source_record_confirmations "
        "WHERE source_id = ? AND observed_at = ?), "
        "(SELECT MAX(fetched_at) FROM economic_source_records "
        "WHERE source_id = ? AND observed_at = ?))",
        (source_id, observed_day, source_id, observed_day, source_id, observed_day),
    ).fetchone()
    if latest is not None and latest[0] == payload and not retain_unchanged.get():
        return False
    connection.execute(
        "INSERT INTO economic_source_records"
        "(source_id, observed_at, fetched_at, record_count, payload) "
        "VALUES (?, ?, ?, ?, ?)",
        (
            source_id,
            observed_day,
            receipt_at,
            len(records),
            payload,
        ),
    )
    return True


def stored_days(
    connection: sqlite3.Connection, start: date, end: date, *, source_id: str
) -> set[date]:
    """Completed days, including fixed-seed empty days, without creating receipts."""
    return set(covered_input_days(connection, source_id, start, end)) | {
        date.fromisoformat(row[0])
        for row in connection.execute(
            "SELECT DISTINCT observed_at FROM economic_source_records "
            "WHERE source_id = ? AND observed_at BETWEEN ? AND ?",
            (source_id, start.isoformat(), end.isoformat()),
        )
    }


def read_snapshots(
    connection: sqlite3.Connection, start: date, end: date, *, source_id: str
) -> Iterator[SourceSnapshot]:
    """Read each day's latest acquired payload, without restoring older nonempty rows.

    Acquisition time orders revisions; it does not establish historical publication
    availability. Decode one day at a time rather than retaining a full history's JSON.
    """
    for _, observed_at, fetched_at, _, payload, _ in read_snapshot_rows(
        connection, start, end, source_id=source_id
    ):
        yield SourceSnapshot(
            date.fromisoformat(observed_at), datetime.fromisoformat(fetched_at), payload
        )


def read_snapshot_rows(
    connection: sqlite3.Connection, start: date, end: date, *, source_id: str
) -> Iterator[tuple[str, str, str, int, bytes, str | None]]:
    """Adopted records with their separate confirmation clock, if checked."""
    rows = connection.execute(
        """
        SELECT c.source_id, c.observed_at, c.fetched_at, c.record_count, c.payload,
               checked.checked_at
        FROM economic_source_records c
        LEFT JOIN economic_source_record_confirmations checked
          ON checked.source_id=c.source_id AND checked.observed_at=c.observed_at
        WHERE c.source_id = ? AND c.observed_at BETWEEN ? AND ?
          AND c.fetched_at = COALESCE(
              checked.adopted_fetched_at,
              (SELECT MAX(newest.fetched_at) FROM economic_source_records newest
               WHERE newest.source_id=c.source_id AND newest.observed_at=c.observed_at)
          )
        ORDER BY c.observed_at
        """,
        (source_id, start.isoformat(), end.isoformat()),
    )
    # Do not delegate Cursor.close after a consumer has already closed the DB.
    for row in rows:  # noqa: UP028
        yield row


@dataclass(frozen=True, slots=True)
class RetainedReceiptSummary:
    fetched_at: str
    retained_day_count: int
    nonempty_day_count: int
    record_count: int
    first_nonempty_day: str | None
    last_nonempty_day: str | None


def read_receipt_summaries(
    connection: sqlite3.Connection, start: date, end: date, *, source_id: str
) -> Iterator[RetainedReceiptSummary]:
    """Discover actual retained receipt clocks without decoding or adopting payloads."""
    for row in connection.execute(
        """
        SELECT fetched_at, COUNT(*), SUM(record_count > 0), SUM(record_count),
               MIN(CASE WHEN record_count > 0 THEN observed_at END),
               MAX(CASE WHEN record_count > 0 THEN observed_at END)
        FROM economic_source_records
        WHERE source_id = ? AND observed_at BETWEEN ? AND ?
        GROUP BY fetched_at
        ORDER BY fetched_at DESC
        """,
        (source_id, start.isoformat(), end.isoformat()),
    ):
        yield RetainedReceiptSummary(*row)


def read_receipt_snapshots(
    connection: sqlite3.Connection,
    start: date,
    end: date,
    *,
    source_id: str,
    fetched_at: datetime,
) -> Iterator[SourceSnapshot]:
    """Only the exact retained receipt, not current adoption or a historical cutoff."""
    if fetched_at.utcoffset() is None:
        raise ValueError("exact source receipt requires a timezone-aware acquisition time")
    for observed, fetched, payload in connection.execute(
        "SELECT observed_at, fetched_at, payload FROM economic_source_records "
        "WHERE source_id=? AND observed_at BETWEEN ? AND ? AND fetched_at=? "
        "ORDER BY observed_at",
        (
            source_id,
            start.isoformat(),
            end.isoformat(),
            fetched_at.astimezone(UTC).isoformat(timespec="microseconds"),
        ),
    ):
        yield SourceSnapshot(date.fromisoformat(observed), datetime.fromisoformat(fetched), payload)
