"""Keep public response identities while changing only physical Parquet grouping."""

from __future__ import annotations

import hashlib
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from tests.helpers.lake_fixture_publication import (
    seed_lake_release_fixture,
)
from tests.helpers.lake_release import export_market_fixture
from tests.helpers.legacy_receipt_fixture import legacy_market_schema, seed_legacy_responses
from tests.helpers.master_calendar_native import (
    native_master_calendar_publication as native_master_calendar_publication,
)
from tests.helpers.price_native import native_price_publication as native_price_publication
from tests.helpers.r2_store import MemoryR2Store

from baibai_engine.data_collection.receipts.public_pages.models import EquityWebSourceResponse
from baibai_engine.data_collection.receipts.public_pages.snapshot_contracts import (
    EQUITY_WEB_SOURCE_RESPONSES as DATASET,
)
from baibai_engine.storage.snapshots import writer
from baibai_engine.storage.snapshots.duck import lake_session
from baibai_engine.storage.snapshots.hydrate import hydrate_market_store
from baibai_engine.storage.snapshots.objects import LakeObjectCache, LocalMirrorSource
from baibai_engine.storage.snapshots.reader import (
    iter_partition_rows,
    materialize_partitions,
    resolve_release,
)
from baibai_engine.storage.snapshots.release import create_release
from baibai_engine.storage.snapshots.writer import (
    LakeBuildError,
    validate_snapshot_parity,
)
from baibai_engine.storage.sqlite.source_cache.schema import open_connection
from baibai_jobs.publication.policy import release_policy_for_profile

AT = datetime(2026, 10, 1, tzinfo=UTC)


def response(number, day, *, body=b"original", parent=None):
    return EquityWebSourceResponse(
        receipt_id=str(UUID(int=number)),
        attempt_id=str(UUID(int=number + 1000)) if parent is None else parent.attempt_id,
        source="rakuten",
        requested_ticker="7203",
        role="page" if parent is None else "iframe",
        parent_receipt_id=None if parent is None else parent.receipt_id,
        requested_url="https://example.test/synthetic",
        received_at_utc=AT + timedelta(days=day),
        selected_encoding="utf-8",
        body=body,
    )


def build(database, mirror, identity, *, dataset=DATASET, previous=None, expected_origin=None):
    report = export_market_fixture(
        catalog={DATASET.name: dataset},
        sqlite_path=database,
        mirror_root=mirror,
        producer_git_commit="a" * 40,
        expected_store_origin=expected_origin,
        created_at=AT + timedelta(days=40),
        previous=previous.dataset_manifests if previous is not None else None,
    )
    path, _ = create_release(
        dataset_manifest_paths=[report.datasets[DATASET.name].manifest_path],
        mirror_root=mirror,
        release_id=identity,
        created_at=AT + timedelta(days=40),
        catalog={DATASET.name: DATASET},
        policy=release_policy_for_profile("production"),
    )
    fixed = resolve_release(
        LocalMirrorSource(mirror),
        identity,
        manifest_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
    )
    return path, fixed


def read_rows(mirror, fixed):
    paths = materialize_partitions(
        LakeObjectCache(root=mirror, source=LocalMirrorSource(mirror)),
        dataset=DATASET,
        partitions=fixed.dataset_manifest(DATASET.name).partitions,
    )
    with lake_session() as session:
        return [
            row
            for batch in iter_partition_rows(session, dataset=DATASET, paths=paths)
            for row in batch
        ]


@pytest.fixture(autouse=True)
def _policy(monkeypatch):
    legacy_market_schema(monkeypatch, datasets=(DATASET.name,))


