"""Export source receipts and select their change-only canonical handoff."""

from __future__ import annotations

import gzip
import hashlib
import json
import sqlite3
from collections.abc import Sequence
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from baibai_engine.data_collection.receipts.native_sources import store
from baibai_engine.data_collection.receipts.native_sources.confirmations import (
    collection_digest,
    save_collection_confirmation,
    save_confirmation,
    scoped_record_sources,
)
from baibai_engine.data_collection.receipts.native_sources.documents import PMI_INPUT_TABLE

_RECEIPT_CLOCKS = {
    "economic_source_records": "fetched_at",
    "economic_source_documents": "fetched_at",
    "economic_source_runs": "started_at",
}


def validate_handoff(
    directory: Path,
    group: str,
    source_id: str | None = None,
    *,
    standalone: bool = False,
) -> None:
    """Bind a saved receipt packet to its exact ordinary acquisition group."""
    from baibai_engine.data_collection.acquisition.policy import selected_sources

    allowed = selected_sources(group)
    report = json.loads((directory / "result.json").read_text(encoding="utf-8"))
    expected = [row["source_id"] for row in report["sources"]]
    if (
        report["group"] != group
        or not expected
        or len(set(expected)) != len(expected)
        or not set(expected) <= set(allowed)
        or (source_id is not None and expected != selected_sources(group, source_id))
    ):
        raise ValueError("economic handoff selection differs from the requested source plan")
    source = directory / "receipts.sqlite"
    uri = source.resolve().as_uri() + "?mode=ro"
    if standalone:
        # The staging owner already checked for live sidecars and fences this read.
        uri += "&immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        store.validate_current_schema(conn)
        for table in (
            *store.RECEIPT_KEYS,
            *store.CONFIRMATION_TABLES,
        ):
            actual = {row[0] for row in conn.execute(f"SELECT DISTINCT source_id FROM {table}")}  # nosec B608
            if not actual <= set(expected):
                raise ValueError("economic handoff contains another acquisition group's receipts")


def export_receipts(
    source: Path, output: Path, *, source_ids: Sequence[str], since: datetime
) -> None:
    """Copy original receipt identities, including partial and no-change outcomes.

    Create a new SQLite file rather than deleting unrelated rows from a backup:
    deleted pages must not carry other source history into the handoff artifact.
    """
    _export_receipts(source, output, source_ids=source_ids, since=since, documents=True)


def export_pmi_input(source: Path, output: Path, *, source_ids: Sequence[str]) -> None:
    """Keep latest request identities for acquisition, not past document bodies."""
    _export_receipts(
        source,
        output,
        source_ids=source_ids,
        since=datetime.min.replace(tzinfo=UTC),
        documents=False,
    )
    with (
        closing(store.open_read_only_connection(source)) as received,
        closing(sqlite3.connect(output)) as target,
        target,
    ):
        target.execute(
            f"CREATE TABLE {PMI_INPUT_TABLE}("  # nosec B608
            "source_id TEXT NOT NULL, request_key TEXT NOT NULL, fetched_at TEXT NOT NULL, "
            "source_url TEXT NOT NULL, content_type TEXT NOT NULL, metadata TEXT NOT NULL, "
            "PRIMARY KEY(source_id, request_key))"
        )
        for source_id in dict.fromkeys(source_ids):
            rows = received.execute(
                "SELECT c.source_id, c.request_key, c.fetched_at, c.source_url, "
                "c.content_type, c.metadata FROM economic_source_documents c "
                "WHERE c.source_id=? AND c.fetched_at=("
                "SELECT MAX(n.fetched_at) FROM economic_source_documents n "
                "WHERE n.source_id=c.source_id AND n.request_key=c.request_key)",
                (source_id,),
            )
            target.executemany(f"INSERT INTO {PMI_INPUT_TABLE} VALUES (?,?,?,?,?,?)", rows)  # nosec B608


