"""Keep public response identities while changing only physical Parquet grouping."""

from __future__ import annotations

import gzip
import hashlib
import random
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID

import pytest
from tests.helpers.lake_fixture_publication import (
    seed_lake_release_fixture,
    seed_prepared_market_lake_fixture,
)
from tests.helpers.lake_policy import narrow_release_policy
from tests.helpers.lake_release import export_market_fixture
from tests.helpers.master_calendar_native import (
    native_master_calendar_publication as native_master_calendar_publication,
)
from tests.helpers.price_native import native_price_publication as native_price_publication
from tests.helpers.r2_store import MemoryR2Store

from baibai_engine.data_collection.receipts.public_pages.models import EquityWebSourceResponse
from baibai_engine.data_collection.receipts.public_pages.snapshot_contracts import (
    EQUITY_WEB_SOURCE_RESPONSES as DATASET,
)
from baibai_engine.storage.objects.r2 import LakePublishError
from baibai_engine.storage.snapshots import hydrate as hydrate_module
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
from baibai_engine.storage.sqlite.source_cache.equity_web_import import import_responses
from baibai_engine.storage.sqlite.source_cache.lake_origin import (
    LakeStoreOrigin,
    advance_lake_store_origin,
)
from baibai_engine.storage.sqlite.source_cache.schema import open_connection
from baibai_jobs.publication import snapshot_publication as publication
from baibai_jobs.publication import snapshot_write_cli as write_cli
from baibai_jobs.publication.policy import release_policy_for_profile
from baibai_jobs.publication.public_page_verification import (
    history_digests,
    response_digest,
    verify_release_history,
)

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
    narrow_release_policy(monkeypatch, datasets=(DATASET.name,))


