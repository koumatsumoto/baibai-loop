"""Public HTML receipt identity, byte retention and fixed lake release behavior."""

from __future__ import annotations

import gzip
import hashlib
import json
import sqlite3
import uuid
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone

import pytest
from tests.helpers.external_assessment_responses import seed_response
from tests.helpers.lake_fixture_publication import seed_lake_release_fixture
from tests.helpers.lake_policy import narrow_release_policy
from tests.helpers.r2_store import MemoryR2Store

from baibai_engine.data_collection.receipts.public_pages.models import EquityWebSourceResponse
from baibai_engine.data_collection.receipts.public_pages.receipts import (
    EquityWebReceiptError,
    read_responses,
)
from baibai_engine.storage.objects.r2 import LakePublishError
from baibai_engine.storage.snapshots.duck import lake_session
from baibai_engine.storage.snapshots.hydrate import _boundary_daily_batches, hydrate_market_store
from baibai_engine.storage.snapshots.keys import dataset_manifest_key
from baibai_engine.storage.snapshots.models import canonical_lake_model_bytes
from baibai_engine.storage.snapshots.objects import LakeObjectCache, LocalMirrorSource
from baibai_engine.storage.snapshots.reader import resolve_release
from baibai_engine.storage.snapshots.release import create_release
from baibai_engine.storage.snapshots.retained_rows import RowSetDigest, save_proof, take_proof
from baibai_engine.storage.snapshots.writer import (
    export_dataset_snapshot,
    retain_dataset_snapshot,
    sealed_sqlite_snapshot,
)
from baibai_engine.storage.sqlite.source_cache.equity_web_import import import_responses
from baibai_engine.storage.sqlite.source_cache.schema import SQLiteSchemaError, open_connection
from baibai_jobs.publication.datasets import LAKE_DATASETS
from baibai_jobs.publication.policy import release_policy_for_profile
from baibai_jobs.publication.public_page_verification import (
    history_digests,
    response_digest,
    verify_release_history,
)
from baibai_jobs.publication.snapshot_release import (
    read_pointer_snapshot,
    stage_release,
)

DAY = datetime(2026, 9, 30, 23, 59, tzinfo=UTC)
DATASET = "equity_web.source_responses"


def _retain(conn, *, attempt_id=None, **overrides):
    fields = {
        "attempt_id": str(uuid.uuid4()) if attempt_id is None else attempt_id,
        "source": "monex",
        "requested_ticker": "9682",
        "role": "page",
        "parent_receipt_id": None,
        "requested_url": "https://scouter.monex.co.jp/report/theoryDps/9682",
        "received_at_utc": DAY,
        "selected_encoding": "shift_jis",
        "body": b"\x82\xa0\xff\x00",
    }
    fields.update(overrides)
    return seed_response(conn, **fields)


def _received(*, source="monex", attempt_id=None, role="page", parent=None, body=b"original"):
    return EquityWebSourceResponse(
        receipt_id=str(uuid.uuid4()),
        attempt_id=attempt_id or str(uuid.uuid4()),
        source=source,
        requested_ticker="9682",
        role=role,
        parent_receipt_id=parent,
        requested_url=f"https://synthetic.invalid/{source}/{role}",
        received_at_utc=DAY,
        selected_encoding="utf-8",
        body=body,
    )


def test_import_existing_store_preserves_ids_bytes_and_page_first_lineage(tmp_path):
    market = tmp_path / "market.sqlite"
    open_connection(market).close()
    page = _received(source="rakuten")
    iframe = _received(
        source="rakuten", attempt_id=page.attempt_id, role="iframe", parent=page.receipt_id
    )
    assert import_responses(market, (iframe, page)) == 2
    assert import_responses(market, (page, iframe)) == 0
    with closing(sqlite3.connect(market)) as conn:
        assert read_responses(conn, (iframe.receipt_id, page.receipt_id)) == (iframe, page)
        assert conn.execute("SELECT COUNT(*) FROM equity_web_source_responses").fetchone() == (2,)