def test_old_month_and_new_days_keep_receipts_parent_clock_body_and_hydration(tmp_path):
    database, mirror = tmp_path / "market.sqlite", tmp_path / "mirror"
    open_connection(database).close()
    parent = replace(
        response(90, 30, body=b"\x00non-UTF8\xff"),
        received_at_utc=AT + timedelta(days=30, hours=23, minutes=59),
    )
    child = response(10, 31, parent=parent, body=b"")
    originals = (child, response(50, 2, body=b"malformed but received"), parent)
    seed_legacy_responses(database, originals)
    source_bytes = database.read_bytes()
    _, old = build(database, mirror, "old-month", dataset=replace(DATASET, object_date_grain=None))
    _, new = build(database, mirror, "new-days")
    old_manifest, new_manifest = (
        old.dataset_manifest(DATASET.name),
        new.dataset_manifest(DATASET.name),
    )
    assert old_manifest.totals.objects == 2
    assert new_manifest.totals.objects == 3
    assert old_manifest.partition_by == new_manifest.partition_by == ("year", "month")
    assert old_manifest.contract_version == new_manifest.contract_version == 1
    assert old_manifest.coverage_status == new_manifest.coverage_status == "partial"
    expected = read_rows(mirror, old)
    assert read_rows(mirror, new) == expected
    assert database.read_bytes() == source_bytes
    assert [row[0] for row in expected] == sorted(item.receipt_id for item in originals)
    cache = LakeObjectCache(root=mirror, source=LocalMirrorSource(mirror))
    for fixed in (old, new):
        with lake_session() as session:
            clean = tmp_path / f"{fixed.release_id}.sqlite"
            open_connection(clean).close()
            hydrate_market_store(
                session,
                catalog={DATASET.name: DATASET},
                release=fixed,
                cache=cache,
                store=clean,
                dataset_names=(DATASET.name,),
            )
        with closing(sqlite3.connect(clean)) as conn:
            assert (
                conn.execute(
                    "SELECT * FROM equity_web_source_responses ORDER BY receipt_id"
                ).fetchall()
                == expected
            )
            assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_daily_binary_sort_reads_keys_before_bodies(tmp_path, monkeypatch):
    database = tmp_path / "market.sqlite"
    open_connection(database).close()
    seed_legacy_responses(
        database,
        (
            response(50, 2, body=b"later"),
            response(90, 0, body=b"same-day-last"),
            response(10, 0, body=b""),
        ),
    )

    with closing(sqlite3.connect(database)) as connection:
        expected = connection.execute(
            "SELECT * FROM equity_web_source_responses ORDER BY received_on, receipt_id"
        ).fetchall()
        native_refs = connection.execute(
            "SELECT sqlite_compileoption_used('ENABLE_SORTER_REFERENCES')"
        ).fetchone()[0]
        statements = []
        connection.set_trace_callback(statements.append)
        rows = list(writer._period_rows(connection, DATASET, (2026, 10), date_first=True))
        assert rows == expected
        ordered = [sql for sql in statements if "ORDER BY" in sql]
        assert len(ordered) == 1
        assert ("body_gzip" in ordered[0]) == bool(native_refs)

        # Missing periods are empty, while changed-day and plain primary-key reads
        # still use the previous one-query path.
        assert list(writer._period_rows(connection, DATASET, (2026, 11), date_first=True)) == []
        statements.clear()
        assert list(writer._period_rows(connection, DATASET, (2026, 10), on="2026-10-03")) == [
            expected[-1]
        ]
        assert list(writer._period_rows(connection, DATASET, (2026, 10))) == sorted(expected)
        assert len(statements) == 2
        assert all("body_gzip" in sql for sql in statements)

    reader = writer._period_rows
    with monkeypatch.context() as patch:
        # Keep the export's daily object layout, but make the row reader use
        # the old single query by selecting its ordinary SQL path.
        patch.setattr(
            writer,
            "_period_rows",
            lambda connection, dataset, period, **options: reader(
                connection, replace(dataset, object_date_grain=None), period, **options
            ),
        )
        _, ordinary = build(database, tmp_path / "ordinary", "ordinary-reader")
    _, ordered = build(database, tmp_path / "ordered", "ordered-reader")
    ordinary_parts = ordinary.dataset_manifest(DATASET.name).partitions
    ordered_parts = ordered.dataset_manifest(DATASET.name).partitions
    assert [part.objects for part in ordinary_parts] == [part.objects for part in ordered_parts]


def test_next_day_and_late_receipts_only_rewrite_their_day_and_keep_old_input(tmp_path):
    database, mirror = tmp_path / "market.sqlite", tmp_path / "mirror"
    open_connection(database).close()
    seed_legacy_responses(database, (response(90, 0), response(10, 1), response(50, 2)))
    store = MemoryR2Store()
    path, initial = build(database, mirror, "initial")
    seed_lake_release_fixture(mirror_root=mirror, release_manifest_path=path, store=store)
    original_rows = read_rows(mirror, initial)
    original_bytes = {
        key: value.body
        for key, value in store.values.items()
        if not key.startswith("lake/pointers/")
    }
    for index, added in enumerate((None, response(40, 3), response(30, 1)), start=1):
        if added is not None:
            seed_legacy_responses(database, (added,))
        path, fixed = build(database, mirror, f"later-{index}")
        store.put_keys.clear()
        seed_lake_release_fixture(mirror_root=mirror, release_manifest_path=path, store=store)
        parquet_puts = [key for key in store.put_keys if key.endswith(".parquet")]
        assert len(parquet_puts) == (0 if added is None else 1)
        assert read_rows(mirror, initial) == original_rows
        assert all(store.values[key].body == body for key, body in original_bytes.items())
        with closing(sqlite3.connect(database)) as conn:
            assert (
                read_rows(mirror, fixed)
                == conn.execute(
                    "SELECT * FROM equity_web_source_responses ORDER BY receipt_id"
                ).fetchall()
            )