def _export_receipts(
    source: Path,
    output: Path,
    *,
    source_ids: Sequence[str],
    since: datetime,
    documents: bool,
) -> None:
    if output.exists():
        raise FileExistsError(output)
    if since.tzinfo is None:
        raise ValueError("handoff cutoff requires a timezone")
    cutoff = since.astimezone(UTC).isoformat(timespec="microseconds")
    with closing(store.open_read_only_connection(source)) as received:
        store.validate_current_schema(received)
        with closing(store.initialize_database(output)) as target, target:
            for table, clock in _RECEIPT_CLOCKS.items():
                if table == "economic_source_documents" and not documents:
                    continue
                for source_id in dict.fromkeys(source_ids):
                    # Table/clock are fixed identifiers in this module, values are bound.
                    rows = received.execute(
                        f"SELECT * FROM {table} WHERE source_id = ? AND {clock} >= ?",  # nosec B608
                        (source_id, cutoff),
                    )
                    placeholders = ",".join("?" for _ in rows.description or ())
                    target.executemany(
                        f"INSERT INTO {table} VALUES ({placeholders})",  # nosec B608
                        rows,
                    )
            for source_id in dict.fromkeys(source_ids):
                # Fresh receipts were copied above. Only an unchanged recheck can
                # need a body from before the cutoff; save_confirmation checks both.
                anchors = received.execute(
                    "SELECT r.* FROM economic_source_record_confirmations c "
                    "JOIN economic_source_records r ON r.source_id=c.source_id "
                    "AND r.observed_at=c.observed_at AND r.fetched_at=c.adopted_fetched_at "
                    "WHERE c.source_id=? AND c.checked_at>=? AND c.adopted_fetched_at<?",
                    (source_id, cutoff, cutoff),
                )
                target.executemany(
                    "INSERT INTO economic_source_records VALUES (?,?,?,?,?)", anchors
                )
                for row in received.execute(
                    "SELECT * FROM economic_source_record_confirmations "
                    "WHERE source_id=? AND checked_at>=?",
                    (source_id, cutoff),
                ):
                    save_confirmation(target, tuple(row))
                for row in received.execute(
                    "SELECT * FROM economic_source_collection_confirmations "
                    "WHERE source_id=? AND checked_at>=?",
                    (source_id, cutoff),
                ):
                    save_collection_confirmation(target, tuple(row))


class EconomicReceiptConflict(ValueError):
    """The same source receipt identity carries different original bytes."""


def accept_rechecks(
    source: Path, canonical: Path, output: Path, *, full_store_copy: bool = False
) -> dict[str, object]:
    """Compare real received payloads in order against a read-only fresh canonical.

    Canonical remains append-only and change-only. Exact identities already there
    are included for idempotent readback. An unintegrated older receipt behind a
    later canonical vintage is retained in staging and reported for explicit
    recovery; it cannot silently roll the current value back.
    """
    export_receipts(source, output, source_ids=(), since=datetime.now(UTC))
    late: list[list[str]] = []
    accepted = 0
    unchanged = 0
    with (
        closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as raw,
        closing(sqlite3.connect(canonical.resolve().as_uri() + "?mode=ro", uri=True)) as current,
        closing(sqlite3.connect(output)) as selected,
        selected,
    ):
        store.validate_current_schema(raw)
        store.validate_current_schema(current)
        current.execute("BEGIN")
        confirmations = {
            (str(row[0]), str(row[1])): tuple(row)
            for row in raw.execute("SELECT * FROM economic_source_record_confirmations")
        }
        scoped = scoped_record_sources() - {
            str(row[0])
            for connection in (raw, current)
            for row in connection.execute(
                "SELECT source_id FROM economic_source_collection_confirmations"
            )
        }
        for row in raw.execute(
            "SELECT r.* FROM economic_source_records r WHERE fetched_at=("
            "SELECT MAX(n.fetched_at) FROM economic_source_records n "
            "WHERE n.source_id=r.source_id AND n.observed_at=r.observed_at)"
        ):
            key = (str(row[0]), str(row[1]))
            if key[0] in scoped and key not in confirmations:
                # A full local store contains old canonical receipts as well as
                # newly received rows. Copying an identical receipt does not
                # establish a new check. The later receipt merge still
                # compares the original identities and payloads.
                if (
                    full_store_copy
                    and current.execute(
                        "SELECT 1 FROM economic_source_records WHERE source_id=? "
                        "AND observed_at=? AND fetched_at=? AND record_count=? AND payload=?",
                        row,
                    ).fetchone()
                ):
                    continue
                # Legacy handoffs already retain the actual recheck, including [].
                # This proves only this day, never a whole-source period set.
                confirmations[key] = (
                    *key,
                    str(row[2]),
                    str(row[2]),
                    hashlib.sha256(row[4]).hexdigest(),
                )
        original_confirmed = set(confirmations)
        try:
            extra_rows, collections, blocked = _prepare_complete_responses(
                raw, current, confirmations, late, scoped
            )
        except ValueError as error:
            raise EconomicReceiptConflict(str(error)) from error
        confirmed_accepted, confirmed_unchanged = _accept_confirmations(
            raw, current, selected, confirmations, late, extra_rows, scoped
        )
        for row in collections:
            save_collection_confirmation(selected, row)
        accepted += confirmed_accepted
        unchanged += confirmed_unchanged
        for table, keys in store.RECEIPT_KEYS.items():
            latest: dict[tuple[str, str], tuple[object, ...] | None] = {}
            order = (
                "started_at, run_id" if table == "economic_source_runs" else "fetched_at, source_id"
            )
            names = [item[1] for item in raw.execute(f"PRAGMA table_info({table})")]  # nosec B608
            for row in raw.execute(f"SELECT * FROM {table} ORDER BY {order}"):  # nosec B608
                if table == "economic_source_records" and (
                    tuple(row[:2]) in original_confirmed or str(row[0]) in blocked
                ):
                    continue
                where = " AND ".join(f"{key} = ?" for key in keys)
                identity = tuple(row[names.index(key)] for key in keys)
                prior = current.execute(f"SELECT * FROM {table} WHERE {where}", identity).fetchone()  # nosec B608
                if prior is not None and tuple(prior) != tuple(row):
                    raise EconomicReceiptConflict("conflicting economic receipt identity")
                if prior is None and table != "economic_source_runs":
                    key = (str(row[0]), str(row[1]))
                    if (
                        table == "economic_source_records"
                        and current.execute(
                            "SELECT 1 FROM economic_source_record_confirmations "
                            "WHERE source_id=? AND observed_at=?",
                            key,
                        ).fetchone()
                    ):
                        # An unconfirmed legacy/scoped row cannot bypass the newer
                        # period's confirmation merely by omitting its state.
                        late.append([*key, str(row[2])])
                        continue
                    if key not in latest:
                        latest[key] = current.execute(
                            f"SELECT * FROM {table} WHERE {keys[0]} = ? AND {keys[1]} = ? "  # nosec B608
                            "ORDER BY fetched_at DESC LIMIT 1",
                            key,
                        ).fetchone()
                    previous = latest[key]
                    if previous is not None and str(row[2]) < str(previous[2]):
                        late.append([str(item) for item in row[:3]])
                        continue
                    if previous is not None and tuple(row[3:]) == tuple(previous[3:]):
                        unchanged += 1
                        continue
                    latest[key] = tuple(row)
                placeholders = ",".join("?" for _ in row)
                selected.execute(f"INSERT INTO {table} VALUES ({placeholders})", row)  # nosec B608
                accepted += 1
    return {
        "accepted_receipts": accepted,
        "unchanged_rechecks": unchanged,
        "late_recovery_required": late,
    }