@pytest.mark.parametrize("conflict", ["changed_receipt", "changed_role_identity", "bad_parent"])
def test_import_conflict_rolls_back_whole_supplied_set(tmp_path, conflict):
    market = tmp_path / "market.sqlite"
    open_connection(market).close()
    existing = _received()
    assert import_responses(market, (existing,)) == 1
    fresh = _received()
    if conflict == "changed_receipt":
        invalid = replace(existing, body=b"changed")
    elif conflict == "changed_role_identity":
        invalid = replace(existing, receipt_id=str(uuid.uuid4()))
    else:
        invalid = _received(
            source="rakuten",
            attempt_id=existing.attempt_id,
            role="iframe",
            parent=existing.receipt_id,
        )
    with pytest.raises(EquityWebReceiptError):
        import_responses(market, (fresh, invalid))
    with closing(sqlite3.connect(market)) as conn:
        assert read_responses(conn, (existing.receipt_id,)) == (existing,)
        assert conn.execute("SELECT COUNT(*) FROM equity_web_source_responses").fetchone() == (1,)


def test_import_refuses_missing_or_obsolete_store_without_creating_it(tmp_path):
    missing = tmp_path / "missing.sqlite"
    with pytest.raises(sqlite3.OperationalError):
        import_responses(missing, (_received(),))
    assert not missing.exists()
    obsolete = tmp_path / "obsolete.sqlite"
    sqlite3.connect(obsolete).close()
    with pytest.raises(SQLiteSchemaError, match="obsolete market SQLite schema"):
        import_responses(obsolete, (_received(),))
    with closing(sqlite3.connect(obsolete)) as conn:
        assert conn.execute("SELECT name FROM sqlite_schema WHERE type='table'").fetchall() == []


def test_import_preserves_non_utf8_bytes_and_rolls_back_duplicate_attempt(tmp_path):
    path = tmp_path / "market.sqlite"
    open_connection(path).close()
    original = replace(_received(body=b"\x82\xa0\xff\x00"), selected_encoding="shift_jis")
    assert import_responses(path, (original,)) == 1
    with closing(open_connection(path)) as conn:
        stored = conn.execute(
            "SELECT body_gzip, selected_encoding, received_on "
            "FROM equity_web_source_responses WHERE receipt_id=?",
            (original.receipt_id,),
        ).fetchone()
        assert stored is not None
        assert gzip.decompress(stored[0]) == original.body
        assert stored[0] == gzip.compress(original.body, mtime=0)
        assert stored[1:] == ("shift_jis", "2026-09-30")
        assert conn.execute("SELECT COUNT(*) FROM tradingview_forecast_snapshots").fetchone() == (
            0,
        )
        with pytest.raises(EquityWebReceiptError, match="identity"):
            import_responses(path, (replace(original, receipt_id=str(uuid.uuid4())),))
        assert not conn.in_transaction
        assert conn.execute("SELECT COUNT(*) FROM equity_web_source_responses").fetchone() == (1,)
        response = read_responses(conn, [original.receipt_id])[0]
        assert response == original
        assert response.body.__repr__() not in repr(response)


