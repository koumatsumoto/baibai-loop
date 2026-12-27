"""A cold immutable receipt set and its header projection share one Lake release.

The historical v58 seed is finite; current staging uses native v59 membership.
"""

from __future__ import annotations

import hashlib
from collections import defaultdict
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from tests.helpers.external_assessment_responses import response
from tests.helpers.lake_fixture_publication import seed_lake_release_fixture
from tests.helpers.lake_release import market_store
from tests.helpers.legacy_receipt_fixture import legacy_market_schema, seed_legacy_responses
from tests.helpers.r2_store import MemoryR2Store

from baibai_engine.data_collection.receipts.public_pages.receipts import (
    response_digest,
    response_from_snapshot_row,
)
from baibai_engine.data_collection.receipts.public_pages.snapshot_contracts import (
    EQUITY_WEB_RECEIPT_HEADERS as HEADER,
)
from baibai_engine.data_collection.receipts.public_pages.snapshot_contracts import (
    EQUITY_WEB_SOURCE_RESPONSES as RAW,
)
from baibai_engine.storage.objects.r2 import LakePublishError, R2Error
from baibai_engine.storage.snapshots import writer
from baibai_engine.storage.snapshots.duck import lake_session
from baibai_engine.storage.snapshots.keys import current_release_pointer_key, dataset_manifest_key
from baibai_engine.storage.snapshots.models import (
    DatasetManifest,
    L1DatasetSourceRef,
    ManifestTotals,
    ReceiptObjectSetSourceRef,
    ReleaseDatasetPolicy,
    ReleasePolicy,
    canonical_lake_model_bytes,
)
from baibai_engine.storage.snapshots.objects import (
    LakeObjectCache,
    LakeObjectError,
    LocalMirrorSource,
)
from baibai_engine.storage.snapshots.reader import (
    iter_partition_rows,
    resolve_release,
    verify_object,
)
from baibai_engine.storage.snapshots.release import create_release
from baibai_engine.storage.sqlite.source_cache.schema import open_connection, transfer_schema_shape
from baibai_jobs.publication import policy as snapshot_policy
from baibai_jobs.publication import snapshot_release
from baibai_jobs.publication.datasets import LAKE_DATASETS

_OWN = (RAW.name, "jquants.daily_bars", "jquants.short_sale_reports")
_AT = datetime(2026, 10, 31, 23, 59, tzinfo=UTC)


def _objects(manifest: DatasetManifest):
    return {obj.key: obj for part in manifest.partitions for obj in part.objects}


def _write_manifest(mirror: Path, manifest: DatasetManifest) -> Path:
    path = mirror / dataset_manifest_key(dataset=manifest.dataset, build_id=manifest.build_id)
    writer._write_immutable(path, canonical_lake_model_bytes(manifest))
    return path


def _native_object_set(prior: DatasetManifest) -> DatasetManifest:
    source = ReceiptObjectSetSourceRef.from_partitions(prior.partitions)
    return DatasetManifest.model_validate_json(
        canonical_lake_model_bytes(
            prior.model_copy(
                update={
                    "build_id": "receipt-set-cutover",
                    "created_at": datetime.now(UTC),
                    "partitions": tuple(
                        part.model_copy(update={"sources": (source,)}) for part in prior.partitions
                    ),
                }
            )
        )
    )