def _prepare_complete_responses(
    raw: sqlite3.Connection,
    current: sqlite3.Connection,
    confirmations: dict[tuple[str, str], tuple[str, ...]],
    late: list[list[str]],
    scoped: frozenset[str],
) -> tuple[dict[tuple[str, str], tuple[object, ...]], list[tuple[str, ...]], set[str]]:
    complete = {
        str(row[0]): tuple(row)
        for row in raw.execute("SELECT * FROM economic_source_collection_confirmations")
    }
    extra: dict[tuple[str, str], tuple[object, ...]] = {}
    accepted: list[tuple[str, ...]] = []
    raw_sources = {
        str(row[0]) for row in raw.execute("SELECT DISTINCT source_id FROM economic_source_records")
    }
    current_complete = {
        str(row[0])
        for row in current.execute("SELECT source_id FROM economic_source_collection_confirmations")
    }
    blocked = (
        ({key[0] for key in confirmations} - scoped) | (raw_sources & current_complete)
    ) - complete.keys()
    for source_id in sorted(blocked):
        late.append([source_id, "*", "collection_confirmation_missing"])
    for source_id, row in complete.items():
        checked = row[1]
        if collection_digest(raw, source_id, checked) != row[2]:
            raise EconomicReceiptConflict(
                "complete source confirmation differs from its period set"
            )
        prior = current.execute(
            "SELECT * FROM economic_source_collection_confirmations WHERE source_id=?", (source_id,)
        ).fetchone()
        if prior is not None:
            try:
                if collection_digest(current, source_id, prior[1]) != prior[2]:
                    raise ValueError("canonical complete confirmation lost its period set")
            except ValueError:
                late.append([source_id, "*", "confirmation_missing"])
                blocked.add(source_id)
                continue
            if checked < prior[1]:
                unseen: list[tuple[str, str, int, str]] = []
                for original in raw.execute(
                    "SELECT * FROM economic_source_records WHERE source_id=?", (source_id,)
                ):
                    known = current.execute(
                        "SELECT * FROM economic_source_records "
                        "WHERE source_id=? AND observed_at=? AND fetched_at=?",
                        original[:3],
                    ).fetchone()
                    if known is None:
                        unseen.append(
                            (
                                str(original[1]),
                                str(original[2]),
                                int(original[3]),
                                hashlib.sha256(original[4]).hexdigest(),
                            )
                        )
                    elif tuple(known) != tuple(original):
                        raise EconomicReceiptConflict("conflicting economic receipt identity")
                # A full seed may carry an old anchor for a later actual check.
                # Compare that response at its clock, including omitted periods.
                if not _known_late_response(raw, current, source_id, checked, unseen):
                    late.append([source_id, "*", checked])
                blocked.add(source_id)
                continue
            if checked == prior[1] and row[2] != prior[2]:
                raise EconomicReceiptConflict(
                    "conflicting complete response at the same received time"
                )
        elif current.execute(
            "SELECT 1 FROM economic_source_record_confirmations WHERE source_id=? LIMIT 1",
            (source_id,),
        ).fetchone():
            late.append([source_id, "*", "collection_confirmation_missing"])
            blocked.add(source_id)
            continue
        # In this snapshot the digest covered every known period, or the
        # source had no confirmations at all. Calendar-only [] are not periods.
        payload = gzip.compress(b"[]", mtime=0)
        for (day,) in current.execute(
            "SELECT DISTINCT observed_at FROM economic_source_records "
            "WHERE source_id=? AND record_count>0",
            (source_id,),
        ):
            key = (source_id, str(day))
            if prior is None:
                late.append([*key, "confirmation_missing"])
                blocked.add(source_id)
            elif key not in confirmations:
                # A complete response also proves absence outside a stale seed.
                extra[key] = (*key, checked, 0, payload)
                confirmations[key] = (*key, checked, checked, hashlib.sha256(payload).hexdigest())
        if source_id not in blocked:
            accepted.append(row)
    for key in list(confirmations):
        if key[0] in blocked:
            del confirmations[key]
    return extra, accepted, blocked