def test_rakuten_page_iframe_lineage_and_incomplete_attempts(tmp_path):
    with closing(open_connection(tmp_path / "market.sqlite")) as conn:
        attempt = str(uuid.uuid4())
        page = _retain(
            conn,
            attempt_id=attempt,
            source="rakuten",
            role="page",
            requested_url="https://www.rakuten-sec.co.jp/web/market/search/forecast.html?ric=9682",
        )
        iframe = _retain(
            conn,
            attempt_id=attempt,
            source="rakuten",
            role="iframe",
            parent_receipt_id=page,
            requested_url="https://rakuten-sec.ifis.co.jp/index.php?code=9682",
            received_at_utc=DAY + timedelta(minutes=2),
        )
        assert [item.role for item in read_responses(conn, [iframe, page])] == ["iframe", "page"]
        assert read_responses(conn, [iframe])[0].parent_receipt_id == page
        with pytest.raises(EquityWebReceiptError, match="parent"):
            _retain(conn, source="rakuten", role="iframe", parent_receipt_id=page)
        with pytest.raises(EquityWebReceiptError, match="parent"):
            _retain(
                conn,
                attempt_id=attempt,
                source="rakuten",
                requested_ticker="9709",
                role="iframe",
                parent_receipt_id=page,
            )
        with pytest.raises(EquityWebReceiptError, match="only a Rakuten iframe"):
            _retain(conn, source="monex", role="iframe", parent_receipt_id=page)
        incomplete = str(uuid.uuid4())
        _retain(conn, attempt_id=incomplete)
        _retain(
            conn,
            source="kabumap",
            requested_url="https://jp.kabumap.com/servlets/kabumap/Action?codetext=9682",
        )
        assert conn.execute("SELECT COUNT(*) FROM equity_web_source_responses").fetchone() == (4,)


def test_import_parent_and_attempt_reads_share_the_immediate_write_transaction(
    tmp_path, monkeypatch
):
    path = tmp_path / "market.sqlite"
    open_connection(path).close()
    page = _received(source="rakuten")
    iframe = _received(
        source="rakuten", attempt_id=page.attempt_id, role="iframe", parent=page.receipt_id
    )
    statements = []
    connect = sqlite3.connect
    store_uri = path.resolve().as_uri() + "?mode=rw"

    def traced_connect(database, *args, **kwargs):
        connection = connect(database, *args, **kwargs)
        if database == store_uri:
            connection.set_trace_callback(
                lambda sql: statements.append((sql, connection.in_transaction))
            )
        return connection

    with monkeypatch.context() as guard:
        guard.setattr(sqlite3, "connect", traced_connect)
        assert import_responses(path, (iframe, page)) == 2
    reads = [
        active
        for sql, active in statements
        if sql.startswith(("SELECT attempt_id, source", "SELECT source, requested_ticker"))
    ]
    assert len(reads) == 3
    assert all(reads)
    assert "BEGIN IMMEDIATE" in [sql for sql, _ in statements]
    assert statements[-1][0] == "COMMIT"


def test_import_insert_failure_rolls_back_only_new_receipt(tmp_path):
    path = tmp_path / "market.sqlite"
    open_connection(path).close()
    committed = _received()
    assert import_responses(path, (committed,)) == 1
    with closing(open_connection(path)) as conn:
        conn.execute(
            "CREATE TRIGGER reject_equity_web_insert "
            "BEFORE INSERT ON equity_web_source_responses "
            "BEGIN SELECT RAISE(ABORT, 'injected insert failure'); END"
        )
        with pytest.raises(EquityWebReceiptError, match="identity"):
            import_responses(path, (_received(),))
        assert not conn.in_transaction
        assert conn.execute("SELECT COUNT(*) FROM equity_web_source_responses").fetchone() == (1,)
        assert read_responses(conn, [committed.receipt_id]) == (committed,)


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"attempt_id": "bad"}, "UUID"),
        ({"attempt_id": ""}, "UUID"),
        ({"attempt_id": str(uuid.uuid4()).upper()}, "UUID"),
        ({"source": "unknown"}, "source"),
        ({"role": "other"}, "role"),
        ({"requested_ticker": "9682 "}, "canonical"),
        ({"requested_ticker": "ab12"}, "canonical"),
        ({"requested_url": " "}, "nonempty"),
        ({"selected_encoding": ""}, "nonempty"),
        ({"received_at_utc": DAY.replace(tzinfo=None)}, "UTC aware"),
        ({"received_at_utc": DAY.astimezone(timezone(timedelta(hours=9)))}, "UTC aware"),
        ({"body": "not-bytes"}, "bytes"),
        ({"parent_receipt_id": str(uuid.uuid4())}, "parent"),
    ],
)
def test_invalid_receipts_do_not_mutate_store(tmp_path, overrides, message):
    with closing(open_connection(tmp_path / "market.sqlite")) as conn:
        with pytest.raises(EquityWebReceiptError, match=message):
            _retain(conn, **overrides)
        assert not conn.in_transaction
        assert conn.execute("SELECT COUNT(*) FROM equity_web_source_responses").fetchone() == (0,)


