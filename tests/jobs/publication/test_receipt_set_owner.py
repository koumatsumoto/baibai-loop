"""Native receipt-set owner, using the same existing Lake writer and fixed reader.

Current v59 schema and native Machine writer use only isolated fixture originals.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import pytest
from tests.helpers.edinet_native import empty_edinet_input
from tests.helpers.external_assessment_html import monex_eps_section, monex_html
from tests.helpers.external_assessment_publication import (
    _stage,
    pair_responses,
    prepare_plan,
)
from tests.helpers.external_assessment_responses import response
from tests.helpers.master_calendar_native import seed_calendar
from tests.helpers.model_generation import publish_machine_generation
from tests.helpers.native_margin_sources import seed_short_reports
from tests.helpers.price_native import seed_prices
from tests.jobs.publication.test_receipt_object_set_lineage import graph as graph

from baibai_engine.data_collection.receipts.public_pages.capture import (
    EquityWebCapture,
    save_capture,
)
from baibai_engine.data_collection.receipts.public_pages.contract import (
    EQUITY_WEB_SOURCE_RESPONSES_DDL,
)
from baibai_engine.data_collection.receipts.public_pages.receipt_set import FixedReceiptReader
from baibai_engine.data_collection.receipts.public_pages.receipts import (
    EquityWebReceiptError,
    insert_response,
    response_digest,
    snapshot_response_row,
)
from baibai_engine.data_collection.receipts.public_pages.snapshot_contracts import (
    EQUITY_WEB_RECEIPT_HEADERS as HEADER,
)
from baibai_engine.data_collection.receipts.public_pages.snapshot_contracts import (
    EQUITY_WEB_SOURCE_RESPONSES as RAW,
)
from baibai_engine.machine_analysis.generation.contracts import InputSnapshot
from baibai_engine.machine_analysis.observations.external_assessments.monex_receipt import (
    project_monex_eps,
)
from baibai_engine.machine_analysis.observations.external_assessments.normalization import monex
from baibai_engine.machine_analysis.observations.external_assessments.normalization.decode import (
    decode_attempt,
)
from baibai_engine.machine_analysis.observations.external_assessments.store import (
    insert_observations,
    save_observations,
)
from baibai_engine.storage.objects.r2 import LakePublishError
from baibai_engine.storage.snapshots import hydrate as hydrate_owner
from baibai_engine.storage.snapshots import writer
from baibai_engine.storage.snapshots.duck import lake_session
from baibai_engine.storage.snapshots.hydrate import LakeHydrateError, hydrate_market_store
from baibai_engine.storage.snapshots.keys import current_release_pointer_key, dataset_manifest_key
from baibai_engine.storage.snapshots.models import (
    DatasetManifest,
    ManifestTotals,
    ReceiptObjectSetSourceRef,
    ReleaseDatasetPolicy,
    ReleasePolicyError,
    canonical_lake_model_bytes,
)
from baibai_engine.storage.snapshots.objects import (
    LakeObjectCache,
    LakeObjectError,
    LocalMirrorSource,
)
from baibai_engine.storage.snapshots.reader import (
    materialize_partitions,
    resolve_release,
)
from baibai_engine.storage.snapshots.release import create_release
from baibai_engine.storage.snapshots.retained_rows import proof_path
from baibai_engine.storage.snapshots.sources import sha256_file
from baibai_engine.storage.snapshots.transfer import make_market_transfer
from baibai_engine.storage.sqlite.source_cache.lake_origin import (
    LakeStoreOrigin,
    write_lake_store_origin,
)
from baibai_engine.storage.sqlite.source_cache.schema import SQLiteSchemaError, open_connection
from baibai_jobs.acquisition.external_assessments import staging as stages
from baibai_jobs.acquisition.external_assessments.cli import main as manual_capture
from baibai_jobs.acquisition.external_assessments.cohorts import make_plan
from baibai_jobs.acquisition.external_assessments.collection import collector_binding
from baibai_jobs.integration import sources as source_integration
from baibai_jobs.integration.external_assessment_ready import (
    acknowledgement_key,
    load_ready,
    save_ready,
)
from baibai_jobs.integration.external_assessments import (
    QUANTS_DATASET,
    VALUATION_DATASET,
    merge_ready_receipt_set,
    verify_and_seal,
)
from baibai_jobs.publication import machine_pull, snapshot_release, snapshot_write_cli
from baibai_jobs.publication import policy as snapshot_policy
from baibai_jobs.publication import receipt_set as receipt_set_owner
from baibai_jobs.publication import snapshot_publication as publisher
from baibai_jobs.publication.external_assessment_verification import history_digests
from baibai_jobs.publication.lease import _save_handle, acquire, verify_held
from baibai_jobs.publication.machine_current import (
    finish_machine_retirement,
    publish_staged_machine,
)
from baibai_jobs.publication.receipt_set import (
    ReceiptSetHandoff,
    build_receipt_set,
    export_receipt_headers,
    prepared_receipt_reader,
    receipt_intake,
    restore_receipt_set,
)

_NAMES = tuple(column.name for column in HEADER.columns)


def append_receipts(reader, responses, *, proof, **kwargs):
    with receipt_intake(reader, proof=proof) as intake:
        intake.retain(responses)
        return intake.finish(**kwargs)


def _objects(manifest):
    return {obj.key: obj for part in manifest.partitions for obj in part.objects}


class _Source:
    def __init__(self, store):
        self.store = store

    def read_bytes(self, key):
        try:
            return self.store.get_bytes(key)
        except KeyError:
            raise LakeObjectError("missing fixture original") from None


def _header_db(path, release):
    connection = open_connection(path)
    assert connection.execute("PRAGMA user_version").fetchone() == (59,)
    assert connection.execute(
        "SELECT 1 FROM sqlite_schema WHERE name='idx_equity_web_receipt_headers_received_on'"
    ).fetchone() == (1,)
    assert (
        connection.execute(
            "SELECT 1 FROM sqlite_schema WHERE name='equity_web_source_responses'"
        ).fetchone()
        is None
    )
    with connection:
        write_lake_store_origin(
            connection, LakeStoreOrigin(release.release_id, release.manifest_sha256)
        )
    return connection


def _rows(connection):
    return connection.execute(
        "SELECT * FROM equity_web_receipt_headers ORDER BY receipt_id"
    ).fetchall()


def _resolve(mirror, path, identity):
    return resolve_release(
        LocalMirrorSource(mirror),
        identity,
        manifest_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
    )


def _fixture_current(store, staged):
    # Only a MemoryR2 fixture pointer, not a production publication or schema cutover.
    store.store_object(current_release_pointer_key(), canonical_lake_model_bytes(staged.pointer))


@pytest.fixture
def native(graph, tmp_path):
    mirror, store = graph["mirror"], graph["store"]
    db = tmp_path / "actual-header-builder.sqlite"
    with closing(_header_db(db, graph["old"])) as connection, lake_session() as session:
        prepared = build_receipt_set(
            connection,
            session=session,
            cache=LakeObjectCache(root=mirror, source=LocalMirrorSource(mirror)),
            release=graph["old"],
            build_id="actual-raw-cutover",
            producer_git_commit="c" * 40,
        )
        expected_rows = _rows(connection)
    assert _objects(prepared.raw.manifest) == graph["old_objects"]
    assert prepared.raw.new_objects == 0
    assert len(expected_rows) == prepared.raw.manifest.totals.rows == 3
    with writer.sealed_sqlite_snapshot(sqlite_path=db, mirror_root=mirror) as snapshot:
        header = export_receipt_headers(
            source_snapshot=snapshot,
            prepared=prepared,
            mirror_root=mirror,
            producer_git_commit="c" * 40,
            build_id="actual-headers",
        )
    # Independent original Phase-1A fixture and product builder write the same
    # actual physical header objects despite their different lineage manifests.
    assert _objects(header.manifest) == _objects(graph["header"])
    path, release = create_release(
        dataset_manifest_paths=[
            prepared.raw.manifest_path,
            header.manifest_path,
            *(report.manifest_path for report in graph["new_reports"].values()),
        ],
        mirror_root=mirror,
        release_id="actual-receipt-set",
        catalog=graph["catalog"],
        policy=graph["policy"],
    )
    fixed = _resolve(mirror, path, release.release_id)
    staged = snapshot_release.stage_release(
        mirror_root=mirror,
        release_manifest_path=path,
        store=store,
        base=graph["base"],
        retained_base=graph["old"],
        retained_datasets=frozenset({RAW.name}),
    )
    assert staged.pointer.manifest_sha256 == fixed.manifest_sha256
    _fixture_current(store, staged)

    # Daily-like cold working copy: hydrate only the header through the actual
    # existing hydrate owner, and reuse its exact original row proof.
    hot = tmp_path / "hot-receipt-work.sqlite"
    _header_db(hot, fixed).close()
    hot_cache = LakeObjectCache(root=tmp_path / "hot-mirror", source=_Source(store))
    store.get_keys.clear()
    with lake_session() as session:
        hydrated = hydrate_market_store(
            session,
            catalog={HEADER.name: HEADER},
            release=fixed,
            cache=hot_cache,
            store=hot,
            dataset_names=(HEADER.name,),
            prove_retained_dataset=HEADER.name,
        )
    proof = hydrated.retained_rows
    assert proof is not None
    assert proof.rows == len(expected_rows)
    assert (proof.rows, proof.row_sha256) == prepared.header_identity
    assert not set(graph["old_objects"]).intersection(store.get_keys)
    with closing(open_connection(hot)) as connection:
        assert _rows(connection) == expected_rows
    return locals()


def test_native_initial_bijection_and_selected_order(native):
    f = native
    graph, store = f["graph"], f["store"]
    original = {item.receipt_id: item for item in graph["originals"]}
    ids = tuple(original)
    order = (ids[0], ids[2], ids[0], ids[1])
    with closing(open_connection(f["hot"])) as connection, lake_session() as session:
        reader = FixedReceiptReader(
            connection, session=session, cache=f["hot_cache"], release=f["fixed"]
        )
        store.get_keys.clear()
        values = reader.read(order)
        assert values == tuple(original[rid] for rid in order)
        locators = {reader.header(rid).object_key for rid in ids}
        assert set(store.get_keys) == locators
        assert len(store.get_keys) == len(locators) == 2
        for rid, value in original.items():
            header = reader.header(rid)
            assert header is not None
            assert header.response_digest == response_digest(value)
            assert header.body_sha256 == hashlib.sha256(value.body).hexdigest()
        assert reader.read(()) == ()


@pytest.mark.parametrize(
    "fault", ["missing", "object-missing", "object-corrupt", "wrong-digest", "wrong-locator"]
)
def test_selected_native_read_fails_closed(native, fault):
    f = native
    graph, store = f["graph"], f["store"]
    original = graph["originals"][0]
    cache = f["hot_cache"]
    with closing(open_connection(f["hot"])) as connection, lake_session() as session:
        reader = FixedReceiptReader(connection, session=session, cache=cache, release=f["fixed"])
        header = reader.header(original.receipt_id)
        key = header.object_key
        if fault == "missing":
            from uuid import uuid4

            selected = str(uuid4())
        else:
            selected = original.receipt_id
        if fault == "object-missing":
            store.values.pop(key)
        elif fault == "object-corrupt":
            stored = store.values[key]
            store.values[key] = replace(stored, body=b"X" + stored.body[1:])
        elif fault == "wrong-digest":
            with connection:
                connection.execute(
                    "UPDATE equity_web_receipt_headers SET body_sha256=? WHERE receipt_id=?",
                    ("0" * 64, selected),
                )
        elif fault == "wrong-locator":
            other = next(k for k in reader.objects if k != key)
            with connection:
                connection.execute(
                    "UPDATE equity_web_receipt_headers SET object_key=? WHERE receipt_id=?",
                    (other, selected),
                )
        store.get_keys.clear()
        with pytest.raises((EquityWebReceiptError, LakeObjectError)):
            reader.read((selected,))
        assert len(store.get_keys) == (0 if fault == "missing" else 1)


@pytest.mark.parametrize("duplicate", [False, True])
def test_unchanged_receipt_set_retains_exact_raw_and_header_manifest(native, duplicate):
    f = native
    store = f["store"]
    with closing(open_connection(f["hot"])) as conn, lake_session() as session:
        reader = FixedReceiptReader(conn, session=session, cache=f["hot_cache"], release=f["fixed"])
        store.get_keys.clear()
        old = f["graph"]["originals"][0]
        retained = append_receipts(
            reader,
            (old, old) if duplicate else (),
            proof=f["proof"],
            build_id="nothing",
            producer_git_commit="d" * 40,
        )
        assert store.get_keys == ([reader.header(old.receipt_id).object_key] if duplicate else [])
    assert retained.raw.manifest == f["prepared"].raw.manifest
    assert retained.raw.new_objects == 0
    assert retained.retained_header is not None
    with writer.sealed_sqlite_snapshot(
        sqlite_path=f["hot"], mirror_root=f["hot_cache"].root
    ) as snap:
        headers = export_receipt_headers(
            source_snapshot=snap,
            prepared=retained,
            mirror_root=f["hot_cache"].root,
            producer_git_commit="d" * 40,
            build_id="unused-header",
        )
    assert headers.manifest == f["header"].manifest
    assert not (
        f["hot_cache"].root
        / "lake/manifests/datasets/equity_web.receipt_headers/unused-header.json"
    ).exists()


@pytest.mark.parametrize(
    "fault", ["modified-header", "wrong-release", "wrong-header-manifest", "wrong-row-digest"]
)
def test_append_requires_exact_prior_header_hydration(native, fault):
    f = native
    store = f["store"]
    proof = f["proof"]
    with closing(open_connection(f["hot"])) as conn, lake_session() as session:
        reader = FixedReceiptReader(conn, session=session, cache=f["hot_cache"], release=f["fixed"])
        if fault == "modified-header":
            with conn:
                conn.execute("UPDATE equity_web_receipt_headers SET body_sha256=?", ("0" * 64,))
        else:
            key = {
                "wrong-release": "release_sha256",
                "wrong-header-manifest": "dataset_manifest_sha256",
                "wrong-row-digest": "row_sha256",
            }[fault]
            proof = proof.model_copy(update={key: "f" * 64})
        store.get_keys.clear()
        old = _rows(conn)
        with pytest.raises(EquityWebReceiptError, match="verified fixed hydration"):
            append_receipts(
                reader,
                (),
                proof=proof,
                build_id="bad-proof",
                producer_git_commit="d" * 40,
            )
        assert store.get_keys == []
        assert _rows(conn) == old


def test_sealed_header_export_must_match_actual_builder(native):
    f = native
    with closing(open_connection(f["db"])) as connection, connection:
        connection.execute("UPDATE equity_web_receipt_headers SET body_sha256=?", ("a" * 64,))
    with (
        writer.sealed_sqlite_snapshot(sqlite_path=f["db"], mirror_root=f["mirror"]) as snap,
        pytest.raises(EquityWebReceiptError, match="sealed receipt headers differ"),
    ):
        export_receipt_headers(
            source_snapshot=snap,
            prepared=f["prepared"],
            mirror_root=f["mirror"],
            producer_git_commit="c" * 40,
            build_id="tampered-headers",
        )


def _append_and_stage(native, tmp_path, *, responses, expected_additions, build_id):
    f = native
    graph, store = f["graph"], f["store"]
    prior = f["fixed"]
    old_objects = _objects(prior.dataset_manifest(RAW.name))
    cache = f["hot_cache"]
    with closing(open_connection(f["hot"])) as connection, lake_session() as session:
        reader = FixedReceiptReader(connection, session=session, cache=cache, release=prior)
        old_rows = _rows(connection)
        store.get_keys.clear()
        appended = append_receipts(
            reader,
            responses,
            proof=f["proof"],
            build_id=build_id,
            producer_git_commit="d" * 40,
        )
        new_rows = _rows(connection)
        assert len(new_rows) == len(old_rows) + expected_additions
        current_ids = {row[0] for row in old_rows}
        assert [row for row in new_rows if row[0] in current_ids] == old_rows
        new_objs = _objects(appended.raw.manifest)
        assert all(new_objs[key] == obj for key, obj in old_objects.items())
        assert set(store.get_keys) <= set(old_objects)  # only exact supplied duplicates
    with writer.sealed_sqlite_snapshot(sqlite_path=f["hot"], mirror_root=cache.root) as snap:
        hd = export_receipt_headers(
            source_snapshot=snap,
            prepared=appended,
            mirror_root=cache.root,
            producer_git_commit="d" * 40,
            build_id=build_id + "-headers",
        )
    # Existing ordinary datasets are not part of the split; use their exact
    # retained fixture Parquet (no raw prior body hydration).
    paths = []
    with lake_session() as session:
        for name in ("jquants.daily_bars", "jquants.short_sale_reports"):
            report = graph["new_reports"][name]
            materialize_partitions(
                cache, dataset=graph["catalog"][name], partitions=report.manifest.partitions
            )
            paths.append(cache.root / report.manifest_path.relative_to(graph["mirror"]))
    path, rel = create_release(
        dataset_manifest_paths=[appended.raw.manifest_path, hd.manifest_path, *paths],
        mirror_root=cache.root,
        release_id=build_id + "-release",
        catalog=graph["catalog"],
        policy=graph["policy"],
    )
    store.get_keys.clear()
    store.put_keys.clear()
    store.head_keys.clear()
    staged = snapshot_release.stage_release(
        mirror_root=cache.root,
        release_manifest_path=path,
        store=store,
        base=snapshot_release.read_pointer_snapshot(store),
        retained_base=prior,
        retained_datasets=frozenset({RAW.name}),
    )
    new_keys = new_objs.keys() - old_objects.keys()
    assert not set(old_objects).intersection(store.put_keys)
    assert not set(old_objects).intersection(store.get_keys)
    assert all(store.head_keys.count(k) == 1 for k in old_objects)
    assert all(store.put_keys.count(k) == store.get_keys.count(k) == 1 for k in new_keys)
    assert {k: store.values[k].body for k in graph["old_objects"]} == graph["old_bytes"]
    fixed = _resolve(cache.root, path, rel.release_id)
    _fixture_current(store, staged)
    return appended, hd, fixed, new_rows


def _rehydrate(native, tmp_path, fixed, suffix):
    store = native["store"]
    db = tmp_path / f"hot-{suffix}.sqlite"
    _header_db(db, fixed).close()
    cache = LakeObjectCache(root=tmp_path / f"hot-mirror-{suffix}", source=_Source(store))
    with lake_session() as session:
        report = hydrate_market_store(
            session,
            catalog={HEADER.name: HEADER},
            release=fixed,
            cache=cache,
            store=db,
            dataset_names=(HEADER.name,),
            prove_retained_dataset=HEADER.name,
        )
    return {**native, "hot": db, "hot_cache": cache, "fixed": fixed, "proof": report.retained_rows}


def test_late_old_month_same_day_and_existing_parent_append(native, tmp_path):
    graph = native["graph"]
    actual_clock = graph["originals"][0].received_at_utc
    current = response(
        "monex",
        "7203",
        (monex_html("7203") + monex_eps_section()).encode(),
        url=monex.public_url("7203"),
        received_at_utc=actual_clock,
    )
    older = response(
        "monex", "6758", b"earlier retained", received_at_utc=datetime(2026, 9, 29, tzinfo=UTC)
    )
    page = response("rakuten", "9432", b"page", received_at_utc=actual_clock)
    same_clock = response(
        "monex",
        "7203",
        current.body,
        url=current.requested_url,
        received_at_utc=actual_clock,
    )
    original_duplicate = graph["originals"][0]
    appended, hd, fixed, rows = _append_and_stage(
        native,
        tmp_path,
        responses=(original_duplicate, current, older, page, current, same_clock),
        expected_additions=4,
        build_id="real-late-owner",
    )
    assert appended.raw.manifest.coverage_start.isoformat() == "2026-09-29"
    assert appended.raw.manifest.data_as_of == graph["old_raw"].data_as_of
    assert appended.raw.new_objects == 2
    assert hd.manifest.totals.rows == 7
    second = _rehydrate(native, tmp_path, fixed, "late")
    with closing(open_connection(second["hot"])) as connection, lake_session() as session:
        assert _rows(connection) == rows
        reader = FixedReceiptReader(
            connection, session=session, cache=second["hot_cache"], release=fixed
        )
        actual, same = reader.read((current.receipt_id, same_clock.receipt_id))
        assert (actual, same) == (current, same_clock)
        assert actual.receipt_id != same.receipt_id
        assert connection.execute(
            "SELECT count(*) FROM equity_web_receipt_headers WHERE requested_ticker='7203' "
            "AND source='monex' AND received_at_utc=?",
            (actual_clock.isoformat(timespec="microseconds"),),
        ).fetchone() == (2,)
        expected = project_monex_eps(
            current, ticker="7203", cutoff=actual_clock, expected_prices=decode_attempt((current,))
        )
        assert (
            project_monex_eps(
                actual,
                ticker="7203",
                cutoff=actual_clock,
                expected_prices=decode_attempt((actual,)),
            )
            == expected
        )
        assert expected.reference_eps.current_fy.eps_jpy_per_share == -3.5
        assert expected.reference_eps.next_fy.eps_jpy_per_share == 0
    # A child arriving after its page entered the previous native graph is
    # admitted with the exact old parent metadata, without copying the page.
    child = response(
        "rakuten",
        "9432",
        b"iframe",
        role="iframe",
        attempt_id=page.attempt_id,
        parent_receipt_id=page.receipt_id,
        received_at_utc=actual_clock + timedelta(days=1),
    )
    final, hd2, next_fixed, _ = _append_and_stage(
        second,
        tmp_path,
        responses=(child,),
        expected_additions=1,
        build_id="old-parent-child",
    )
    assert final.raw.new_objects == 1
    assert hd2.manifest.totals.rows == 8
    third = _rehydrate(second, tmp_path, next_fixed, "child")
    with closing(open_connection(third["hot"])) as connection, lake_session() as session:
        reader = FixedReceiptReader(
            connection, session=session, cache=third["hot_cache"], release=next_fixed
        )
        assert reader.read((child.receipt_id, page.receipt_id)) == (child, page)


@pytest.mark.parametrize(
    "fault",
    ["same-id-body", "same-id-metadata", "attempt-role", "parent-mismatch", "old-body-missing"],
)
def test_append_rejects_original_conflicts_without_partial_header(native, fault):
    f = native
    graph, store = f["graph"], f["store"]
    original = graph["originals"][0]
    with closing(open_connection(f["hot"])) as connection, lake_session() as session:
        reader = FixedReceiptReader(
            connection, session=session, cache=f["hot_cache"], release=f["fixed"]
        )
        if fault == "same-id-body":
            new = replace(original, body=b"changed original")
        elif fault == "same-id-metadata":
            new = replace(original, requested_url="https://example.invalid/different")
        elif fault == "attempt-role":
            new = response(
                original.source,
                original.requested_ticker,
                original.body,
                role=original.role,
                attempt_id=original.attempt_id,
                parent_receipt_id=original.parent_receipt_id,
                received_at_utc=original.received_at_utc,
            )
        elif fault == "parent-mismatch":
            new = response(
                "rakuten",
                "9999",
                b"iframe",
                role="iframe",
                parent_receipt_id=original.parent_receipt_id,
                received_at_utc=original.received_at_utc,
            )
        else:
            store.values.pop(reader.header(original.receipt_id).object_key)
            new = original
        prior = _rows(connection)
        with pytest.raises((EquityWebReceiptError, LakeObjectError)):
            append_receipts(
                reader,
                (new,),
                proof=f["proof"],
                build_id="conflict-" + fault,
                producer_git_commit="d" * 40,
            )
        assert _rows(connection) == prior


@pytest.mark.parametrize("fault", ["duplicate-receipt", "foreign-parent", "invalid-gzip"])
def test_initial_builder_rejects_invalid_original_membership(graph, tmp_path, fault):
    # A physically valid immutable Parquet file can still contain a conflicting
    # receipt or bad gzip. The initial full projection must not silently omit it.
    mirror = graph["mirror"]
    original = graph["originals"][2]
    if fault == "duplicate-receipt":
        row = snapshot_response_row(replace(original, body=b"contradictory original"))
    elif fault == "foreign-parent":
        row = snapshot_response_row(
            response(
                "rakuten",
                "9999",
                b"iframe",
                role="iframe",
                parent_receipt_id=original.receipt_id,
                received_at_utc=original.received_at_utc,
            )
        )
    else:
        valid = snapshot_response_row(
            response(
                "monex",
                "6758",
                b"received",
                received_at_utc=original.received_at_utc,
            )
        )
        row = (*valid[:10], b"x")
    raw = graph["old_raw"]
    first, *rest = raw.partitions
    stage = mirror / f"bad-original-{fault}"
    stage.mkdir()
    built = writer._build_period(
        dataset=RAW,
        period=(2026, 10),
        staging_root=stage,
        rows=(row,),
        sources=first.sources,
    )
    writer._promote_partitions(mirror, (built,))
    bad = built.manifest.objects[0]
    dirty = raw.model_copy(
        update={
            "build_id": f"dirty-{fault}",
            "partitions": (first.model_copy(update={"objects": (*first.objects, bad)}), *rest),
            "totals": ManifestTotals(
                objects=raw.totals.objects + 1,
                rows=raw.totals.rows + 1,
                bytes=raw.totals.bytes + bad.bytes,
            ),
        }
    )
    path = mirror / dataset_manifest_key(dataset=RAW.name, build_id=dirty.build_id)
    writer._write_immutable(path, canonical_lake_model_bytes(dirty))
    release_path, release = create_release(
        dataset_manifest_paths=[
            path,
            *(
                report.manifest_path
                for name, report in graph["reports"].items()
                if name != RAW.name
            ),
        ],
        mirror_root=mirror,
        release_id=f"dirty-{fault}",
        catalog=graph["catalog"],
        policy=graph["policy"].model_copy(update={"native_receipt_owner": False}),
    )
    fixed = _resolve(mirror, release_path, release.release_id)
    db = tmp_path / "invalid-initial-header.sqlite"
    with closing(_header_db(db, fixed)) as connection, lake_session() as session:
        with pytest.raises(EquityWebReceiptError):
            build_receipt_set(
                connection,
                session=session,
                cache=LakeObjectCache(root=mirror, source=LocalMirrorSource(mirror)),
                release=fixed,
                build_id="rejected-initial",
                producer_git_commit="d" * 40,
            )
        assert _rows(connection) == []
    assert not (
        mirror / dataset_manifest_key(dataset=RAW.name, build_id="rejected-initial")
    ).exists()


def _plan_for_receipts(
    store, *, run_id, source, originals, invalid=False, failed=False, cumulative=False
):
    """Use actual ready/stage/raw bundle owners, not fake parsed observations."""
    plan = make_plan(
        run_id=run_id,
        sources=(source,),
        tickers=tuple(sorted({items[0].requested_ticker for items in originals})),
        cohort_size=1,
        universe_binding="fixture-fixed-master",
        collector_binding=(
            collector_binding(source=source)
            if source in ("monex", "kabumap")
            else "synthetic-retired-collector"
        ),
    )
    by_ticker = {items[0].requested_ticker: items for items in originals}
    stages.save_new_plan(store, plan)
    for index, cohort in enumerate(plan.cohorts):
        source, ticker = cohort.pairs[0]
        raw = by_ticker[ticker]
        observed = None if failed else decode_attempt(raw)
        if invalid:
            observed = observed.model_copy(update={"consensus_target": 999999.0})
        _stage(
            store,
            plan,
            index,
            [
                (
                    source,
                    ticker,
                    "parse_failure" if failed else "observed",
                    raw[0].attempt_id,
                    observed,
                    200,
                )
            ],
            raw,
        )
    return save_ready(store, prepare_plan(store, plan, cumulative=cumulative))


def test_real_multi_plan_receipt_intake_retains_exact_originals_and_streams_new_only(
    native, monkeypatch, tmp_path
):
    f = native
    store, graph, cache, fixed = f["store"], f["graph"], f["hot_cache"], f["fixed"]
    # One plan, two actual cohorts/bundles on the same old UTC day. Another
    # valid plan shares the day. A late older month has retained HTML but its
    # claimed typed interpretation is deliberately false.
    clock = datetime(2026, 10, 31, 23, 59, tzinfo=UTC)
    old_month = clock.replace(month=9, day=30)
    one = pair_responses("monex", "7203", received_at_utc=clock)
    two = pair_responses("monex", "9432", received_at_utc=clock)
    bad = pair_responses("monex", "6758", received_at_utc=old_month)
    other = pair_responses("kabumap", "7203", received_at_utc=clock)
    failed = pair_responses("monex", "8130", received_at_utc=clock, malformed=True)
    refs = [
        _plan_for_receipts(store, run_id="multi-cohort", source="monex", originals=(one, two)),
        _plan_for_receipts(
            store, run_id="bad-parse", source="monex", originals=(bad,), invalid=True
        ),
        _plan_for_receipts(store, run_id="other-source", source="kabumap", originals=(other,)),
        _plan_for_receipts(
            store, run_id="http200-failure", source="monex", originals=(failed,), failed=True
        ),
    ]
    # Independent typed-row expectation from the actual successful original
    # attempts; the retired full-body merge is not a current writer.
    expected = tmp_path / "expected-multi-plan.sqlite"
    open_connection(expected).close()
    assert save_observations(expected, tuple(decode_attempt(raw) for raw in (one, two, other))) == 3
    all_new = (*one, *two, *bad, *other, *failed)
    expected_bundles = []
    for ref, attempts in zip(
        (refs[0], refs[2], refs[3]), ((one, two), (other,), (failed,)), strict=True
    ):
        ready = load_ready(store, ref)
        by_ticker = {
            raw[0].requested_ticker: {item.receipt_id: response_digest(item) for item in raw}
            for raw in attempts
        }
        expected_bundles.append(
            {
                key: by_ticker[ready.plan.cohorts[index].pairs[0][1]]
                for index, (stage, _) in ready.stages.items()
                for key in stage.raw_bundle_keys
            }
        )

    old_objects = _objects(fixed.dataset_manifest(RAW.name))
    native_streams = []
    real = writer._build_period

    def check_stream(**kwargs):
        if kwargs["dataset"] == RAW:
            # Not a tuple/list of all day bodies or all operation responses.
            assert iter(kwargs["rows"]) is kwargs["rows"]
            native_streams.append(kwargs["object_label"])
        return real(**kwargs)

    monkeypatch.setattr(writer, "_build_period", check_stream)
    store.get_keys.clear()
    store.put_keys.clear()
    with closing(open_connection(f["hot"])) as connection, lake_session() as session:
        reader = FixedReceiptReader(connection, session=session, cache=cache, release=fixed)
        state, prepared = merge_ready_receipt_set(
            store,
            refs,
            database=f["hot"],
            reader=reader,
            proof=f["proof"],
            build_id="daily-all-plans",
            producer_git_commit="d" * 40,
        )
        assert not connection.in_transaction
        assert (
            connection.execute(
                "SELECT 1 FROM sqlite_schema WHERE name='equity_web_source_responses'"
            ).fetchone()
            is None
        )
    assert [item["reference"] for item in state["plans"]] == [refs[0], refs[2], refs[3]]
    assert [item["rows_added"] for item in state["plans"]] == [2, 1, 0]
    assert [item["source_responses_added"] for item in state["plans"]] == [2, 1, 1]
    assert state["failed"] == [{"reference": refs[1], "reason": "ValueError"}]
    assert state["selected_digests"] == {item.receipt_id: response_digest(item) for item in all_new}
    assert [plan["bundle_receipts"] for plan in state["plans"]] == expected_bundles
    assert history_digests(f["hot"]) == history_digests(expected)
    assert set(map(tuple, state["changed"])) == {
        (RAW.name, 2026, 9),
        (RAW.name, 2026, 10),
        (VALUATION_DATASET, 2026, 11),
        (QUANTS_DATASET, 2026, 11),
    }
    assert state["history"] == history_digests(
        expected, partitions=set(map(tuple, state["changed"]))
    )
    assert state["before_release_id"] == fixed.release_id
    assert state["before_manifest_sha256"] == fixed.manifest_sha256
    assert "source_history" not in state
    assert native_streams == ["2026-09-30", "2026-10-31"]
    assert prepared.raw.new_objects == 2
    assert prepared.raw.manifest.totals.rows == len(all_new) + len(graph["originals"])
    assert all(_objects(prepared.raw.manifest)[key] == obj for key, obj in old_objects.items())
    assert not set(store.get_keys) & old_objects.keys()
    assert store.put_keys == []  # no ACK or publication was attempted
    assert not list(cache.root.glob(".receipt-intake-*"))
    assert [part.values["month"] for part in prepared.raw.manifest.partitions] == [9, 10, 11]
    prior_reads = len(store.get_keys)
    with pytest.raises(LakePublishError, match="matching original membership contract"):
        verify_and_seal(
            store, {**state, "source_history": {}}, handle=None, directory=cache.root / "wrong-seal"
        )
    assert len(store.get_keys) == prior_reads

    expected_originals = (*all_new, *graph["originals"])
    ordered = tuple(item.receipt_id for item in expected_originals)
    with (
        writer.sealed_sqlite_snapshot(sqlite_path=f["hot"], mirror_root=cache.root) as snap,
        lake_session() as session,
        prepared_receipt_reader(
            source_snapshot=snap, prepared=prepared, session=session, cache=cache
        ) as source,
    ):
        store.get_keys.clear()
        assert source.read(ordered) == expected_originals
        assert source.read(()) == ()
        # These new original files are still local. Only explicitly selected
        # old original objects require a MemoryR2 body read.
        assert set(store.get_keys) == set(old_objects)
        assert source.read((bad[0].receipt_id, failed[0].receipt_id)) == (*bad, *failed)


def test_receipt_intake_rolls_back_conflicting_bundle_and_retains_prior_bundle(native):
    f = native
    clock = datetime(2026, 10, 31, 23, 59, tzinfo=UTC)
    page = response("rakuten", "7203", b"new page", received_at_utc=clock)
    child = response(
        "rakuten",
        "7203",
        b"new iframe",
        role="iframe",
        attempt_id=page.attempt_id,
        parent_receipt_id=page.receipt_id,
        received_at_utc=clock + timedelta(minutes=2),
    )
    invalid = replace(child, requested_ticker="9999")
    independent = response("monex", "6758", b"bundle must roll back", received_at_utc=clock)
    with closing(open_connection(f["hot"])) as connection, lake_session() as session:
        reader = FixedReceiptReader(
            connection, session=session, cache=f["hot_cache"], release=f["fixed"]
        )
        with receipt_intake(reader, proof=f["proof"]) as intake:
            assert intake.retain((page,)) == 1
            with pytest.raises(EquityWebReceiptError, match="same attempt"):
                intake.retain((independent, invalid))
            with pytest.raises(EquityWebReceiptError, match="not retained"):
                intake.read((independent.receipt_id,))
            assert intake.retain((child,)) == 1
            assert intake.retain((page, child)) == 0
            assert intake.read((child.receipt_id, page.receipt_id)) == (child, page)
            prepared = intake.finish(build_id="cross-day", producer_git_commit="d" * 40)
            with pytest.raises(EquityWebReceiptError, match="current header transaction"):
                intake.retain((independent,))
        assert prepared.raw.new_objects == 2
        assert len(_rows(connection)) == 5
        assert not list(f["hot_cache"].root.glob(".receipt-intake-*"))


def test_prepared_reader_rejects_same_count_tampered_headers_before_any_body_read(native):
    f = native
    item = response("monex", "7203", b"new", received_at_utc=datetime(2026, 10, 31, tzinfo=UTC))
    with closing(open_connection(f["hot"])) as connection, lake_session() as session:
        reader = FixedReceiptReader(
            connection, session=session, cache=f["hot_cache"], release=f["fixed"]
        )
        prepared = append_receipts(
            reader,
            (item,),
            proof=f["proof"],
            build_id="prepared-check",
            producer_git_commit="d" * 40,
        )
        with connection:
            connection.execute(
                "UPDATE equity_web_receipt_headers SET body_sha256=? WHERE receipt_id=?",
                ("0" * 64, item.receipt_id),
            )
    f["store"].get_keys.clear()
    with (
        writer.sealed_sqlite_snapshot(
            sqlite_path=f["hot"], mirror_root=f["hot_cache"].root
        ) as snap,
        lake_session() as session,
        pytest.raises(EquityWebReceiptError, match="sealed receipt headers differ"),
        prepared_receipt_reader(
            source_snapshot=snap, prepared=prepared, session=session, cache=f["hot_cache"]
        ),
    ):
        pass
    assert f["store"].get_keys == []


@pytest.mark.parametrize(
    "mode", ["cumulative", "explicit-close", "missing-original", "wrong-digest"]
)
def test_native_intake_reuses_acknowledged_bundle_by_actual_fixed_original(native, tmp_path, mode):
    store = native["store"]
    clock = datetime(2026, 11, 1, 0, 1, tzinfo=UTC)
    a = pair_responses("monex", "6758", received_at_utc=clock)
    b = pair_responses("monex", "7203", received_at_utc=clock)
    # Retain a through the native graph fixture, which simulates a previously
    # successful publication. The real ACK writer is tested separately; this
    # fixture seeds its exact accepted payload for the later read path.
    _, _, fixed, _ = _append_and_stage(
        native, tmp_path, responses=a, expected_additions=1, build_id="old-ack"
    )
    f = _rehydrate(native, tmp_path, fixed, "ack")
    plan = make_plan(
        run_id="ack-plan",
        sources=("monex",),
        tickers=("6758", "7203"),
        cohort_size=1,
        universe_binding="fixture-fixed-master",
        collector_binding=collector_binding(source="monex"),
    )
    stages.save_new_plan(store, plan)
    first_source, first_ticker = plan.cohorts[0].pairs[0]
    assert first_ticker == "6758"
    _stage(
        store,
        plan,
        0,
        [(first_source, first_ticker, "observed", a[0].attempt_id, decode_attempt(a), 200)],
        a,
    )
    initial = prepare_plan(store, plan, cumulative=True)
    first = save_ready(store, initial)
    raw_key = initial.stages[0][0].raw_bundle_keys[0]
    expected_digest = response_digest(a[0]) if mode != "wrong-digest" else "0" * 64
    ack = {
        "format": "external-assessment-integration-ack-v1",
        "reference": first,
        "plan_sha256": plan.plan_sha256,
        "release_id": fixed.release_id,
        "release_manifest_sha256": fixed.manifest_sha256,
        "readback": "verified",
        "expected_pairs": 2,
        "observations": 1,
        "state_counts": initial.accounting["state_counts"],
        "receipt_date_coverage": {"2026-11-01": {"monex": 1}},
        "bundle_receipts": {raw_key: {a[0].receipt_id: expected_digest}},
    }
    store.store_object(acknowledgement_key(plan, first), json.dumps(ack).encode())
    store.delete_object(raw_key)
    if mode == "cumulative":
        _stage(
            store,
            plan,
            1,
            [("monex", "7203", "observed", b[0].attempt_id, decode_attempt(b), 200)],
            b,
        )
        ref = save_ready(store, prepare_plan(store, plan, cumulative=True))
    else:
        ref = save_ready(store, prepare_plan(store, plan, confirmed_partial=True))
    with closing(open_connection(f["hot"])) as conn, lake_session() as session:
        reader = FixedReceiptReader(conn, session=session, cache=f["hot_cache"], release=fixed)
        actual_key = reader.header(a[0].receipt_id).object_key
        if mode == "missing-original":
            store.values.pop(actual_key)
        store.get_keys.clear()
        store.put_keys.clear()
        if mode == "missing-original":
            with pytest.raises(LakeObjectError, match="missing fixture original"):
                merge_ready_receipt_set(
                    store,
                    [ref],
                    database=f["hot"],
                    reader=reader,
                    proof=f["proof"],
                    build_id="failed-ack",
                    producer_git_commit="d" * 40,
                )
            assert len(_rows(conn)) == 4
            assert store.put_keys == []
            return
        state, prepared = merge_ready_receipt_set(
            store,
            [ref],
            database=f["hot"],
            reader=reader,
            proof=f["proof"],
            build_id="reuse-ack",
            producer_git_commit="d" * 40,
        )
        if mode == "wrong-digest":
            assert state["failed"] == [{"reference": ref, "reason": "ValueError"}]
            assert state["selected_digests"] == {}
            assert state["plans"] == []
            assert prepared.raw.new_objects == 0
        else:
            assert state["failed"] == []
            assert len(state["plans"]) == 1
            assert state["plans"][0]["source_responses_added"] == (mode == "cumulative")
            assert state["plans"][0]["bundle_receipts"][raw_key] == {
                a[0].receipt_id: response_digest(a[0])
            }
            assert prepared.raw.new_objects == (mode == "cumulative")
        assert len(_rows(conn)) == 4 + (mode == "cumulative")
        assert (
            conn.execute(
                "SELECT 1 FROM sqlite_schema WHERE name='equity_web_source_responses'"
            ).fetchone()
            is None
        )
        # Exact cumulative reuse doesn't ask for the expired archive; explicit
        # close tries the original bundle first, then uses only its exact ACK.
        assert store.get_keys.count(raw_key) == (0 if mode == "cumulative" else 1)
        assert store.get_keys.count(actual_key) == 1
        assert store.put_keys == []


def test_native_plan_conflict_rolls_back_its_typed_rows_but_keeps_all_originals(native, tmp_path):
    f = native
    store = f["store"]
    clock = datetime(2026, 10, 31, 23, 59, tzinfo=UTC)
    first = pair_responses("monex", "7203", received_at_utc=clock)
    conflict = pair_responses("monex", "9432", received_at_utc=clock)
    healthy = pair_responses("monex", "6758", received_at_utc=clock)
    # A real immutable typed row conflicts only with the second cohort. Both
    # native originals still belong to this operation even if the plan fails.
    prior = decode_attempt(conflict).model_copy(update={"consensus_target": 99999.0})
    expected = tmp_path / "expected-typed-conflict.sqlite"
    open_connection(expected).close()
    save_observations(expected, (prior, decode_attempt(healthy)))
    save_observations(f["hot"], (prior,))
    bad = _plan_for_receipts(
        store, run_id="typed-conflict", source="monex", originals=(first, conflict)
    )
    good = _plan_for_receipts(store, run_id="next-healthy", source="monex", originals=(healthy,))
    with closing(open_connection(f["hot"])) as connection, lake_session() as session:
        reader = FixedReceiptReader(
            connection, session=session, cache=f["hot_cache"], release=f["fixed"]
        )
        result, prepared = merge_ready_receipt_set(
            store,
            [bad, good],
            database=f["hot"],
            reader=reader,
            proof=f["proof"],
            build_id="conflict-retained",
            producer_git_commit="d" * 40,
        )
        assert result["failed"] == [{"reference": bad, "reason": "ObservationConflictError"}]
        assert [item["reference"] for item in result["plans"]] == [good]
        assert result["plans"][0]["rows_added"] == 1
        assert result["plans"][0]["source_responses_added"] == len(healthy)
        assert result["selected_digests"] == {
            item.receipt_id: response_digest(item) for item in (*first, *conflict, *healthy)
        }
        ready = load_ready(store, good)
        (bundle_key,) = ready.stages[0][0].raw_bundle_keys
        assert result["plans"][0]["bundle_receipts"] == {
            bundle_key: {item.receipt_id: response_digest(item) for item in healthy}
        }
        assert prepared.raw.new_objects == 1
        assert len(_rows(connection)) == 6
    assert history_digests(f["hot"]) == history_digests(expected)
    assert set(map(tuple, result["changed"])) == {
        (RAW.name, 2026, 10),
        (VALUATION_DATASET, 2026, 11),
    }
    assert result["before_release_id"] == f["fixed"].release_id
    assert result["before_manifest_sha256"] == f["fixed"].manifest_sha256
    assert result["history"] == history_digests(
        expected, partitions=set(map(tuple, result["changed"]))
    )


@pytest.mark.parametrize("new_original", [False, True])
def test_caught_finalization_failure_cannot_commit_partial_market(
    native, monkeypatch, new_original
):
    f = native
    clock = datetime(2026, 10, 31, 23, 59, tzinfo=UTC)
    items = pair_responses("monex", "7203", received_at_utc=clock)

    def fail(*args, **kwargs):
        raise writer.LakeBuildError("fixture finalization failure")

    if new_original:
        # Header insertion already happened before promoting new objects.
        monkeypatch.setattr(writer, "_promote_partitions", fail)
    else:
        monkeypatch.setattr(receipt_set_owner, "_retained", fail)
    with closing(open_connection(f["hot"])) as connection, lake_session() as session:
        reader = FixedReceiptReader(
            connection, session=session, cache=f["hot_cache"], release=f["fixed"]
        )
        before = _rows(connection)
        typed_query = "SELECT * FROM external_assessment_model_valuation_observations"
        typed_before = connection.execute(typed_query).fetchall()

        def operation():
            with receipt_intake(reader, proof=f["proof"]) as intake:
                insert_observations(connection, (decode_attempt(items),))
                if new_original:
                    intake.retain(items)
                # A caller must not be able to swallow the finish failure and
                # commit either the partial headers or the typed observation.
                with pytest.raises(writer.LakeBuildError, match="finalization failure"):
                    intake.finish(build_id="failed-finalization", producer_git_commit="d" * 40)
                assert not intake.finished
                assert len(_rows(connection)) == len(before) + new_original

        with pytest.raises(EquityWebReceiptError, match="not finalized"):
            operation()
        assert _rows(connection) == before
        assert connection.execute(typed_query).fetchall() == typed_before
        assert not connection.in_transaction
        assert not list(f["hot_cache"].root.glob(".receipt-intake-*"))


@pytest.fixture
def applied_cold_daily(native, tmp_path, monkeypatch, request):
    f = native
    store, fixed = f["store"], f["fixed"]
    mode = getattr(request, "param", False)
    machine_mode = mode in {
        "native-model",
        "native-machine-no-new",
        "native-machine-forward",
        "native-machine-seal",
    }
    no_new = mode is True or mode in {"evict-no-new", "native-machine-no-new"}
    evict = mode == "evict-no-new"
    # Narrow only the fixture dataset inventory, not the active schema/owner.
    catalog = {
        **f["graph"]["catalog"],
        VALUATION_DATASET: publisher.LAKE_DATASETS[VALUATION_DATASET],
    }
    policy = f["graph"]["policy"].model_copy(
        update={
            "datasets": (
                *f["graph"]["policy"].datasets,
                ReleaseDatasetPolicy(
                    dataset=VALUATION_DATASET, required=False, require_complete_coverage=False
                ),
            ),
        }
    )
    monkeypatch.setattr(snapshot_policy, "PRODUCTION_RELEASE_POLICY", policy)
    for module in (snapshot_release, snapshot_write_cli, machine_pull, publisher):
        monkeypatch.setattr(module, "LAKE_DATASETS", catalog)
    monkeypatch.setattr(source_integration, "verified_git_commit", lambda: "d" * 40)
    monkeypatch.setattr(publisher, "lake_verified_git_commit", lambda: "d" * 40)
    market = tmp_path / "daily-cross-process.sqlite"
    _header_db(market, fixed).close()
    mirror = tmp_path / "daily-cross-process-mirror"
    source = _Source(store)
    if evict:
        # Exercise the actual eviction branch without producing megabytes of
        # invented receipts. All real fixture Parquet objects cross this
        # lowered test threshold.
        monkeypatch.setattr(hydrate_owner, "MAX_BUFFERED_OBJECT_BYTES", 1)
    store.get_keys.clear()
    with lake_session() as session:
        report = snapshot_write_cli.hydrate_release(
            session,
            LakeObjectCache(root=mirror, source=source, evict_large_after_read=evict),
            store=market,
            release=fixed,
            bucket=None,
            mode="daily",
        )
    assert report.rows[HEADER.name] == 3
    assert RAW.name not in report.rows
    assert report.retained_rows.dataset == HEADER.name
    assert proof_path(mirror, fixed.manifest_sha256).is_file()
    assert not _objects(fixed.dataset_manifest(RAW.name)).keys() & set(store.get_keys)
    if evict:
        assert all(
            (mirror / obj.key).is_file()
            for obj in _objects(fixed.dataset_manifest(HEADER.name)).values()
        )
        assert all(
            not (mirror / obj.key).exists()
            for name in ("jquants.daily_bars", "jquants.short_sale_reports")
            for obj in _objects(fixed.dataset_manifest(name)).values()
        )

    # Seed native sources once from the same retained ordinary fixture. Only
    # the fixed synthetic source owners are used, not provider calls/stubs.
    as_of = date(2026, 2, 3)
    ordinary = f["graph"]["hot"]
    seed_prices(store, ordinary, tmp_path / "native-price", as_of=as_of)
    seed_calendar(store, ordinary, tmp_path / "native-calendar", as_of=as_of)
    seed_short_reports(store, ordinary, tmp_path / "native-short")
    fixed_edinet = empty_edinet_input(store, tmp_path)
    if machine_mode:
        # Establish a real prior native compact pair before the source operation.
        # The initial fixture graph is historical Lake-only; the existing Machine
        # owner may attach its first paired members without rewriting originals.
        lease, _ = acquire(store, "daily")
        lease_path = tmp_path / "native-machine-lease.json"
        _save_handle(lease_path, lease)
        prior_market = tmp_path / "prior-native-compact-market.sqlite"
        compact = snapshot_write_cli.prepare_market_transfer(
            market,
            prior_market,
            release=fixed,
            mirror=mirror,
            bucket=None,
        )
        assert RAW.name not in compact.removed_rows
        assert compact.removed_rows[HEADER.name] == 3
        runs = tmp_path / "prior-native-runs.sqlite"
        publish_machine_generation(
            runs,
            release_id=fixed.release_id,
            release_sha256=fixed.manifest_sha256,
            as_of=as_of,
        )
        prior_base = snapshot_release.read_pointer_snapshot(store)
        staged = snapshot_release.stage_release(
            mirror_root=mirror,
            release_manifest_path=mirror / fixed.manifest_key,
            store=store,
            base=prior_base,
            retained_base=fixed,
            retained_datasets=frozenset({RAW.name}),
        )
        ready = finish_machine_retirement(
            store, prior_base, while_held=lambda: verify_held(store, lease)
        )
        prior_commit, retired = publish_staged_machine(
            store,
            lake=staged,
            base=ready,
            market=prior_market,
            runs=runs,
            while_held=lambda: verify_held(store, lease),
        )
        assert retired
        base = prior_commit.current
    directory = tmp_path / "integration-actual-applied"
    directory.mkdir()
    if machine_mode:
        received = (
            datetime(2026, 11, 2, tzinfo=UTC)
            if mode == "native-machine-forward"
            else datetime.combine(as_of, datetime.min.time(), tzinfo=UTC)
        )
        new = (
            response(
                "monex",
                "7203",
                (monex_html("7203") + monex_eps_section()).encode(),
                url=monex.public_url("7203"),
                received_at_utc=received,
            ),
        )
    else:
        new = pair_responses(
            "monex", "7203", received_at_utc=datetime(2026, 10, 31, 23, 59, tzinfo=UTC)
        )
    references = (
        []
        if no_new
        else [
            _plan_for_receipts(store, run_id="cold-actual-apply", source="monex", originals=(new,))
        ]
    )
    if mode == "native-machine-seal":
        second = pair_responses("monex", "6758", received_at_utc=new[0].received_at_utc)
        references.append(
            _plan_for_receipts(
                store,
                run_id="native-second-ack",
                source="monex",
                originals=(second,),
                cumulative=True,
            )
        )
    (directory / "plan.json").write_text(
        json.dumps(
            {
                "handoffs": [],
                "edinet_input": fixed_edinet.model_dump(mode="json"),
                "external": references,
            }
        )
    )
    store.get_keys.clear()
    original_pointer = store.values[current_release_pointer_key()].body
    report = source_integration.apply(
        store, directory, market=market, asof=as_of, mirror=mirror, receipt_source=source
    )
    # The actual apply entry wrote the existing JSON report. Discard all
    # in-process ReceiptSetBuild state, read only that JSON in the next owner.
    persisted = json.loads((directory / "applied.json").read_bytes())
    assert persisted == json.loads(json.dumps(report))
    handoff = ReceiptSetHandoff.model_validate(persisted["receipt_set"])
    assert not proof_path(mirror, fixed.manifest_sha256).exists()
    assert handoff.prior_release_id == fixed.release_id
    assert handoff.header_rows == 3 + (not no_new) + (mode == "native-machine-seal")
    assert not _objects(fixed.dataset_manifest(RAW.name)).keys() & set(store.get_keys)
    assert store.values[current_release_pointer_key()].body == original_pointer
    return locals()


@pytest.mark.parametrize("applied_cold_daily", [False, True], indirect=True)
def test_actual_daily_hydrate_apply_and_lake_prepare_use_one_native_receipt_set(applied_cold_daily):
    f = applied_cold_daily
    store, fixed, mirror, market = (f[k] for k in ("store", "fixed", "mirror", "market"))
    handoff = f["handoff"]
    before_pointer = store.values[current_release_pointer_key()].body
    old_objects = _objects(fixed.dataset_manifest(RAW.name))
    store.get_keys.clear()
    store.put_keys.clear()
    base = snapshot_release.read_pointer_snapshot(store)
    with publisher.prepare_market_lake(
        sqlite_path=market,
        mirror_root=mirror,
        store=store,
        as_of=f["as_of"],
        edinet_input=InputSnapshot.model_validate(f["persisted"]["edinet_input"]),
        base=base,
        receipt_set_handoff=handoff,
        release_id="cold-prepared",
    ) as prepared:
        raw = prepared.export.datasets[RAW.name].manifest
        header = prepared.export.datasets[HEADER.name].manifest
        assert prepared.receipt_set.origin == LakeStoreOrigin(
            fixed.release_id, fixed.manifest_sha256
        )
        assert prepared.retained_datasets == {RAW.name}
        assert prepared.export.store_origin == prepared.receipt_set.origin
        assert all(_objects(raw)[key] == value for key, value in old_objects.items())
        assert raw.totals.rows == header.totals.rows == handoff.header_rows
        assert len(_objects(raw)) == len(old_objects) + (not f["no_new"])
        assert all(
            part.sources[0].sha256 == handoff.raw_manifest_sha256 for part in header.partitions
        )
        actual_graph = _resolve(mirror, prepared.release_manifest_path, "cold-prepared")
        assert actual_graph.dataset_manifest(RAW.name) == raw
        assert actual_graph.dataset_manifest(HEADER.name) == header
        assert (VALUATION_DATASET in prepared.export.datasets) == (not f["no_new"])
        if f["no_new"]:
            assert raw == fixed.dataset_manifest(RAW.name)
            assert header == fixed.dataset_manifest(HEADER.name)
        else:
            # Explicit selected new body is read from verified working mirror,
            # not a provider or old original object.
            with (
                lake_session() as session,
                prepared_receipt_reader(
                    source_snapshot=prepared.source_snapshot,
                    prepared=prepared.receipt_set,
                    session=session,
                    cache=LakeObjectCache(root=mirror, source=f["source"]),
                ) as selected,
            ):
                assert selected.read((f["new"][0].receipt_id,)) == f["new"]
    assert not old_objects.keys() & set(store.get_keys)
    assert store.values[current_release_pointer_key()].body == before_pointer
    assert not [key for key in store.put_keys if key.startswith("lake/")]


@pytest.mark.parametrize(
    "fault",
    [
        "missing-local-new",
        "changed-local-new",
        "wrong-origin",
        "wrong-digest",
        "unknown-field",
        "wrong-producer",
        "missing-manifest",
        "wrong-header-count",
        "missing-format",
    ],
)
def test_receipt_set_handoff_rejects_invalid_cross_process_inputs(applied_cold_daily, fault):
    f = applied_cold_daily
    handoff = f["handoff"]
    fixed, mirror = f["fixed"], f["mirror"]
    raw_path = mirror / dataset_manifest_key(dataset=RAW.name, build_id=handoff.raw_build_id)
    prepared = restore_receipt_set(
        handoff, prior=fixed, mirror=mirror, producer_git_commit="d" * 40
    )
    new_key = next(
        iter(
            _objects(prepared.raw.manifest).keys()
            - _objects(fixed.dataset_manifest(RAW.name)).keys()
        )
    )
    producer = "d" * 40
    if fault == "unknown-field":
        with pytest.raises(ValueError, match="Extra inputs"):
            ReceiptSetHandoff.model_validate({**handoff.model_dump(), "filepath": str(raw_path)})
        return
    if fault == "missing-format":
        with pytest.raises(ValueError, match="Field required"):
            ReceiptSetHandoff.model_validate(
                {key: value for key, value in handoff.model_dump().items() if key != "format"}
            )
        return
    if fault == "wrong-origin":
        handoff = handoff.model_copy(update={"prior_release_sha256": "0" * 64})
    elif fault == "wrong-digest":
        handoff = handoff.model_copy(update={"raw_manifest_sha256": "0" * 64})
    elif fault == "wrong-producer":
        producer = "0" * 40
    elif fault == "wrong-header-count":
        handoff = handoff.model_copy(update={"header_rows": handoff.header_rows + 1})
    elif fault == "missing-manifest":
        raw_path.unlink()
    else:
        path = mirror / new_key
        if fault == "missing-local-new":
            path.unlink()
        else:
            path.write_bytes(b"X" + path.read_bytes()[1:])
    f["store"].get_keys.clear()
    with pytest.raises(EquityWebReceiptError):
        restore_receipt_set(handoff, prior=fixed, mirror=mirror, producer_git_commit=producer)
    assert not f["store"].get_keys


@pytest.mark.parametrize("fault", ["no-handoff", "tampered-header"])
def test_actual_prepare_refuses_incomplete_or_changed_applied_receipt_state(
    applied_cold_daily, fault
):
    f = applied_cold_daily
    store, market = f["store"], f["market"]
    handoff = f["handoff"]
    base = snapshot_release.read_pointer_snapshot(store)
    if fault == "tampered-header":
        with closing(open_connection(market)) as conn, conn:
            conn.execute("UPDATE equity_web_receipt_headers SET response_digest=?", ("f" * 64,))
        error = EquityWebReceiptError
        message = "sealed receipt headers differ"
    else:
        handoff = None
        error = LakePublishError
        message = "requires its exact source application handoff"
    before_pointer = store.values[current_release_pointer_key()].body
    store.get_keys.clear()
    store.put_keys.clear()

    def prepare():
        with publisher.prepare_market_lake(
            sqlite_path=market,
            mirror_root=f["mirror"],
            store=store,
            as_of=f["as_of"],
            edinet_input=InputSnapshot.model_validate(f["persisted"]["edinet_input"]),
            base=base,
            receipt_set_handoff=handoff,
            release_id="rejected-cold-state",
        ):
            pytest.fail("incomplete prepared membership was accepted")

    with pytest.raises(error, match=message):
        prepare()
    assert not _objects(f["fixed"].dataset_manifest(RAW.name)).keys() & set(store.get_keys)
    assert not [key for key in store.put_keys if key.startswith("lake/")]
    assert store.values[current_release_pointer_key()].body == before_pointer


def test_native_apply_requires_unconsumed_exact_header_hydration_proof(applied_cold_daily):
    f = applied_cold_daily
    original = f["store"].values[current_release_pointer_key()].body
    f["store"].get_keys.clear()
    f["store"].put_keys.clear()
    before = f["market"].read_bytes()
    assert not proof_path(f["mirror"], f["fixed"].manifest_sha256).exists()
    with pytest.raises(LakePublishError, match="fixed header proof"):
        source_integration._apply_external(
            f["store"], [], market=f["market"], mirror=f["mirror"], receipt_source=f["source"]
        )
    assert f["market"].read_bytes() == before
    assert not f["store"].get_keys
    assert not f["store"].put_keys
    assert f["store"].values[current_release_pointer_key()].body == original


def test_handoff_rejects_digest_valid_but_incomplete_prior_object_set(applied_cold_daily):
    f = applied_cold_daily
    fixed, mirror, handoff = f["fixed"], f["mirror"], f["handoff"]
    prepared = restore_receipt_set(
        handoff, prior=fixed, mirror=mirror, producer_git_commit="d" * 40
    )
    raw = prepared.raw.manifest
    drop = next(iter(_objects(fixed.dataset_manifest(RAW.name))))
    parts = tuple(
        part.model_copy(update={"objects": tuple(obj for obj in part.objects if obj.key != drop)})
        for part in raw.partitions
        if any(obj.key != drop for obj in part.objects)
    )
    native = ReceiptObjectSetSourceRef.from_partitions(parts)
    objects = [obj for part in parts for obj in part.objects]
    bad = DatasetManifest.model_validate_json(
        canonical_lake_model_bytes(
            raw.model_copy(
                update={
                    "build_id": "incomplete-prior-object-set",
                    "partitions": tuple(
                        part.model_copy(update={"sources": (native,)}) for part in parts
                    ),
                    "totals": ManifestTotals(
                        objects=len(objects),
                        rows=sum(obj.rows for obj in objects),
                        bytes=sum(obj.bytes for obj in objects),
                    ),
                }
            )
        )
    )
    payload = canonical_lake_model_bytes(bad)
    path = mirror / dataset_manifest_key(dataset=RAW.name, build_id=bad.build_id)
    writer._write_immutable(path, payload)
    claimed = handoff.model_copy(
        update={
            "raw_build_id": bad.build_id,
            "raw_manifest_sha256": hashlib.sha256(payload).hexdigest(),
            "header_rows": bad.totals.rows,
        }
    )
    f["store"].get_keys.clear()
    with pytest.raises(EquityWebReceiptError, match="retain the fixed originals"):
        restore_receipt_set(claimed, prior=fixed, mirror=mirror, producer_git_commit="d" * 40)
    assert not f["store"].get_keys


def test_prepared_selected_new_body_cannot_refill_from_remote_after_restore(applied_cold_daily):
    f = applied_cold_daily
    store, mirror = f["store"], f["mirror"]
    prepared = restore_receipt_set(
        f["handoff"], prior=f["fixed"], mirror=mirror, producer_git_commit="d" * 40
    )
    (key,) = prepared.local_originals
    path = mirror / key
    # Even if an abandoned remote attempt happened to hold these same bytes,
    # this operation's not-yet-published selected original must be local.
    store.store_object(key, path.read_bytes())
    store.get_keys.clear()
    path.unlink()
    with (
        writer.sealed_sqlite_snapshot(sqlite_path=f["market"], mirror_root=mirror) as snap,
        lake_session() as session,
        prepared_receipt_reader(
            source_snapshot=snap,
            prepared=prepared,
            session=session,
            cache=LakeObjectCache(root=mirror, source=f["source"]),
        ) as selected,
        pytest.raises(LakeObjectError, match="required prepared local"),
    ):
        selected.read((f["new"][0].receipt_id,))
    assert store.get_keys == []


@pytest.mark.parametrize("applied_cold_daily", ["evict-no-new"], indirect=True)
def test_no_new_header_survives_real_hydration_eviction_and_native_stage(applied_cold_daily):
    f = applied_cold_daily
    store, fixed, mirror, market = (f[k] for k in ("store", "fixed", "mirror", "market"))
    prior_pointer = store.values[current_release_pointer_key()].body
    old_raw = _objects(fixed.dataset_manifest(RAW.name))
    old_headers = _objects(fixed.dataset_manifest(HEADER.name))
    with publisher.prepare_market_lake(
        sqlite_path=market,
        mirror_root=mirror,
        store=store,
        as_of=f["as_of"],
        edinet_input=InputSnapshot.model_validate(f["persisted"]["edinet_input"]),
        base=snapshot_release.read_pointer_snapshot(store),
        receipt_set_handoff=f["handoff"],
        release_id="no-new-after-eviction",
    ) as prepared:
        assert prepared.export.datasets[RAW.name].manifest == fixed.dataset_manifest(RAW.name)
        assert prepared.export.datasets[HEADER.name].manifest == fixed.dataset_manifest(HEADER.name)
        assert all((mirror / key).is_file() for key in old_headers)
        store.get_keys.clear()
        store.put_keys.clear()
        staged = snapshot_release.stage_release(
            mirror_root=mirror,
            release_manifest_path=prepared.release_manifest_path,
            store=store,
            base=prepared.serving,
            retained_base=prepared.retained_base,
            retained_datasets=prepared.retained_datasets,
        )
        assert staged.pointer.manifest_sha256 == prepared.release_sha256
        assert not old_raw.keys() & set(store.get_keys)
        assert not old_raw.keys() & set(store.put_keys)
        assert not old_headers.keys() & set(store.put_keys)
    assert store.values[current_release_pointer_key()].body == prior_pointer


@pytest.mark.parametrize(
    "fault", ["none", "raw-rows", "raw-empty", "header-count", "ordinary-count", "invalid-graph"]
)
def test_native_compact_omits_only_cold_originals_not_other_sqlite_counts(
    native, tmp_path, monkeypatch, fault
):
    fixed, store = native["fixed"], native["store"]
    monkeypatch.setattr(snapshot_write_cli, "LAKE_DATASETS", native["graph"]["catalog"])
    market = tmp_path / "compact-native-owner.sqlite"
    _header_db(market, fixed).close()
    mirror = tmp_path / "compact-native-owner-mirror"
    with lake_session() as session:
        snapshot_write_cli.hydrate_release(
            session,
            LakeObjectCache(root=mirror, source=_Source(store)),
            store=market,
            release=fixed,
            bucket=None,
            mode="full",
        )
    with closing(open_connection(market)) as conn, conn:
        if fault in {"raw-rows", "raw-empty"}:
            # Fault injection only: a corrupt working copy resurrected the old
            # raw table with untracked data. Compact transfer must reject it.
            conn.executescript(EQUITY_WEB_SOURCE_RESPONSES_DDL)
            if fault == "raw-rows":
                insert_response(conn, response("monex", "1234", b"unpublished test original"))
        elif fault == "header-count":
            conn.execute("DELETE FROM equity_web_receipt_headers WHERE role='iframe'")
        elif fault == "ordinary-count":
            conn.execute(
                "DELETE FROM jquants_daily_bars WHERE rowid=(SELECT min(rowid) FROM jquants_daily_bars)"
            )
    before = sha256_file(market)
    output = tmp_path / "compact-transfer.sqlite"
    store.get_keys.clear()
    store.put_keys.clear()
    if fault == "invalid-graph":
        # Merely identifying an original as native does not waive the matching
        # header/source graph contract for compact transfer.
        fixed = replace(
            fixed,
            dataset_manifests={
                name: manifest
                for name, manifest in fixed.dataset_manifests.items()
                if name != HEADER.name
            },
        )
        with pytest.raises(ReleasePolicyError, match="same fixed raw membership"):
            make_market_transfer(market, output, release=fixed, catalog=native["graph"]["catalog"])
        assert not output.exists()
        assert sha256_file(market) == before
        assert store.get_keys == store.put_keys == []
        return
    errors = {
        "header-count": "equity_web.receipt_headers holds",
        "ordinary-count": "jquants.daily_bars holds",
    }
    if fault in {"raw-rows", "raw-empty"}:
        with pytest.raises(
            SQLiteSchemaError, match="native Market cannot contain the legacy raw projection"
        ):
            snapshot_write_cli.prepare_market_transfer(
                market, output, release=fixed, mirror=mirror, bucket=None
            )
        assert not output.exists()
    elif fault in errors:
        with pytest.raises(LakeHydrateError, match=errors[fault]):
            snapshot_write_cli.prepare_market_transfer(
                market, output, release=fixed, mirror=mirror, bucket=None
            )
        assert not output.exists()
    else:
        report = snapshot_write_cli.prepare_market_transfer(
            market, output, release=fixed, mirror=mirror, bucket=None
        )
        assert RAW.name not in report.removed_rows
        assert set(report.removed_rows) == set(fixed.dataset_names()) - {RAW.name}
        assert report.removed_rows[HEADER.name] == fixed.dataset_manifest(HEADER.name).totals.rows
        with closing(sqlite3.connect(output)) as conn:
            assert conn.execute("SELECT count(*) FROM equity_web_receipt_headers").fetchone() == (
                0,
            )
            assert conn.execute("SELECT count(*) FROM jquants_daily_bars").fetchone() == (0,)
            assert (
                conn.execute(
                    "SELECT 1 FROM sqlite_schema WHERE name='equity_web_source_responses'"
                ).fetchone()
                is None
            )
    assert sha256_file(market) == before
    assert store.get_keys == store.put_keys == []


def test_manual_capture_cannot_write_untracked_originals_to_native_market(native, tmp_path, capsys):
    # The retired manual import route cannot inject originals or derived
    # observations into the native Market; the only capture route is collect.
    market = native["hot"]
    selected = pair_responses("monex", "7203", received_at_utc=datetime(2026, 10, 31, tzinfo=UTC))
    capture = tmp_path / "manual-native-capture.json"
    save_capture(capture, EquityWebCapture(selected, (selected[0].attempt_id,)))
    before, capture_sha = sha256_file(market), sha256_file(capture)
    with pytest.raises(SystemExit) as error:
        manual_capture(["import", "--input", str(capture), "--db", str(market)])
    assert error.value.code == 2
    output = capsys.readouterr()
    assert output.out == ""
    assert "invalid choice" in output.err
    assert sha256_file(market) == before
    assert sha256_file(capture) == capture_sha
    with closing(open_connection(market)) as conn:
        assert (
            conn.execute(
                "SELECT 1 FROM sqlite_schema WHERE name='equity_web_source_responses'"
            ).fetchone()
            is None
        )
        assert conn.execute(
            "SELECT count(*) FROM external_assessment_model_valuation_observations"
        ).fetchone() == (0,)