def _known_late_response(
    raw: sqlite3.Connection,
    current: sqlite3.Connection,
    source_id: str,
    checked: str,
    unseen: list[tuple[str, str, int, str]],
) -> bool:
    """A late complete recheck is redundant only against the state at its clock."""
    response = {
        str(day): (int(count), str(digest))
        for day, count, digest in raw.execute(
            "SELECT c.observed_at,r.record_count,c.content_sha256 "
            "FROM economic_source_record_confirmations c JOIN economic_source_records r "
            "ON r.source_id=c.source_id AND r.observed_at=c.observed_at "
            "AND r.fetched_at=c.adopted_fetched_at WHERE c.source_id=?",
            (source_id,),
        )
    }
    # Both complete confirmations were validated by the caller. An old [] alone
    # may be a legacy calendar filler, not a received disappearance.
    empty_proofs = {
        (str(day), str(adopted), str(digest))
        for connection in (raw, current)
        for day, adopted, digest in connection.execute(
            "SELECT observed_at,adopted_fetched_at,content_sha256 "
            "FROM economic_source_record_confirmations WHERE source_id=?",
            (source_id,),
        )
    }
    known_periods = {
        str(row[0])
        for row in current.execute(
            "SELECT DISTINCT observed_at FROM economic_source_records "
            "WHERE source_id=? AND record_count>0 AND fetched_at<=?",
            (source_id, checked),
        )
    }
    previous: dict[str, tuple[int, str]] = {}
    uncertain_empty = False
    absent = (0, hashlib.sha256(gzip.compress(b"[]", mtime=0)).hexdigest())
    for day, stamp, count, payload in current.execute(
        "SELECT r.observed_at,r.fetched_at,r.record_count,r.payload "
        "FROM economic_source_records r WHERE r.source_id=? AND r.fetched_at=("
        "SELECT MAX(n.fetched_at) FROM economic_source_records n "
        "WHERE n.source_id=r.source_id AND n.observed_at=r.observed_at "
        "AND n.fetched_at<=?)",
        (source_id, checked),
    ):
        day, stamp = str(day), str(stamp)
        value = int(count), hashlib.sha256(payload).hexdigest()
        # The response clock applies even when a full seed only carries an older
        # unchanged anchor. Do not downgrade an exact-clock conflict to recovery.
        if stamp == checked and value != response.get(day, absent):
            raise EconomicReceiptConflict("conflicting complete response at the same received time")
        if count > 0:
            previous[day] = value
        elif day in known_periods and (day, stamp, value[1]) not in empty_proofs:
            uncertain_empty = True
    # Extra unseen intermediate changes remain recoverable, even if the final
    # response repeats known content. Ordinary empty-seed rows belong to this check.
    return (
        not uncertain_empty
        and previous == {day: value for day, value in response.items() if value[0] > 0}
        and all(
            stamp == checked and response.get(day) == (count, digest)
            for day, stamp, count, digest in unseen
        )
    )