def test_read_responses_preserves_explicit_order_and_rejects_missing_ids(tmp_path):
    with closing(open_connection(tmp_path / "market.sqlite")) as conn:
        first = _retain(conn)
        second = _retain(conn)
        assert [item.receipt_id for item in read_responses(conn, [second, first, second])] == [
            second,
            first,
            second,
        ]
        with pytest.raises(EquityWebReceiptError, match="not retained"):
            read_responses(conn, [str(uuid.uuid4())])
        with pytest.raises(EquityWebReceiptError, match="UUID"):
            read_responses(conn, ["bad"])
        with pytest.raises(EquityWebReceiptError, match="sequence"):
            read_responses(conn, "not-a-sequence-of-IDs")
        assert not conn.in_transaction


def test_complete_and_incomplete_attempts_roundtrip_through_fixed_lake_release(
    tmp_path, monkeypatch
):
    narrow_release_policy(monkeypatch, datasets=(DATASET,))
    market = tmp_path / "market.sqlite"
    with closing(open_connection(market)) as conn:
        attempt = str(uuid.uuid4())
        page = _retain(conn, attempt_id=attempt, source="rakuten", role="page")
        iframe = _retain(
            conn,
            attempt_id=attempt,
            source="rakuten",
            role="iframe",
            parent_receipt_id=page,
            received_at_utc=DAY + timedelta(minutes=2),
        )
        incomplete = _retain(conn, received_at_utc=DAY + timedelta(minutes=3))
        original = read_responses(conn, [iframe, incomplete, page])
    mirror = tmp_path / "mirror"
    with sealed_sqlite_snapshot(sqlite_path=market, mirror_root=mirror) as snapshot:
        manifest = export_dataset_snapshot(
            dataset=LAKE_DATASETS[DATASET],
            mirror_root=mirror,
            producer_git_commit="a" * 40,
            source_snapshot=snapshot,
            build_id="equity-web-l1-test",
        ).manifest_path
    assert [part["values"] for part in json.loads(manifest.read_text())["partitions"]] == [
        {"year": 2026, "month": 9},
        {"year": 2026, "month": 10},
    ]
    manifest_path, _ = create_release(
        dataset_manifest_paths=[manifest],
        mirror_root=mirror,
        release_id="equity-web-fixed-test",
        catalog=LAKE_DATASETS,
        policy=release_policy_for_profile("production"),
    )
    digest = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
    source = LocalMirrorSource(mirror)
    release = resolve_release(source, release_id="equity-web-fixed-test", manifest_sha256=digest)
    assert len(release.manifest.datasets) == 1
    cache = LakeObjectCache(root=mirror, source=source)
    restored = tmp_path / "restored.sqlite"
    open_connection(restored).close()
    with lake_session() as session:
        hydrate_market_store(
            session,
            release=release,
            cache=cache,
            store=restored,
            dataset_names=(DATASET,),
            catalog=LAKE_DATASETS,
        )
    with closing(sqlite3.connect(restored)) as conn:
        assert read_responses(conn, [iframe, incomplete, page]) == original
        assert conn.execute(
            "SELECT received_on, COUNT(*) FROM equity_web_source_responses "
            "GROUP BY received_on ORDER BY received_on"
        ).fetchall() == [("2026-09-30", 1), ("2026-10-01", 2)]
    expected = history_digests(market, months={(2026, 9), (2026, 10)})
    selected = {item.receipt_id: response_digest(item) for item in original}
    with lake_session() as session:
        verify_release_history(
            session,
            release=release,
            cache=cache,
            expected_history=expected,
            selected_digests=selected,
        )
        with pytest.raises(ValueError, match="selected receipt readback mismatch"):
            verify_release_history(
                session,
                release=release,
                cache=cache,
                expected_history=expected,
                selected_digests={**selected, page: "0" * 64},
            )
        with pytest.raises(ValueError, match="changed received history"):
            verify_release_history(
                session,
                release=release,
                cache=cache,
                expected_history={**expected, (2026, 9): "0" * 64},
                selected_digests=selected,
            )