def test_parity_accepts_shuffled_daily_objects_and_rejects_missing_or_corrupt_bytes(tmp_path):
    database, mirror = tmp_path / "market.sqlite", tmp_path / "mirror"
    open_connection(database).close()
    seed_legacy_responses(database, (response(90, 0), response(10, 1), response(50, 2)))
    _, fixed = build(database, mirror, "days")
    manifest = fixed.dataset_manifest(DATASET.name)
    part = manifest.partitions[0]
    shuffled = manifest.model_copy(
        update={"partitions": (part.model_copy(update={"objects": tuple(reversed(part.objects))}),)}
    )
    validate_snapshot_parity(
        dataset=DATASET, sqlite_path=database, mirror_root=mirror, manifest=shuffled
    )
    missing = manifest.model_copy(
        update={"partitions": (part.model_copy(update={"objects": part.objects[:-1]}),)}
    )
    with pytest.raises(LakeBuildError, match="omit SQLite partition rows"):
        validate_snapshot_parity(
            dataset=DATASET, sqlite_path=database, mirror_root=mirror, manifest=missing
        )
    path = mirror / part.objects[0].key
    path.write_bytes(path.read_bytes() + b"corruption")
    with pytest.raises(LakeBuildError, match="checksum or size mismatch"):
        validate_snapshot_parity(
            dataset=DATASET, sqlite_path=database, mirror_root=mirror, manifest=manifest
        )


@pytest.mark.parametrize(
    ("changed", "message"),
    [
        ("parquet", "checksum or size mismatch"),
        ("sqlite-body", "values or row order"),
        ("sqlite-field", "values or row order"),
    ],
)
def test_reuse_does_not_waive_final_published_body_check(tmp_path, monkeypatch, changed, message):
    database, mirror = tmp_path / "source.sqlite", tmp_path / "mirror"
    open_connection(database).close()
    seed_legacy_responses(database, (response(1, 1), response(2, 2)))
    _, original = build(database, mirror, "old")
    before = set((mirror / "lake/manifests").rglob("*.json"))
    promote = writer._promote_partitions

    def change_checked_file(mirror_root, built):
        assert all(part.staged_path is None for part in built)
        result = promote(mirror_root, built)
        if changed == "parquet":
            path = mirror_root / built[0].manifest.objects[0].key
            original = path.read_bytes()
            path.write_bytes(bytes([original[0] ^ 1]) + original[1:])
        else:
            (sealed,) = (mirror_root / "lake/staging").glob("*/snapshot.sqlite")
            with closing(sqlite3.connect(sealed)) as conn, conn:
                conn.execute("PRAGMA journal_mode=DELETE")
                if changed == "sqlite-body":
                    conn.execute(
                        "UPDATE equity_web_source_responses SET body_gzip=zeroblob(length(body_gzip))"
                    )
                else:
                    conn.execute("UPDATE equity_web_source_responses SET selected_encoding='ascii'")
        return result

    monkeypatch.setattr(writer, "_promote_partitions", change_checked_file)
    with pytest.raises(LakeBuildError, match=message):
        build(database, mirror, "new", previous=original)
    assert set((mirror / "lake/manifests").rglob("*.json")) == before


def test_checked_objects_decode_once_but_standalone_parity_never_inherits_the_proof(
    tmp_path,
    monkeypatch,
):
    database, mirror = tmp_path / "source.sqlite", tmp_path / "mirror"
    open_connection(database).close()
    seed_legacy_responses(database, (response(1, 1), response(2, 2)))
    _, previous = build(database, mirror, "old")
    seed_legacy_responses(database, (response(3, 3),))
    decoded = []
    validate = writer._validate_parquet

    def observe(*args, **kwargs):
        decoded.append(kwargs["expected_object"].key)
        return validate(*args, **kwargs)

    monkeypatch.setattr(writer, "_validate_parquet", observe)
    _, current = build(database, mirror, "current", previous=previous)
    manifest = current.dataset_manifest(DATASET.name)
    keys = sorted(obj.key for part in manifest.partitions for obj in part.objects)
    assert sorted(decoded) == keys
    decoded.clear()
    validate_snapshot_parity(
        dataset=DATASET, sqlite_path=database, mirror_root=mirror, manifest=manifest
    )
    assert sorted(decoded) == keys