def test_old_month_and_new_days_keep_receipts_parent_clock_body_and_hydration(tmp_path):
    database, mirror = tmp_path / "market.sqlite", tmp_path / "mirror"
    open_connection(database).close()
    parent = replace(
        response(90, 30, body=b"\x00non-UTF8\xff"),
        received_at_utc=AT + timedelta(days=30, hours=23, minutes=59),
    )
    child = response(10, 31, parent=parent, body=b"")
    originals = (child, response(50, 2, body=b"malformed but received"), parent)
    import_responses(database, originals)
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
    expected_history = history_digests(database, months={(2026, 10), (2026, 11)})
    cache = LakeObjectCache(root=mirror, source=LocalMirrorSource(mirror))
    for fixed in (old, new):
        with lake_session() as session:
            verify_release_history(
                session,
                release=fixed,
                cache=cache,
                expected_history=expected_history,
                selected_digests={item.receipt_id: response_digest(item) for item in originals},
            )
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
    import_responses(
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
    import_responses(database, (response(90, 0), response(10, 1), response(50, 2)))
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
            import_responses(database, (added,))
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
    import_responses(database, (response(90, 0), response(10, 1), response(50, 2)))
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


def test_publication_keeps_exact_old_months_and_splits_only_changed_periods(tmp_path, monkeypatch):
    database, mirror = tmp_path / "market.sqlite", tmp_path / "legacy"
    open_connection(database).close()
    import_responses(
        database,
        (response(90, 0), response(10, 1), response(80, 31), response(20, 32)),
    )
    path, original = build(
        database, mirror, "legacy-months", dataset=replace(DATASET, object_date_grain=None)
    )
    store = MemoryR2Store()
    seed_lake_release_fixture(mirror_root=mirror, release_manifest_path=path, store=store)
    original_rows = read_rows(mirror, original)
    old_objects = {
        obj.key: store.values[obj.key].body
        for part in original.dataset_manifest(DATASET.name).partitions
        for obj in part.objects
    }
    advance_lake_store_origin(
        database,
        expected=None,
        target=LakeStoreOrigin(original.release_id, hashlib.sha256(path.read_bytes()).hexdigest()),
    )
    monkeypatch.setattr(publication, "lake_verified_git_commit", lambda: "a" * 40)
    # Keep the dataset and release on one fixture clock as real time moves past it.
    fixed_now = AT + timedelta(days=41)
    export = publication.export_market_snapshot
    monkeypatch.setattr(
        publication,
        "export_market_snapshot",
        lambda **kwargs: export(created_at=fixed_now, **kwargs),
    )
    create = publication.create_lake_release
    monkeypatch.setattr(
        publication,
        "create_lake_release",
        lambda **kwargs: create(created_at=fixed_now, **kwargs),
    )
    # A cold mirror proves that prior body files are not the source of these rows.
    for index, (added, expected_puts, sizes) in enumerate(
        (
            (None, 0, (1, 1)),
            (response(30, 33), 3, (1, 3)),
            (response(40, 34), 1, (1, 4)),
            (response(50, 1), 2, (2, 4)),
        )
    ):
        if added is not None:
            import_responses(database, (added,))
        current_mirror = tmp_path / f"fresh-{index}"
        store.put_keys.clear()
        with publication.prepare_market_lake(
            sqlite_path=database,
            mirror_root=current_mirror,
            store=store,
            release_id=f"retained-{index}",
        ) as prepared:
            manifest = prepared.export.datasets[DATASET.name].manifest
            assert manifest.created_at == prepared.release.created_at == fixed_now
            assert tuple(len(part.objects) for part in manifest.partitions) == sizes
            if index < 3:
                assert (
                    manifest.partitions[0].objects
                    == original.dataset_manifest(DATASET.name).partitions[0].objects
                )
            assert all(
                part.sources == (prepared.source_snapshot.ref,) for part in manifest.partitions
            )
            seed_prepared_market_lake_fixture(prepared, store=store)
            current = resolve_release(
                LocalMirrorSource(current_mirror),
                prepared.release.release_id,
                manifest_sha256=prepared.release_sha256,
            )
        assert len([key for key in store.put_keys if key.endswith(".parquet")]) == expected_puts
        with closing(sqlite3.connect(database)) as conn:
            assert (
                read_rows(current_mirror, current)
                == conn.execute(
                    "SELECT * FROM equity_web_source_responses ORDER BY receipt_id"
                ).fetchall()
            )
        assert read_rows(mirror, original) == original_rows
        assert all(store.values[key].body == body for key, body in old_objects.items())


def test_bounded_hydrate_mirror_retains_latest_month_first(tmp_path, monkeypatch):
    database, mirror = tmp_path / "market.sqlite", tmp_path / "mirror"
    open_connection(database).close()
    # Earlier backfills remain genuine data, but the finite scratch budget should
    # serve the newest receipt month first. No receipt or partition is excluded.
    import_responses(database, (response(1, 1), response(2, 30), response(3, 31), response(4, 32)))
    _, release = build(database, mirror, "mixed-months")
    old, recent = release.dataset_manifest(DATASET.name).partitions
    monkeypatch.setattr(write_cli, "MAX_BUFFERED_OBJECT_BYTES", 1)
    budget = sum(obj.bytes for obj in recent.objects)
    keys = write_cli._publication_web_inputs(release, disk_free=budget * 16)
    assert keys == {obj.key for obj in recent.objects}
    assert keys.isdisjoint(obj.key for obj in old.objects)
    assert sum(obj.bytes for obj in recent.objects if obj.key in keys) <= budget
    # A smaller budget can keep the newest day's object without a larger allocation.
    last = recent.objects[-1]
    assert write_cli._publication_web_inputs(release, disk_free=last.bytes * 16) == {last.key}


def test_bounded_hydration_and_export_reuse_only_same_sealed_receipts(tmp_path, monkeypatch):
    database, published = tmp_path / "source.sqlite", tmp_path / "published"
    open_connection(database).close()
    import_responses(database, tuple(response(n, n, body=bytes([n]) * 512) for n in range(1, 5)))
    _, original = build(database, published, "old")
    objects = original.dataset_manifest(DATASET.name).partitions[0].objects
    monkeypatch.setattr(write_cli, "MAX_BUFFERED_OBJECT_BYTES", 1)
    monkeypatch.setattr(hydrate_module, "MAX_BUFFERED_OBJECT_BYTES", 1)

    def keys(budget):
        return write_cli._publication_web_inputs(original, disk_free=budget * 16)

    assert keys(0) == frozenset()
    assert keys(objects[-1].bytes) == {objects[-1].key}
    retained = keys(sum(o.bytes for o in objects))
    assert retained == {o.key for o in objects}
    market, mirror = tmp_path / "target.sqlite", tmp_path / "working"
    open_connection(market).close()
    mirror.mkdir()
    cache = LakeObjectCache(
        root=mirror, source=LocalMirrorSource(published), evict_large_after_read=True
    )

    @contextmanager
    def local_r2_input(**_kwargs):
        with lake_session() as session:
            yield session, cache

    monkeypatch.setattr(write_cli, "open_lake", local_r2_input)
    assert (
        write_cli.main(
            [
                "hydrate-for-daily",
                "--mirror",
                str(mirror),
                "--store",
                str(market),
                "--release",
                original.release_id,
                "--manifest-sha256",
                original.manifest_sha256,
            ]
        )
        == 0
    )
    assert cache.keep_for_export == retained
    assert all((mirror / o.key).is_file() for o in objects)
    expected_origin = LakeStoreOrigin(original.release_id, original.manifest_sha256)
    written = []
    encode = writer._build_period

    def observed(**kwargs):
        written.append(kwargs.get("object_label"))
        return encode(**kwargs)

    monkeypatch.setattr(writer, "_build_period", observed)
    _, quiet = build(market, mirror, "quiet", previous=original, expected_origin=expected_origin)
    assert written == []
    assert quiet.dataset_manifest(DATASET.name).partitions[0].objects == objects
    # Same IDs, clocks and counts are not equivalent to the old body or its ancillary fields.
    with closing(sqlite3.connect(market)) as conn, conn:
        conn.execute(
            "UPDATE equity_web_source_responses SET body_gzip=? WHERE receipt_id=?",
            (gzip.compress(b"late amendment", mtime=0), response(2, 2).receipt_id),
        )
        conn.execute(
            "UPDATE equity_web_source_responses SET selected_encoding='shift_jis' "
            "WHERE receipt_id=?",
            (response(3, 3).receipt_id,),
        )
        conn.execute(
            "DELETE FROM equity_web_source_responses WHERE receipt_id=?",
            (response(4, 4).receipt_id,),
        )
    import_responses(market, (response(5, 5),))
    _, amended = build(market, mirror, "amended", previous=quiet, expected_origin=expected_origin)
    assert written == ["2026-10-03", "2026-10-04", "2026-10-06"]
    _, rebuilt = build(market, tmp_path / "cold", "rebuilt", expected_origin=expected_origin)
    assert (
        amended.dataset_manifest(DATASET.name).partitions[0].objects
        == rebuilt.dataset_manifest(DATASET.name).partitions[0].objects
    )
    assert read_rows(mirror, amended) != read_rows(published, original)
    assert cache.transfers.fetched_objects == len(objects)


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
    import_responses(database, (response(1, 1), response(2, 2)))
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
    import_responses(database, (response(1, 1), response(2, 2)))
    _, previous = build(database, mirror, "old")
    import_responses(database, (response(3, 3),))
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


pytestmark = pytest.mark.usefixtures(
    "native_price_publication", "native_master_calendar_publication"
)


@pytest.mark.parametrize(
    "change",
    [
        None,
        "source",
        "proof_io",
        "append_day",
        "append_month",
        "append_many",
        "append_backfill",
        "mixed_boundary_append",
        "mixed_boundary_new_month",
    ],
)
def test_daily_prepare_consumes_row_proof_and_stages_exact_retained_base(
    tmp_path, monkeypatch, change
):
    from baibai_jobs.publication.snapshot_release import read_pointer_snapshot

    # Both datasets are SQLite-backed; the old single-dataset fixture did not
    # exercise the production requirement that every such manifest name one seal.
    rebuilt_dataset = "jquants.source_pages"
    database, old_mirror = tmp_path / "source.sqlite", tmp_path / "published"
    open_connection(database).close()
    large = change == "append_many"
    rng = random.Random(42)
    previous_rows = (
        tuple(response(i, i, body=rng.randbytes(256 * 1024)) for i in range(1, 21))
        if large
        else (response(1, 1), response(2, 2))
    )
    import_responses(database, previous_rows)
    mixed = change in ("mixed_boundary_append", "mixed_boundary_new_month")
    original_contract = replace(DATASET, object_date_grain=None) if mixed else DATASET
    path, original = build(database, old_mirror, "retained-base", dataset=original_contract)
    narrow_release_policy(monkeypatch, datasets=(DATASET.name, rebuilt_dataset))
    store = MemoryR2Store()
    seed_lake_release_fixture(mirror_root=old_mirror, release_manifest_path=path, store=store)
    base = read_pointer_snapshot(store)
    market, mirror = tmp_path / "target.sqlite", tmp_path / "working"
    open_connection(market).close()
    mirror.mkdir()
    cache = LakeObjectCache(root=mirror, source=LocalMirrorSource(old_mirror))
    if change == "proof_io":

        def unavailable(*_args):
            raise OSError("local proof cannot be written")

        monkeypatch.setattr(write_cli, "save_proof", unavailable)
    with lake_session() as session:
        report = write_cli.hydrate_release(
            session, cache, store=market, release=original, bucket=None, mode="daily"
        )
    assert report.retained_rows is not None
    assert report.retained_rows.last_partition_daily is not mixed
    prior = original.dataset_manifest(DATASET.name)
    assert report.retained_rows.observed_as_of == prior.data_as_of
    for part in prior.partitions:
        for item in part.objects:
            (mirror / item.key).unlink()
    with closing(sqlite3.connect(market)) as conn, conn:
        conn.execute(
            "INSERT INTO jquants_source_pages VALUES(?,?,?,?,?,?,?)",
            (
                "2026-10-01",
                0,
                "financial_summaries",
                '{"date":"2026-10-01"}',
                AT.isoformat(),
                "2026-10-01",
                gzip.compress(b'{"data":[]}'),
            ),
        )
    if change == "source":
        with closing(sqlite3.connect(market)) as conn, conn:
            conn.execute(
                "UPDATE equity_web_source_responses SET body_gzip=? WHERE receipt_id=?",
                (gzip.compress(b"changed!", mtime=0), response(1, 1).receipt_id),
            )
    if change in (
        "append_day",
        "append_month",
        "append_many",
        "append_backfill",
        "mixed_boundary_append",
        "mixed_boundary_new_month",
    ):
        day = 35 if change in ("append_month", "mixed_boundary_new_month") else 21 if large else 3
        suffix = response(21, day, body=rng.randbytes(256 * 1024)) if large else response(3, day)
        import_responses(market, (suffix,))
        if change == "append_backfill":
            import_responses(market, (response(4, 1),))
    retained = change in (
        None,
        "append_day",
        "append_month",
        "append_many",
        "mixed_boundary_new_month",
    )
    appended = retained and change is not None
    built_keys = []
    validate = writer._validate_parquet

    def observe(*args, **kwargs):
        built_keys.append(kwargs["expected_object"].key)
        return validate(*args, **kwargs)

    monkeypatch.setattr(writer, "_validate_parquet", observe)
    monkeypatch.setattr(publication, "lake_verified_git_commit", lambda: "b" * 40)
    original_key = str(original.manifest_key)
    old_release_body = store.values[original_key].body
    old_objects = {obj.key for part in prior.partitions for obj in part.objects}
    old_bodies = {key: store.values[key].body for key in old_objects}
    previous_gets = len(store.get_keys)
    previous_puts = len(store.put_keys)
    with publication.prepare_market_lake(
        sqlite_path=market,
        mirror_root=mirror,
        store=store,
        base=base,
    ) as prepared:
        actual = prepared.export.datasets[DATASET.name].manifest
        if not retained:
            assert not prepared.retained_datasets
            assert actual != prior
        else:
            assert prepared.retained_datasets == {DATASET.name}
            assert actual != prior
            assert actual.producer_git_commit == "b" * 40
            assert actual.coverage_start == prior.coverage_start
            assert actual.coverage_status == prior.coverage_status
            assert actual.totals.rows == prior.totals.rows + int(appended)
            assert actual.totals.objects == prior.totals.objects + int(appended)
            new_parts = {
                tuple(sorted(part.values.items())): part.objects for part in actual.partitions
            }
            for part in prior.partitions:
                assert (
                    new_parts[tuple(sorted(part.values.items()))][: len(part.objects)]
                    == part.objects
                )
            assert all(not (mirror / key).exists() for key in old_objects)
            assert not old_objects.intersection(built_keys), "retained raw was decoded again"
            new = [
                obj
                for part in actual.partitions
                for obj in part.objects
                if obj.key not in old_objects
            ]
            if appended:
                assert len(new) == 1
                assert new[0].rows == 1
                assert (mirror / new[0].key).is_file()
                assert new[0].key in built_keys
                assert actual.data_as_of == suffix.received_at_utc.date()
            else:
                assert actual.totals == prior.totals
                assert actual.data_as_of == prior.data_as_of

        rebuilt = prepared.export.datasets[rebuilt_dataset].manifest
        assert {
            source
            for manifest in (actual, rebuilt)
            for part in manifest.partitions
            for source in part.sources
        } == {prepared.source_snapshot.ref}
        assert prepared.source_snapshot.ref not in {
            source for part in prior.partitions for source in part.sources
        }
        if change == "source":
            # A caller cannot label a different object inventory as retained.
            with pytest.raises(
                LakePublishError, match="retained input differs from the fixed base"
            ):
                publication.stage_prepared_market_lake(
                    replace(
                        prepared,
                        retained_base=original,
                        retained_datasets=frozenset({DATASET.name}),
                    ),
                    store=store,
                )
            assert read_pointer_snapshot(store) == base
        if appended:
            missing = next(iter(old_objects))
            saved = store.values.pop(missing)
            with pytest.raises(LakePublishError, match="retained immutable object is missing"):
                publication.stage_prepared_market_lake(prepared, store=store)
            assert read_pointer_snapshot(store) == base
            store.values[missing] = saved
        staged, _ = publication.stage_prepared_market_lake(prepared, store=store)
        assert staged.base == base
        assert read_pointer_snapshot(store) == base
        fixed = resolve_release(
            SimpleNamespace(read_bytes=store.get_bytes),
            staged.pointer.release_id,
            manifest_sha256=staged.pointer.manifest_sha256,
        )
        assert fixed.dataset_manifest(DATASET.name) == actual
        assert fixed.dataset_manifest(rebuilt_dataset) == rebuilt
        if retained:
            # Read the staged graph without bringing any retained raw object back.
            assert not old_objects.intersection(store.get_keys[previous_gets:])
            assert not old_objects.intersection(store.put_keys[previous_puts:])
            assert (
                fixed.dataset_manifest_sha256[DATASET.name]
                != (original.dataset_manifest_sha256[DATASET.name])
            )
            assert {key: store.values[key].body for key in old_objects} == old_bodies
            assert store.values[original_key].body == old_release_body
        if appended:
            # The new full graph remains readable through the ordinary native hydrate.
            restored = tmp_path / "append-readback.sqlite"
            open_connection(restored).close()
            with lake_session() as session:
                hydrate_market_store(
                    session,
                    release=fixed,
                    cache=LakeObjectCache(
                        root=tmp_path / "append-readback",
                        source=SimpleNamespace(read_bytes=store.get_bytes),
                    ),
                    store=restored,
                    dataset_names=fixed.dataset_names(),
                    catalog=write_cli.LAKE_DATASETS,
                )
            sql = "SELECT * FROM equity_web_source_responses ORDER BY receipt_id"
            with (
                closing(sqlite3.connect(restored)) as current_conn,
                closing(sqlite3.connect(market)) as prior_conn,
            ):
                assert current_conn.execute(sql).fetchall() == prior_conn.execute(sql).fetchall()
            ordinary = writer.export_dataset_snapshot(
                dataset=DATASET,
                mirror_root=tmp_path / "ordinary",
                producer_git_commit="b" * 40,
                source_snapshot=prepared.source_snapshot,
                previous=prior,
            )
            assert [(dict(p.values), p.objects) for p in actual.partitions] == [
                (dict(p.values), p.objects) for p in ordinary.manifest.partitions
            ]