@pytest.fixture
def immutable_web_rows(tmp_path, monkeypatch):
    narrow_release_policy(monkeypatch, datasets=(DATASET,))
    market = tmp_path / "market.sqlite"
    with closing(open_connection(market)) as conn:
        first = _retain(conn, body=b"same length A")
        _retain(conn, received_at_utc=DAY + timedelta(days=1), body=b"next day")
        _retain(conn, received_at_utc=DAY + timedelta(days=2), body=b"another day")
    mirror = tmp_path / "mirror"
    with sealed_sqlite_snapshot(sqlite_path=market, mirror_root=mirror) as snapshot:
        old = export_dataset_snapshot(
            dataset=LAKE_DATASETS[DATASET],
            mirror_root=mirror,
            producer_git_commit="a" * 40,
            source_snapshot=snapshot,
            build_id="immutable-web-old",
        )
    release_path, _ = create_release(
        dataset_manifest_paths=[old.manifest_path],
        mirror_root=mirror,
        release_id="web-old",
        catalog=LAKE_DATASETS,
        policy=release_policy_for_profile("production"),
    )
    remote = MemoryR2Store()
    seed_lake_release_fixture(mirror_root=mirror, release_manifest_path=release_path, store=remote)
    source = LocalMirrorSource(mirror)
    release = resolve_release(
        source,
        release_id="web-old",
        manifest_sha256=hashlib.sha256(release_path.read_bytes()).hexdigest(),
    )
    restored = tmp_path / "restored.sqlite"
    open_connection(restored).close()
    with lake_session() as session:
        hydrated = hydrate_market_store(
            session,
            release=release,
            cache=LakeObjectCache(root=mirror, source=source),
            store=restored,
            dataset_names=(DATASET,),
            catalog=LAKE_DATASETS,
            prove_retained_dataset=DATASET,
        )
    proof = hydrated.retained_rows
    assert proof is not None
    assert proof.rows == 3
    assert proof.observed_as_of == release.dataset_manifest(DATASET).data_as_of
    save_proof(mirror, proof)
    assert take_proof(mirror, release.manifest_sha256) == proof
    assert take_proof(mirror, release.manifest_sha256) is None
    return restored, mirror, release, proof, first, remote


def _attempt_retain(restored, mirror, release, proof):
    with sealed_sqlite_snapshot(sqlite_path=restored, mirror_root=mirror) as snapshot:
        return retain_dataset_snapshot(
            dataset=LAKE_DATASETS[DATASET],
            source_snapshot=snapshot,
            mirror_root=mirror,
            previous=release.dataset_manifest(DATASET),
            proof=proof,
            previous_manifest_sha256=release.dataset_manifest_sha256[DATASET],
            producer_git_commit="b" * 40,
        )


