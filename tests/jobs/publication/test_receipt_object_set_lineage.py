"""A cold immutable receipt set and its header projection share one Lake release.

The native prior original set uses the real intake owner.
"""

from __future__ import annotations

import hashlib
import json
from contextlib import closing, nullcontext
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from tests.helpers.external_assessment_responses import response
from tests.helpers.lake_fixture_publication import seed_lake_release_fixture
from tests.helpers.lake_release import market_store
from tests.helpers.r2_store import MemoryR2Store

from baibai_engine.data_collection.receipts.public_pages.receipt_set import FixedReceiptReader
from baibai_engine.data_collection.receipts.public_pages.snapshot_contracts import (
    EQUITY_WEB_RECEIPT_HEADERS as HEADER,
)
from baibai_engine.data_collection.receipts.public_pages.snapshot_contracts import (
    EQUITY_WEB_SOURCE_RESPONSES as RAW,
)
from baibai_engine.storage.objects.r2 import LakePublishError
from baibai_engine.storage.snapshots import objects as objects_module
from baibai_engine.storage.snapshots import writer
from baibai_engine.storage.snapshots.duck import lake_session
from baibai_engine.storage.snapshots.keys import current_release_pointer_key, dataset_manifest_key
from baibai_engine.storage.snapshots.models import (
    DatasetManifest,
    L1DatasetSourceRef,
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
    resolve_release,
)
from baibai_engine.storage.snapshots.release import create_release
from baibai_engine.storage.sqlite.source_cache.lake_origin import (
    LakeStoreOrigin,
    write_lake_store_origin,
)
from baibai_engine.storage.sqlite.source_cache.schema import open_connection
from baibai_jobs.publication import policy as snapshot_policy
from baibai_jobs.publication import snapshot_cli, snapshot_release, snapshot_write_cli
from baibai_jobs.publication.datasets import LAKE_DATASETS
from baibai_jobs.publication.receipt_set import export_receipt_headers, receipt_intake

_OWN = (RAW.name, "jquants.daily_bars", "jquants.short_sale_reports")
_AT = datetime(2026, 10, 31, 23, 59, tzinfo=UTC)


def _objects(manifest: DatasetManifest):
    return {obj.key: obj for part in manifest.partitions for obj in part.objects}


def _write_manifest(mirror: Path, manifest: DatasetManifest) -> Path:
    path = mirror / dataset_manifest_key(dataset=manifest.dataset, build_id=manifest.build_id)
    writer._write_immutable(path, canonical_lake_model_bytes(manifest))
    return path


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
    older = response("monex", "6758", b"old", received_at_utc=_AT - timedelta(hours=2))
    originals = (child, older, parent)
    # Seed a native prior graph through the real intake/derived-header owner.
    database = market_store(tmp_path / "native-prior.sqlite")
    with writer.sealed_sqlite_snapshot(sqlite_path=database, mirror_root=mirror) as snapshot:
        reports = {
            name: writer.export_dataset_snapshot(
                dataset=catalog[name],
                source_snapshot=snapshot,
                mirror_root=mirror,
                producer_git_commit="a" * 40,
                build_id="before-" + name.replace(".", "-"),
            )
            for name in _OWN
            if name != RAW.name
        }
    policy = policy.model_copy(update={"native_receipt_owner": True})
    monkeypatch.setattr(snapshot_policy, "PRODUCTION_RELEASE_POLICY", policy)
    monkeypatch.setattr(snapshot_release, "LAKE_DATASETS", catalog)
    seed_path, seed_release = create_release(
        dataset_manifest_paths=[item.manifest_path for item in reports.values()],
        mirror_root=mirror,
        release_id="empty-native-prior",
        catalog=catalog,
        policy=policy,
    )
    seed = resolve_release(
        LocalMirrorSource(mirror),
        seed_release.release_id,
        manifest_sha256=hashlib.sha256(seed_path.read_bytes()).hexdigest(),
    )
    with closing(open_connection(database)) as conn, lake_session() as session:
        with conn:
            write_lake_store_origin(conn, LakeStoreOrigin(seed.release_id, seed.manifest_sha256))
        reader = FixedReceiptReader(
            conn,
            session=session,
            cache=LakeObjectCache(root=mirror, source=LocalMirrorSource(mirror)),
            release=seed,
        )
        with receipt_intake(reader, proof=None) as intake:
            intake.retain(originals)
            prepared = intake.finish(
                build_id="native-fixture-originals", producer_git_commit="a" * 40
            )
        expected_rows = conn.execute(
            "SELECT * FROM equity_web_receipt_headers ORDER BY receipt_id"
        ).fetchall()
    raw = prepared.raw.manifest
    raw_path = prepared.raw.manifest_path
    with writer.sealed_sqlite_snapshot(sqlite_path=database, mirror_root=mirror) as snapshot:
        header_report = export_receipt_headers(
            source_snapshot=snapshot,
            prepared=prepared,
            mirror_root=mirror,
            producer_git_commit="a" * 40,
            build_id="native-fixture-headers",
        )
    header = header_report.manifest
    header_path = header_report.manifest_path
    path, previous = create_release(
        dataset_manifest_paths=[
            raw_path,
            header_path,
            *(item.manifest_path for item in reports.values()),
        ],
        mirror_root=mirror,
        release_id="previous",
        catalog=catalog,
        policy=policy,
    )
    old = resolve_release(
        LocalMirrorSource(mirror),
        previous.release_id,
        manifest_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
    )
    store = MemoryR2Store()
    seed_lake_release_fixture(mirror_root=mirror, release_manifest_path=path, store=store)
    base = snapshot_release.read_pointer_snapshot(store)
    old_raw = raw
    old_objects = _objects(raw)
    old_bytes = {key: store.values[key].body for key in old_objects}
    # Ordinary scalar datasets change independently of the exact retained
    # raw/header set, and share their own new SQLite seal.
    hot = market_store(tmp_path / "hot.sqlite")
    with closing(open_connection(hot)) as conn, conn:
        conn.execute("UPDATE jquants_daily_bars SET close=close+3")
        conn.execute("UPDATE jquants_short_sale_reports SET short_seller_name='New Fund'")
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
        != reports["jquants.daily_bars"].manifest.partitions[0].sources
    )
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
    assert not header_keys.intersection(store.put_keys)
    assert not header_keys.intersection(store.get_keys)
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
def test_native_stage_requires_remote_old_original_not_local_copy(graph, fault):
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
    if fault in ("missing-remote", "wrong-remote"):
        with pytest.raises(LakePublishError):
            _stage(graph)
    else:
        _stage(graph)
    assert not set(graph["old_objects"]).intersection(store.put_keys)
    assert snapshot_release.read_pointer_snapshot(store) == graph["base"]