@pytest.fixture
def graph(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    mirror = tmp_path / "mirror"
    catalog = {name: LAKE_DATASETS[name] for name in _OWN} | {HEADER.name: HEADER}
    policy = ReleasePolicy(
        profile="production",
        policy_version=1,
        datasets=(
            *(
                item
                for item in snapshot_policy.PRODUCTION_RELEASE_POLICY.datasets
                if item.dataset in _OWN
            ),
            ReleaseDatasetPolicy(
                dataset=HEADER.name, required=False, require_complete_coverage=False
            ),
        ),
        max_manifest_bytes=16 * 1024**2,
        max_objects=10_000,
    )
    parent = response("rakuten", "7203", b"received\xff", received_at_utc=_AT)
    child = response(
        "rakuten",
        "7203",
        b"",
        received_at_utc=_AT + timedelta(minutes=2),
        role="iframe",
        attempt_id=parent.attempt_id,
        parent_receipt_id=parent.receipt_id,
    )
    older = response("monex", "6758", b"old", received_at_utc=_AT - timedelta(days=2))
    originals = (child, older, parent)
    # Reconstruct the historical source once, isolated from current v59.
    with monkeypatch.context() as historical:
        legacy_market_schema(historical)
        database = market_store(tmp_path / "old.sqlite")
        assert seed_legacy_responses(database, originals) == 3
        with writer.sealed_sqlite_snapshot(sqlite_path=database, mirror_root=mirror) as snapshot:
            reports = {
                name: writer.export_dataset_snapshot(
                    dataset=replace(catalog[name], object_date_grain=None)
                    if name == RAW.name
                    else catalog[name],
                    source_snapshot=snapshot,
                    mirror_root=mirror,
                    producer_git_commit="a" * 40,
                    build_id="before-" + name.replace(".", "-"),
                )
                for name in _OWN
            }
    transfer_schema_shape.cache_clear()
    path, previous = create_release(
        dataset_manifest_paths=[item.manifest_path for item in reports.values()],
        mirror_root=mirror,
        release_id="previous",
        catalog=catalog,
        policy=policy,
    )
    old_raw = reports[RAW.name].manifest
    old = resolve_release(
        LocalMirrorSource(mirror),
        previous.release_id,
        manifest_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
    )
    store = MemoryR2Store()
    with monkeypatch.context() as historical:
        historical.setattr(snapshot_policy, "PRODUCTION_RELEASE_POLICY", policy)
        historical.setattr(snapshot_release, "LAKE_DATASETS", catalog)
        seed_lake_release_fixture(mirror_root=mirror, release_manifest_path=path, store=store)
    base = snapshot_release.read_pointer_snapshot(store)
    # All subsequent stages use the actual native publication contract.
    policy = policy.model_copy(update={"native_receipt_owner": True})
    monkeypatch.setattr(snapshot_policy, "PRODUCTION_RELEASE_POLICY", policy)
    monkeypatch.setattr(snapshot_release, "LAKE_DATASETS", catalog)
    old_objects = _objects(old_raw)
    old_bytes = {key: store.values[key].body for key in old_objects}

    # The ordinary datasets now genuinely come from a different shared SQLite seal,
    # without any prior raw body in the new working DB.
    hot = market_store(tmp_path / "hot.sqlite")
    with closing(open_connection(hot)) as conn, conn:
        conn.execute("UPDATE jquants_daily_bars SET close=close+3")
        conn.execute("UPDATE jquants_short_sale_reports SET short_seller_name='New Fund'")
        assert (
            conn.execute(
                "SELECT 1 FROM sqlite_schema WHERE name='equity_web_source_responses'"
            ).fetchone()
            is None
        )
    with writer.sealed_sqlite_snapshot(sqlite_path=hot, mirror_root=mirror) as snapshot:
        new_reports = {
            name: writer.export_dataset_snapshot(
                dataset=catalog[name],
                source_snapshot=snapshot,
                mirror_root=mirror,
                producer_git_commit="b" * 40,
                build_id="after-" + name.replace(".", "-"),
            )
            for name in _OWN
            if name != RAW.name
        }
    assert (
        new_reports["jquants.daily_bars"].manifest.partitions[0].sources
        == new_reports["jquants.short_sale_reports"].manifest.partitions[0].sources
        != old_raw.partitions[0].sources
    )
    raw = _native_object_set(old_raw)
    raw_path = _write_manifest(mirror, raw)
    raw_sha = hashlib.sha256(raw_path.read_bytes()).hexdigest()
    ref = L1DatasetSourceRef(
        kind="l1_dataset",
        dataset=raw.dataset,
        build_id=raw.build_id,
        key=dataset_manifest_key(dataset=raw.dataset, build_id=raw.build_id),
        source_id=f"l1-{raw_sha[:24]}",
        sha256=raw_sha,
    )
    # Exact body-free projection of the real verified old originals in the fixture.
    actual = {}
    headers = defaultdict(list)
    cache = LakeObjectCache(root=mirror, source=LocalMirrorSource(mirror))
    with lake_session() as session:
        for part in raw.partitions:
            for obj in part.objects:
                raw_file = cache.materialize(obj)
                verify_object(raw_file, RAW, obj)
                for batch in iter_partition_rows(session, dataset=RAW, paths=(raw_file,)):
                    for row in batch:
                        original = response_from_snapshot_row(row)
                        assert original.receipt_id not in actual
                        actual[original.receipt_id] = original
                        headers[int(part.values["year"]), int(part.values["month"])].append(
                            (
                                *row[:10],
                                response_digest(original),
                                hashlib.sha256(original.body).hexdigest(),
                                obj.key,
                            )
                        )
    assert actual == {item.receipt_id: item for item in originals}
    stage = mirror / "header-fixture-stage"
    stage.mkdir()
    built = [
        writer._build_period(
            dataset=HEADER,
            period=period,
            staging_root=stage,
            rows=sorted(rows),
            sources=(ref,),
        )
        for period, rows in sorted(headers.items())
    ]
    writer._promote_partitions(mirror, built)
    parts = tuple(item.manifest for item in built)
    header = DatasetManifest(
        manifest_version=2,
        dataset=HEADER.name,
        layer=HEADER.layer,
        contract_version=HEADER.contract_version,
        build_id="header-fixture",
        sources=(),
        producer_git_commit="b" * 40,
        created_at=datetime.now(UTC),
        coverage_start=raw.coverage_start,
        data_as_of=raw.data_as_of,
        coverage_status=raw.coverage_status,
        partition_by=HEADER.partition_by,
        partitions=parts,
        totals=ManifestTotals(
            objects=sum(len(part.objects) for part in parts),
            rows=sum(obj.rows for part in parts for obj in part.objects),
            bytes=sum(obj.bytes for part in parts for obj in part.objects),
        ),
    )
    header_path = _write_manifest(mirror, header)
    new_path, new_release = create_release(
        dataset_manifest_paths=[
            raw_path,
            header_path,
            *(report.manifest_path for report in new_reports.values()),
        ],
        mirror_root=mirror,
        release_id="cold-owner",
        catalog=catalog,
        policy=policy,
    )
    return locals()


def _stage(graph):
    return snapshot_release.stage_release(
        mirror_root=graph["mirror"],
        release_manifest_path=graph["new_path"],
        store=graph["store"],
        base=graph["base"],
        retained_base=graph["old"],
        retained_datasets=frozenset({RAW.name}),
    )


def test_existing_stage_accepts_exact_cold_raw_and_new_shared_sqlite_seal(graph):
    store = graph["store"]
    store.put_keys.clear()
    store.get_keys.clear()
    store.head_keys.clear()
    staged = _stage(graph)
    raw_keys = set(graph["old_objects"])
    header_keys = set(_objects(graph["header"]))
    assert not raw_keys.intersection(store.put_keys)
    assert not raw_keys.intersection(store.get_keys)
    assert all(store.head_keys.count(key) == 1 for key in raw_keys)
    assert all(store.put_keys.count(key) == store.get_keys.count(key) == 1 for key in header_keys)
    assert all(
        current_release_pointer_key() not in keys
        for keys in (store.head_keys, store.get_keys, store.put_keys)
    )
    assert {key: store.values[key].body for key in raw_keys} == graph["old_bytes"]
    assert staged.pointer.machine is None  # stage never activates a pointer
    assert snapshot_release.read_pointer_snapshot(store) == graph["base"]

    class Source:
        def read_bytes(self, key):
            return store.get_bytes(key)

    admitted = resolve_release(
        Source(), staged.pointer.release_id, manifest_sha256=staged.pointer.manifest_sha256
    )
    assert admitted.dataset_manifest(RAW.name) == graph["raw"]
    assert admitted.dataset_manifest(HEADER.name) == graph["header"]
    assert (
        admitted.dataset_manifest("jquants.daily_bars")
        == graph["new_reports"]["jquants.daily_bars"].manifest
    )

    # Once this is the retained native graph, the old raw bodies are not required
    # locally for a later unchanged immutable stage. This sets a fixture pointer,
    # not a second production writer or a simulated finished schema migration.
    store.store_object(current_release_pointer_key(), canonical_lake_model_bytes(staged.pointer))
    for key in raw_keys:
        (graph["mirror"] / key).unlink()
    store.put_keys.clear()
    store.get_keys.clear()
    result = snapshot_release.stage_release(
        mirror_root=graph["mirror"],
        release_manifest_path=graph["new_path"],
        store=store,
        base=snapshot_release.read_pointer_snapshot(store),
        retained_base=admitted,
        retained_datasets=frozenset({RAW.name}),
    )
    assert result.transfers.uploaded_objects == 0
    assert not raw_keys.intersection(store.get_keys)
    assert store.put_keys == []


@pytest.mark.parametrize(
    "fault", ["missing-local", "corrupt-local", "missing-remote", "wrong-remote"]
)
def test_first_cutover_never_recreates_old_original(graph, fault):
    key = next(iter(graph["old_objects"]))
    store = graph["store"]
    local = graph["mirror"] / key
    if fault == "missing-local":
        local.unlink()
    elif fault == "corrupt-local":
        local.write_bytes(b"x" + local.read_bytes()[1:])
    elif fault == "missing-remote":
        store.values.pop(key)
    else:
        store.store_object(key, store.values[key].body + b"x")
    store.put_keys.clear()
    with pytest.raises(LakePublishError):
        _stage(graph)
    assert not set(graph["old_objects"]).intersection(store.put_keys)
    assert snapshot_release.read_pointer_snapshot(store) == graph["base"]


def test_new_header_readback_failure_cannot_stage_or_switch(graph, monkeypatch):
    store = graph["store"]
    header_keys = set(_objects(graph["header"]))
    download = store.download_file

    def bad_readback(key, path, **kwargs):
        if key in header_keys:
            raise R2Error("injected new header readback failure")
        return download(key, path, **kwargs)

    monkeypatch.setattr(store, "download_file", bad_readback)
    with pytest.raises(R2Error, match="new header readback"):
        _stage(graph)
    assert snapshot_release.read_pointer_snapshot(store) == graph["base"]
    assert {key: store.values[key].body for key in graph["old_objects"]} == graph["old_bytes"]


def test_cutover_requires_fixed_retained_base(graph):
    with pytest.raises(LakePublishError, match="fixed retained base"):
        snapshot_release.stage_release(
            mirror_root=graph["mirror"],
            release_manifest_path=graph["new_path"],
            store=graph["store"],
            base=graph["base"],
        )


@pytest.mark.parametrize(
    "fault", ["false-digest", "changed-inventory", "mixed-raw", "unrelated-owner"]
)
def test_receipt_set_lineage_is_exact_and_raw_only(graph, fault):
    raw = graph["raw"]
    source = raw.receipt_object_set_source()
    assert source is not None
    if fault == "false-digest":
        false = ReceiptObjectSetSourceRef(
            kind="receipt_object_set",
            dataset=RAW.name,
            source_id="receipt-objects-" + "a" * 24,
            sha256="a" * 64,
        )
        value = raw.model_copy(
            update={
                "partitions": tuple(
                    part.model_copy(update={"sources": (false,)}) for part in raw.partitions
                )
            }
        )
    elif fault == "changed-inventory":
        first, *rest = raw.partitions
        obj = first.objects[0]
        changed = first.model_copy(
            update={"objects": (obj.model_copy(update={"rows": obj.rows + 1}),)}
        )
        value = raw.model_copy(
            update={
                "partitions": (changed, *rest),
                "totals": raw.totals.model_copy(update={"rows": raw.totals.rows + 1}),
            }
        )
    elif fault == "mixed-raw":
        value = raw.model_copy(
            update={
                "partitions": (
                    raw.partitions[0].model_copy(
                        update={
                            "sources": (
                                *raw.partitions[0].sources,
                                graph["old_raw"].partitions[0].sources[0],
                            )
                        }
                    ),
                    *raw.partitions[1:],
                )
            }
        )
    else:
        other = graph["new_reports"]["jquants.daily_bars"].manifest
        value = other.model_copy(
            update={
                "partitions": tuple(
                    part.model_copy(update={"sources": (source,)}) for part in other.partitions
                )
            }
        )
    with pytest.raises(ValueError, match="receipt object set"):
        DatasetManifest.model_validate_json(canonical_lake_model_bytes(value))


@pytest.mark.parametrize(
    "fault",
    [
        "missing-header",
        "wrong-header-source",
        "wrong-header-counts",
        "wrong-header-distribution",
        "mixed-other-seals",
    ],
)
def test_same_release_requires_exact_header_and_preserves_other_seal_guard(graph, fault):
    header = graph["header"]
    paths = [
        graph["raw_path"],
        *(report.manifest_path for report in graph["new_reports"].values()),
    ]
    if fault == "missing-header":
        message = "same fixed raw membership"
    elif fault == "mixed-other-seals":
        paths[2] = graph["reports"]["jquants.short_sale_reports"].manifest_path
        paths.append(graph["header_path"])
        message = "share one SQLite snapshot generation"
    else:
        if fault == "wrong-header-source":
            old = graph["old_raw"]
            ref = L1DatasetSourceRef(
                kind="l1_dataset",
                dataset=old.dataset,
                build_id=old.build_id,
                key=dataset_manifest_key(dataset=old.dataset, build_id=old.build_id),
                source_id=f"l1-{graph['old'].dataset_manifest_sha256[RAW.name][:24]}",
                sha256=graph["old"].dataset_manifest_sha256[RAW.name],
            )
            changed = header.model_copy(
                update={
                    "build_id": "wrong-source-header",
                    "partitions": tuple(
                        part.model_copy(update={"sources": (ref,)}) for part in header.partitions
                    ),
                }
            )
        elif fault == "wrong-header-distribution":
            first, second = header.partitions
            a, b = first.objects[0], second.objects[0]
            changed = header.model_copy(
                update={
                    "build_id": "wrong-distribution-header",
                    "partitions": (
                        first.model_copy(
                            update={"objects": (a.model_copy(update={"rows": a.rows - 1}),)}
                        ),
                        second.model_copy(
                            update={"objects": (b.model_copy(update={"rows": b.rows + 1}),)}
                        ),
                    ),
                }
            )
        else:
            first, *rest = header.partitions
            # Keep a valid manifest's totals, but falsify a partition's raw membership count.
            obj = first.objects[0]
            mutated = first.model_copy(
                update={"objects": (obj.model_copy(update={"rows": obj.rows + 1}),)}
            )
            changed = header.model_copy(
                update={
                    "build_id": "wrong-count-header",
                    "partitions": (mutated, *rest),
                    "totals": header.totals.model_copy(update={"rows": header.totals.rows + 1}),
                }
            )
        paths.append(_write_manifest(graph["mirror"], changed))
        message = "same fixed raw membership"
    with pytest.raises(ValueError, match=message):
        create_release(
            dataset_manifest_paths=paths,
            mirror_root=graph["mirror"],
            release_id="invalid-" + fault,
            catalog=graph["catalog"],
            policy=graph["policy"],
        )


def test_cold_unselected_body_is_not_reverified_until_explicit_read(graph):
    # This is the deliberate contract change, not an all-body integrity claim:
    # immutable metadata/size closure is still required, but unselected body
    # errors cannot be detected until a byte-verifying read actually uses them.
    staged = _stage(graph)
    store = graph["store"]
    store.store_object(current_release_pointer_key(), canonical_lake_model_bytes(staged.pointer))
    current = resolve_release(
        LocalMirrorSource(graph["mirror"]),
        staged.pointer.release_id,
        manifest_sha256=staged.pointer.manifest_sha256,
    )
    for key in graph["old_objects"]:
        (graph["mirror"] / key).unlink()
    key, obj = next(iter(graph["old_objects"].items()))
    prior = store.values[key]
    store.values[key] = replace(prior, body=b"X" + prior.body[1:])
    store.get_keys.clear()
    snapshot_release.stage_release(
        mirror_root=graph["mirror"],
        release_manifest_path=graph["new_path"],
        store=store,
        base=snapshot_release.read_pointer_snapshot(store),
        retained_base=current,
        retained_datasets=frozenset({RAW.name}),
    )
    assert key not in store.get_keys

    class Source:
        def read_bytes(self, item):
            return store.get_bytes(item)

    with pytest.raises(LakeObjectError, match="digest differs"):
        LakeObjectCache(root=graph["mirror"], source=Source()).materialize(obj)


def test_header_cannot_be_published_against_legacy_sqlite_raw(graph):
    # Even an exact derived reference and correct header counts cannot publish
    # the hot half of a cutover while the old raw SQLite authority is current.
    old = graph["old_raw"]
    sha = graph["old"].dataset_manifest_sha256[RAW.name]
    ref = L1DatasetSourceRef(
        kind="l1_dataset",
        dataset=old.dataset,
        build_id=old.build_id,
        key=dataset_manifest_key(dataset=old.dataset, build_id=old.build_id),
        source_id=f"l1-{sha[:24]}",
        sha256=sha,
    )
    header = graph["header"]
    legacy_header = header.model_copy(
        update={
            "build_id": "legacy-header-half-cutover",
            "partitions": tuple(
                part.model_copy(update={"sources": (ref,)}) for part in header.partitions
            ),
        }
    )
    paths = [
        *(report.manifest_path for report in graph["reports"].values()),
        _write_manifest(graph["mirror"], legacy_header),
    ]
    with pytest.raises(ValueError, match="headers require the native receipt object set"):
        create_release(
            dataset_manifest_paths=paths,
            mirror_root=graph["mirror"],
            release_id="half-cutover",
            catalog=graph["catalog"],
            policy=graph["policy"],
        )