def test_retained_rows_need_no_parquet_reexport_or_local_object_files(immutable_web_rows):
    restored, mirror, release, proof, _, remote = immutable_web_rows
    original = release.dataset_manifest(DATASET)
    object_keys = [item.key for part in original.partitions for item in part.objects]
    # This mirrors the hosted hydrate's deliberate eviction of large verified originals.
    for key in object_keys:
        (mirror / key).unlink()
    report = _attempt_retain(restored, mirror, release, proof)
    assert report is not None
    assert report.manifest != original
    assert report.manifest.producer_git_commit == "b" * 40
    assert report.manifest.build_id != original.build_id
    assert tuple(part.objects for part in report.manifest.partitions) == tuple(
        part.objects for part in original.partitions
    )
    assert report.new_objects == 0
    assert all(not (mirror / key).exists() for key in object_keys)
    successor_path, _ = create_release(
        dataset_manifest_paths=[report.manifest_path],
        mirror_root=mirror,
        release_id="web-next",
        catalog=LAKE_DATASETS,
        policy=release_policy_for_profile("production"),
    )
    base = read_pointer_snapshot(remote)
    previous_puts = list(remote.put_keys)
    previous_gets = list(remote.get_keys)
    stage_release(
        mirror_root=mirror,
        release_manifest_path=successor_path,
        store=remote,
        base=base,
        retained_base=release,
        retained_datasets=frozenset({DATASET}),
    )
    assert not set(object_keys) & set(remote.put_keys[len(previous_puts) :])
    assert not set(object_keys) & set(remote.get_keys[len(previous_gets) :])
    with pytest.raises(LakePublishError, match="fixed serving base"):
        stage_release(
            mirror_root=mirror,
            release_manifest_path=successor_path,
            store=remote,
            base=base,
            retained_base=replace(release, manifest_sha256="0" * 64),
            retained_datasets=frozenset({DATASET}),
        )
    with pytest.raises(LakePublishError, match="retained input differs from the fixed base"):
        stage_release(
            mirror_root=mirror,
            release_manifest_path=successor_path,
            store=remote,
            base=base,
            retained_base=replace(release, dataset_manifest_sha256={DATASET: "0" * 64}),
            retained_datasets=frozenset({DATASET}),
        )
    # Matching raw objects alone cannot grant broader coverage or a different
    # SQLite schema version than the verified base.
    source = report.manifest.partitions[0].sources[0]
    wrong_schema = source.model_copy(
        update={
            "schema_version": source.schema_version + 1,
            "source_id": f"market-v{source.schema_version + 1}-{source.sha256[:24]}",
        }
    )
    for name, updates in (
        ("coverage", {"coverage_status": "complete"}),
        (
            "schema",
            {
                "partitions": tuple(
                    part.model_copy(update={"sources": (wrong_schema,)})
                    for part in report.manifest.partitions
                )
            },
        ),
    ):
        changed = report.manifest.model_copy(update={"build_id": f"unproven-new-{name}", **updates})
        changed_path = mirror / dataset_manifest_key(dataset=DATASET, build_id=changed.build_id)
        changed_path.write_bytes(canonical_lake_model_bytes(changed))
        changed_release_path, _ = create_release(
            dataset_manifest_paths=[changed_path],
            mirror_root=mirror,
            release_id=f"unproven-{name}",
            catalog=LAKE_DATASETS,
            policy=release_policy_for_profile("production"),
        )
        with pytest.raises(LakePublishError, match="retained input differs from the fixed base"):
            stage_release(
                mirror_root=mirror,
                release_manifest_path=changed_release_path,
                store=remote,
                base=base,
                retained_base=release,
                retained_datasets=frozenset({DATASET}),
            )
    obj = remote.values[object_keys[0]]
    remote.values[object_keys[0]] = replace(obj, metadata={**obj.metadata, "sha256": "0" * 64})
    with pytest.raises(LakePublishError, match="metadata postcondition failed"):
        stage_release(
            mirror_root=mirror,
            release_manifest_path=successor_path,
            store=remote,
            base=base,
            retained_base=release,
            retained_datasets=frozenset({DATASET}),
        )
    assert read_pointer_snapshot(remote) == base
    # Missing immutable base node cannot be silently replaced or published.
    remote.values.pop(object_keys[0])
    with pytest.raises(LakePublishError, match="retained immutable object is missing"):
        stage_release(
            mirror_root=mirror,
            release_manifest_path=successor_path,
            store=remote,
            base=base,
            retained_base=release,
            retained_datasets=frozenset({DATASET}),
        )
    assert read_pointer_snapshot(remote) == base