def _accept_confirmations(
    raw: sqlite3.Connection,
    current: sqlite3.Connection,
    selected: sqlite3.Connection,
    confirmations: dict[tuple[str, str], tuple[str, ...]],
    late: list[list[str]],
    extra_rows: dict[tuple[str, str], tuple[object, ...]],
    scoped: frozenset[str],
) -> tuple[int, int]:
    accepted = unchanged = 0
    for key, confirmation in sorted(confirmations.items()):
        rows = {
            str(row[2]): tuple(row)
            for row in raw.execute(
                "SELECT * FROM economic_source_records WHERE source_id=? AND observed_at=?",
                key,
            )
        }
        if key in extra_rows:
            rows[str(extra_rows[key][2])] = extra_rows[key]
        anchor = rows.get(confirmation[3])
        if (
            anchor is None
            or confirmation[2] < confirmation[3]
            or hashlib.sha256(anchor[4]).hexdigest() != confirmation[4]
        ):
            raise EconomicReceiptConflict("native confirmation differs from its source receipt")
        if confirmation[3] < confirmation[2]:
            # Keep an actual changed receipt at its original clock. The later
            # confirmation is another observation of the same content, not a
            # replacement identity for that earlier change.
            confirmed_row = (*anchor[:2], confirmation[2], *anchor[3:])
            if confirmation[2] in rows and rows[confirmation[2]] != confirmed_row:
                raise EconomicReceiptConflict(
                    "conflicting native confirmation at the same received time"
                )
            rows[confirmation[2]] = confirmed_row
        prior_check = current.execute(
            "SELECT * FROM economic_source_record_confirmations "
            "WHERE source_id=? AND observed_at=?",
            key,
        ).fetchone()
        previous = None
        if prior_check is not None:
            previous = current.execute(
                "SELECT * FROM economic_source_records "
                "WHERE source_id=? AND observed_at=? AND fetched_at=?",
                (*key, prior_check[3]),
            ).fetchone()
            if previous is None or hashlib.sha256(previous[4]).hexdigest() != prior_check[4]:
                raise EconomicReceiptConflict("canonical confirmation lost its source receipt")
        elif key[0] in scoped:
            # A first scoped confirmation can start from retained change receipts.
            # It does not reconstruct any previously discarded recheck clock.
            previous = current.execute(
                "SELECT * FROM economic_source_records WHERE source_id=? AND observed_at=? "
                "ORDER BY fetched_at DESC LIMIT 1",
                key,
            ).fetchone()
        elif current.execute(
            "SELECT 1 FROM economic_source_records "
            "WHERE source_id=? AND observed_at=? AND record_count>0 LIMIT 1",
            key,
        ).fetchone():
            # State loss cannot be repaired from change clocks: an omitted equal
            # confirmation may have been newer. Recheck the source explicitly.
            late.append([*key, "confirmation_missing"])
            continue
        checked_at = (
            str(prior_check[2])
            if prior_check is not None
            else str(previous[2])
            if previous is not None
            else ""
        )
        adopted = tuple(previous) if previous is not None else None
        changed_check = False
        for stamp, row in sorted(rows.items()):
            exact = current.execute(
                "SELECT * FROM economic_source_records "
                "WHERE source_id=? AND observed_at=? AND fetched_at=?",
                (*key, stamp),
            ).fetchone()
            if exact is not None and tuple(exact) != row:
                raise EconomicReceiptConflict("conflicting economic receipt identity")
            if stamp < checked_at:
                if exact is None and not (
                    stamp == confirmation[3] and confirmation[2] > checked_at
                ):
                    late.append([*key, stamp])
                # A carried anchor can precede the canonical collection state.
                # It only supplies the later real confirmation's content.
                continue
            equal = adopted is not None and tuple(row[3:]) == tuple(adopted[3:])
            if stamp == checked_at and not equal:
                raise EconomicReceiptConflict(
                    "conflicting native confirmation at the same received time"
                )
            if equal:
                unchanged += 1
            else:
                adopted = row
                selected.execute(
                    "INSERT OR IGNORE INTO economic_source_records VALUES (?,?,?,?,?)", row
                )
                accepted += int(exact is None)
            checked_at = stamp
            changed_check = True
        if changed_check:
            assert adopted is not None
            selected.execute(
                "INSERT OR IGNORE INTO economic_source_records VALUES (?,?,?,?,?)", adopted
            )
            save_confirmation(
                selected,
                (*key, checked_at, str(adopted[2]), hashlib.sha256(adopted[4]).hexdigest()),
            )
    return accepted, unchanged