def test_native_stage_requires_fixed_retained_base(graph):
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
                                graph["reports"]["jquants.daily_bars"]
                                .manifest.partitions[0]
                                .sources[0],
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
            old = graph["raw"]
            ref = L1DatasetSourceRef(
                kind="l1_dataset",
                dataset=old.dataset,
                build_id=old.build_id,
                key=dataset_manifest_key(dataset=old.dataset, build_id=old.build_id),
                source_id=f"l1-{'a' * 24}",
                sha256="a" * 64,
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


def legacy_raw_fixture(graph):
    raw = graph["raw"]
    source = graph["reports"]["jquants.daily_bars"].manifest.partitions[0].sources
    old = raw.model_copy(
        update={
            "build_id": "legacy-raw",
            "partitions": tuple(
                part.model_copy(update={"sources": source}) for part in raw.partitions
            ),
        }
    )
    old_path = _write_manifest(graph["mirror"], old)
    return old, old_path


def test_header_cannot_be_published_against_legacy_sqlite_raw(graph):
    # Even an exact derived reference and correct header counts cannot publish
    # the hot half of a cutover while the old raw SQLite authority is current.
    old, old_path = legacy_raw_fixture(graph)
    sha = hashlib.sha256(old_path.read_bytes()).hexdigest()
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
        old_path,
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


def test_fixed_local_mirror_keeps_raw_objects_and_reuses_verified_closure(
    graph, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
):
    origin = graph["mirror"]
    old = graph["old"]
    following = resolve_release(
        LocalMirrorSource(origin),
        graph["new_release"].release_id,
        manifest_sha256=hashlib.sha256(graph["new_path"].read_bytes()).hexdigest(),
    )
    persistent = tmp_path / "persistent-mirror"
    persistent.mkdir()
    unrelated = persistent / "other-local-file"
    unrelated.write_bytes(b"keep")

    def objects(release):
        return {
            item.key: item
            for manifest in release.dataset_manifests.values()
            for item in _objects(manifest).values()
        }

    old_objects = objects(old)
    raw_keys = set(_objects(old.dataset_manifest(RAW.name)))
    following_objects = objects(following)
    assert raw_keys
    assert raw_keys <= following_objects.keys()
    # Exercise both the buffered and streamed path with the real small native fixture.
    threshold = min(item.bytes for item in old_objects.values())
    monkeypatch.setattr(objects_module, "MAX_BUFFERED_OBJECT_BYTES", threshold)
    buffered = {key for key, item in old_objects.items() if item.bytes <= threshold}
    streamed = old_objects.keys() - buffered
    assert buffered
    assert streamed

    gets, streams = [], []
    read = LocalMirrorSource.read_bytes
    download = LocalMirrorSource.download_file

    def traced_read(self, key):
        if self.root == origin:
            gets.append(key)
        return read(self, key)

    def traced_download(self, key, destination, *, max_bytes):
        if self.root == origin:
            streams.append(key)
        download(self, key, destination, max_bytes=max_bytes)

    monkeypatch.setattr(LocalMirrorSource, "read_bytes", traced_read)
    monkeypatch.setattr(LocalMirrorSource, "download_file", traced_download)
    monkeypatch.setattr(
        snapshot_write_cli,
        "open_lake_source",
        lambda *, mirror, bucket: nullcontext(LocalMirrorSource(origin if bucket else mirror)),
    )

    def mirror(release, *, remote=True):
        return snapshot_cli.main(
            [
                "mirror",
                "--mirror",
                str(persistent),
                "--release",
                release.release_id,
                "--manifest-sha256",
                release.manifest_sha256,
                *(["--bucket", "fixture"] if remote else []),
            ]
        )

    assert mirror(old) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["complete"] is True
    assert report["manifest_sha256"] == old.manifest_sha256
    assert report["objects"] == len(old_objects)
    assert report["bytes"] == sum(item.bytes for item in old_objects.values())
    assert report["dataset_coverage"][RAW.name] == "partial"
    assert report["transfers"] == {
        "fetched_objects": len(old_objects),
        "fetched_bytes": report["bytes"],
        "reused_objects": 0,
        "reused_bytes": 0,
    }
    assert set(gets) & old_objects.keys() == buffered
    assert set(streams) == streamed
    assert len(streams) == len(streamed)
    assert all(
        (persistent / key).stat().st_size == item.bytes
        and hashlib.sha256((persistent / key).read_bytes()).hexdigest() == item.sha256
        for key, item in old_objects.items()
    )
    assert (persistent / old.manifest_key).read_bytes() == (origin / old.manifest_key).read_bytes()
    assert current_release_pointer_key() not in gets
    assert not (persistent / current_release_pointer_key()).exists()

    gets.clear()
    streams.clear()
    assert mirror(old) == 0
    repeated = json.loads(capsys.readouterr().out)
    assert repeated["transfers"]["fetched_objects"] == 0
    assert repeated["transfers"]["fetched_bytes"] == 0
    assert repeated["transfers"]["reused_objects"] == len(old_objects)
    assert not set(gets) & old_objects.keys()
    assert not streams

    # Offline verification must reject a missing or changed original, not certify a subset.
    key = sorted(raw_keys)[-1]
    original = (persistent / key).read_bytes()
    (persistent / key).unlink()
    assert mirror(old, remote=False) == 1
    failure = capsys.readouterr()
    assert not failure.out
    assert "lake object is not readable" in failure.err
    (persistent / key).write_bytes(b"X" + original[1:])
    assert mirror(old, remote=False) == 1
    failure = capsys.readouterr()
    assert not failure.out
    assert "cached lake object differs" in failure.err
    assert (persistent / key).read_bytes() != original

    gets.clear()
    streams.clear()
    assert mirror(old) == 0
    repaired = json.loads(capsys.readouterr().out)
    assert repaired["transfers"]["fetched_objects"] == 1
    assert repaired["transfers"]["reused_objects"] == len(old_objects) - 1
    assert (persistent / key).read_bytes() == original
    assert (set(gets) | set(streams)) & old_objects.keys() == {key}
    assert mirror(old, remote=False) == 0
    assert json.loads(capsys.readouterr().out)["complete"] is True

    # A new release can retain the cold originals while new scalar objects arrive.
    gets.clear()
    streams.clear()
    assert mirror(following) == 0
    rolled = json.loads(capsys.readouterr().out)
    reused = old_objects.keys() & following_objects.keys()
    fetched = following_objects.keys() - old_objects.keys()
    assert reused
    assert fetched
    assert rolled["transfers"]["reused_objects"] == len(reused)
    assert rolled["transfers"]["fetched_objects"] == len(fetched)
    assert (set(gets) | set(streams)) & following_objects.keys() == fetched
    assert all(
        (persistent / key).is_file() for key in old_objects.keys() | following_objects.keys()
    )
    assert unrelated.read_bytes() == b"keep"
    assert not (persistent / current_release_pointer_key()).exists()

    # A missing manifest cannot be rehabilitated into a complete offline mirror.
    manifest = following.dataset_manifest(RAW.name)
    manifest_path = persistent / dataset_manifest_key(dataset=RAW.name, build_id=manifest.build_id)
    manifest_path.unlink()
    assert mirror(following, remote=False) == 1
    failure = capsys.readouterr()
    assert not failure.out
    assert "lake object is not readable" in failure.err