@pytest.mark.parametrize(
    "change", ["same_length_body", "metadata", "new_row", "same_watermark", "missing_row"]
)
def test_retained_rows_are_not_proven_by_count_id_or_date(immutable_web_rows, change):
    restored, mirror, release, proof, first, _ = immutable_web_rows
    with closing(sqlite3.connect(restored)) as conn, conn:
        if change == "same_length_body":
            original = conn.execute(
                "SELECT body_gzip FROM equity_web_source_responses WHERE receipt_id=?", (first,)
            ).fetchone()[0]
            changed = gzip.compress(b"same length B", mtime=0)
            assert len(original) == len(changed)
            conn.execute(
                "UPDATE equity_web_source_responses SET body_gzip=? WHERE receipt_id=?",
                (changed, first),
            )
        elif change == "metadata":
            conn.execute(
                "UPDATE equity_web_source_responses SET selected_encoding='utf-8' WHERE receipt_id=?",
                (first,),
            )
        elif change == "new_row":
            _retain(conn)
        elif change == "same_watermark":
            _retain(conn, received_at_utc=DAY + timedelta(days=2))
        else:
            conn.execute("DELETE FROM equity_web_source_responses WHERE receipt_id=?", (first,))
    assert _attempt_retain(restored, mirror, release, proof) is None


def test_receipt_append_boundary_rejects_duplicate_object_days(immutable_web_rows):
    _, mirror, release, _, _, _ = immutable_web_rows
    last = release.dataset_manifest(DATASET).partitions[-1]
    dataset = LAKE_DATASETS[DATASET]
    first = mirror / last.objects[0].key
    identity = RowSetDigest()
    names = tuple(column.name for column in dataset.columns)
    # Two objects for the same date would not be an ordinary daily layout.
    assert list(_boundary_daily_batches((first, first), names, dataset, last, identity))
    assert not identity.last_partition_daily


def test_retained_rows_belong_to_the_fixed_source_origin(immutable_web_rows):
    restored, mirror, release, proof, _, _ = immutable_web_rows
    assert (
        _attempt_retain(
            restored, mirror, release, proof.model_copy(update={"release_sha256": "0" * 64})
        )
        is None
    )


def test_retained_rows_require_the_observed_prior_watermark(immutable_web_rows):
    restored, mirror, release, proof, _, _ = immutable_web_rows
    assert (
        _attempt_retain(
            restored,
            mirror,
            release,
            proof.model_copy(update={"observed_as_of": proof.observed_as_of - timedelta(days=1)}),
        )
        is None
    )


def test_retaining_requires_the_exact_canonical_predecessor_manifest(immutable_web_rows):
    restored, mirror, release, proof, _, _ = immutable_web_rows
    prior = release.dataset_manifest(DATASET)
    path = mirror / dataset_manifest_key(dataset=DATASET, build_id=prior.build_id)
    # Valid logical JSON but not the immutable canonical bytes we will reuse.
    different_wire = json.dumps(json.loads(path.read_bytes()), indent=2).encode()
    path.write_bytes(different_wire)
    digest = hashlib.sha256(different_wire).hexdigest()
    with sealed_sqlite_snapshot(sqlite_path=restored, mirror_root=mirror) as snapshot:
        assert (
            retain_dataset_snapshot(
                dataset=LAKE_DATASETS[DATASET],
                source_snapshot=snapshot,
                mirror_root=mirror,
                previous=prior,
                proof=proof.model_copy(update={"dataset_manifest_sha256": digest}),
                previous_manifest_sha256=digest,
                producer_git_commit="b" * 40,
            )
            is None
        )
