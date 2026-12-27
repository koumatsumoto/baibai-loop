from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import sqlite3
import uuid
from collections.abc import Iterator, Mapping
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

import pytest
from botocore.exceptions import EndpointConnectionError
from tests.helpers.lake_policy import narrow_release_policy
from tests.helpers.lake_release import export_market_fixture, market_store
from tests.helpers.model_generation import publish_machine_generation

from baibai_engine.storage.objects.r2 import (
    Boto3R2Store,
    LakeCASConflict,
    LakePublishError,
    R2Error,
    RemoteObject,
)
from baibai_engine.storage.snapshots import models as lake_models
from baibai_engine.storage.snapshots import objects as lake_objects
from baibai_engine.storage.snapshots.hydrate import hydrate_market_store
from baibai_engine.storage.snapshots.keys import (
    current_release_pointer_key,
    dataset_manifest_key,
    validate_lake_object_key,
)
from baibai_engine.storage.snapshots.models import (
    ReleaseManifest,
    load_lake_model_json,
)
from baibai_engine.storage.snapshots.objects import open_lake
from baibai_engine.storage.snapshots.prefetch import prefetching_hydration_cache
from baibai_engine.storage.snapshots.reader import resolve_current_release
from baibai_engine.storage.snapshots.release import LakeReleasePointer, create_release
from baibai_engine.storage.sqlite.source_cache.lake_origin import (
    LakeStoreOrigin,
    write_lake_store_origin,
)
from baibai_jobs.publication.datasets import (
    LAKE_DATASETS,
)
from baibai_jobs.publication.machine_current import (
    MachineSwitchUnconfirmed,
    StagedMachine,
    activate_machine,
    finish_machine_retirement,
    stage_machine_members,
)
from baibai_jobs.publication.policy import release_policy_for_profile
from baibai_jobs.publication.snapshot_release import (
    StagedLake,
    read_pointer_snapshot,
    stage_release,
)

pytestmark = pytest.mark.skipif(
    os.environ.get("BAIBAI_R2_ACCEPTANCE") != "1",
    reason="dedicated R2 acceptance credentials are not configured",
)


@pytest.fixture(autouse=True)
def _no_real_network() -> None:
    """Only the explicitly enabled dedicated-bucket acceptance uses live network."""


def _content_md5(path: Path) -> str:
    digest = hashlib.md5(usedforsecurity=False)  # nosec B324
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(8 * 1024 * 1024), b""):
            digest.update(chunk)
    return base64.b64encode(digest.digest()).decode()


def _emptied_market(source: Path, destination: Path) -> Path:
    """A copy of the market store shaped like the object R2 holds: no lake-owned row."""

    destination.write_bytes(source.read_bytes())
    with closing(sqlite3.connect(destination)) as connection, connection:
        for dataset in LAKE_DATASETS.values():
            connection.execute(f"DELETE FROM {dataset.sqlite_table}")  # nosec B608
    return destination


def _lake_table_contents(path: Path) -> dict[str, list[tuple[object, ...]]]:
    connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        return {
            dataset.sqlite_table: [
                tuple(row)
                for row in connection.execute(
                    f"SELECT * FROM {dataset.sqlite_table} "  # nosec B608
                    f"ORDER BY {', '.join(dataset.primary_key)}"
                )
            ]
            for dataset in sorted(LAKE_DATASETS.values(), key=lambda item: item.sqlite_table)
        }
    finally:
        connection.close()


def _store() -> Boto3R2Store:
    if os.environ.get("PYTEST_XDIST_WORKER"):
        pytest.fail("R2 acceptance requires serial execution: add -n 0")
    bucket = os.environ["R2_LAKE_ACCEPTANCE_BUCKET"]
    if bucket == "baibai-stores" or "acceptance" not in bucket:
        pytest.fail("R2 acceptance must use a dedicated non-production bucket")
    return Boto3R2Store(bucket=bucket)


class _IsolatedStore:
    """Map canonical keys to a private test prefix without changing production readers."""

    def __init__(self, store: Boto3R2Store, prefix: str) -> None:
        self._store = store
        self.prefix = prefix
        self._created: set[str] = set()

    @property
    def bucket(self) -> str:
        return self._store.bucket

    def remote_key(self, key: str) -> str:
        if re.fullmatch(r"machine/payloads/[0-9a-f]{32}/(?:market|runs)\.sqlite", key):
            return self.prefix + key
        return self.prefix + validate_lake_object_key(key)

    def reader_store(self, *, bucket: str, env: Mapping[str, str]) -> _IsolatedStore:
        if bucket != self.bucket:
            pytest.fail("R2 acceptance reader must use the test bucket")
        return _IsolatedStore(Boto3R2Store(bucket=bucket, env=env), self.prefix)

    def close(self) -> None:
        self._store.close()

    def head(self, key: str) -> RemoteObject | None:
        return self._store.head(self.remote_key(key))

    def get_bytes(self, key: str) -> bytes:
        return self._store.get_bytes(self.remote_key(key))

    def download_file(
        self, key: str, path: Path, *, expect_bytes: int | None = None, max_bytes: int | None = None
    ) -> None:
        self._store.download_file(
            self.remote_key(key), path, expect_bytes=expect_bytes, max_bytes=max_bytes
        )

    def put_file(
        self,
        key: str,
        path: Path,
        *,
        sha256: str,
        content_md5: str,
        content_type: str,
        if_match: str | None = None,
        if_none_match: bool = False,
    ) -> RemoteObject:
        remote_key = self.remote_key(key)
        if if_none_match and if_match is not None:
            pytest.fail("R2 acceptance write preconditions are mutually exclusive")
        if not if_none_match and (if_match is None or remote_key not in self._created):
            pytest.fail("R2 acceptance must create a key before replacing it conditionally")
        result = self._store.put_file(
            remote_key,
            path,
            sha256=sha256,
            content_md5=content_md5,
            content_type=content_type,
            if_match=if_match,
            if_none_match=if_none_match,
        )
        # A failed or unacknowledged initial PUT does not prove we own the key.
        self._created.add(remote_key)
        return result

    def delete_object(self, key: str) -> None:
        remote = self.remote_key(key)
        if remote not in self._created:
            pytest.fail("R2 acceptance cannot delete an unacknowledged creation")
        self._store.delete_object(remote)
        self._created.remove(remote)

    def cleanup(self) -> None:
        # Use only acknowledged creations, never a bucket or prefix inventory.
        keys = sorted(self._created)
        for offset in range(0, len(keys), 1_000):
            batch = keys[offset : offset + 1_000]
            with self._store._request("delete-objects"):
                result = self._store._client().delete_objects(
                    Bucket=self.bucket,
                    Delete={"Objects": [{"Key": key} for key in batch]},
                )
            if result.get("Errors") or {
                item.get("Key") for item in result.get("Deleted", [])
            } != set(batch):
                pytest.fail(f"R2 acceptance cleanup was not acknowledged for {self.prefix}")


@contextmanager
def _isolated_store() -> Iterator[_IsolatedStore]:
    with closing(_store()) as raw_store:
        store = _IsolatedStore(raw_store, f"r2-acceptance/lake/{uuid.uuid4().hex}/")
        print(f"R2 acceptance namespace: {store.prefix}")
        try:
            yield store
        finally:
            store.cleanup()


@pytest.fixture
def r2_store() -> Iterator[_IsolatedStore]:
    with _isolated_store() as store:
        yield store


def _tiny_market(path: Path) -> Path:
    """The smallest store that still satisfies the narrowed release profile.

    Extra rows can enlarge partition objects uploaded to real R2. Keep the seed
    small; rows do not map one-to-one to remote objects.
    """

    return market_store(
        path,
        daily_bars=(("1301", "2026-01-05", 100.0, 1000.0),),
        short_sale_reports=(("2026-01-06", 0, "2026-01-05", "1301", "Fund", 0.006, 600, 6),),
        short_sale_coverage=(
            "acceptance",
            "2026-01-01",
            "2026-01-31",
            "2026-02-01T00:00:00+00:00",
            1,
        ),
    )


def _download_lake_closure(store: _IsolatedStore, mirror: Path) -> None:
    def download(key: str) -> bytes:
        path = mirror / key
        path.parent.mkdir(parents=True, exist_ok=True)
        store.download_file(key, path)
        return path.read_bytes()

    pointer = load_lake_model_json(download(current_release_pointer_key()), LakeReleasePointer)
    release = load_lake_model_json(download(pointer.manifest_key), ReleaseManifest)
    for name, reference in release.datasets.items():
        key = dataset_manifest_key(dataset=name, build_id=reference.build_id)
        manifest = load_lake_model_json(download(key), lake_models.DatasetManifest)
        for partition in manifest.partitions:
            for item in partition.objects:
                download(item.key)


def _stage_pair(
    store: _IsolatedStore, mirror: Path, release_path: Path, market: Path, tmp_path: Path
) -> tuple[StagedLake, StagedMachine]:
    base = read_pointer_snapshot(store)
    ready = finish_machine_retirement(store, base, while_held=lambda: None)
    lake = stage_release(
        mirror_root=mirror, release_manifest_path=release_path, store=store, base=base
    )
    release = lake.pointer
    transfer = _emptied_market(market, tmp_path / f"{release.release_id}-market.sqlite")
    with closing(sqlite3.connect(transfer)) as connection, connection:
        write_lake_store_origin(
            connection, LakeStoreOrigin(release.release_id, release.manifest_sha256)
        )
    runs = tmp_path / f"{release.release_id}-runs.sqlite"
    publish_machine_generation(
        runs, release_id=release.release_id, release_sha256=release.manifest_sha256
    )
    return lake, stage_machine_members(store, lake=lake, base=ready, market=transfer, runs=runs)


def test_actual_r2_conditional_writes_refuse_a_stale_generation(
    tmp_path: Path, r2_store: _IsolatedStore
) -> None:
    """Conditional writes are the only thing standing between two writers and a lost update.

    Both pointers move under `--if-match` against the ETag the publisher read, or
    `--if-none-match` when it read nothing, and rollback no longer exists to undo a
    pointer that the wrong writer won. Two things can only be observed against a real
    bucket: that R2 enforces the precondition at all rather than accepting the write,
    and that the SDK response is recognised as a conflict rather than a generic
    failure. Neither is visible to a fake store, which raises the conflict by
    construction. A throwaway key carries the same object semantics as a pointer key
    without making one run's serving state depend on another's.
    """

    key = "lake/acceptance/conditional-write.json"

    def write(
        generation: str, *, if_match: str | None = None, if_none_match: bool = False
    ) -> RemoteObject:
        payload = json.dumps({"generation": generation}, separators=(",", ":")).encode() + b"\n"
        path = tmp_path / f"{generation}.json"
        path.write_bytes(payload)
        return r2_store.put_file(
            key,
            path,
            sha256=hashlib.sha256(payload).hexdigest(),
            content_md5=_content_md5(path),
            content_type="application/json",
            if_match=if_match,
            if_none_match=if_none_match,
        )

    first = write("first", if_none_match=True)
    # The ETag travels back through head-object, which strips the quotes R2 sends; a
    # precondition that only ever refuses would pass this test's negative half while
    # blocking every real publication, so the accepted write is the half that matters.
    second = write("second", if_match=first.etag)

    with pytest.raises(LakeCASConflict):
        write("stale", if_match=first.etag)
    with pytest.raises(LakeCASConflict):
        write("recreated", if_none_match=True)

    served = r2_store.head(key)
    assert served is not None
    assert served.etag == second.etag
    assert json.loads(r2_store.get_bytes(key))["generation"] == "second"


def test_actual_r2_lake_publish_and_read_back_into_a_market_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, r2_store: _IsolatedStore
) -> None:
    narrow_release_policy(monkeypatch)
    store = r2_store
    mirror = tmp_path / "publisher"
    sqlite_path = _tiny_market(tmp_path / "market.sqlite")
    build = export_market_fixture(
        sqlite_path=sqlite_path,
        mirror_root=mirror,
        producer_git_commit="a" * 40,
        expected_store_origin=None,
        catalog=LAKE_DATASETS,
    )
    release_path, _release = create_release(
        dataset_manifest_paths=[item.manifest_path for item in build.datasets.values()],
        mirror_root=mirror,
        release_id=f"acceptance-{uuid.uuid4().hex}",
        created_at=datetime.now(UTC),
        catalog=LAKE_DATASETS,
        policy=release_policy_for_profile("production"),
    )

    first, candidate = _stage_pair(store, mirror, release_path, sqlite_path, tmp_path)
    committed = activate_machine(store, candidate, before_switch=lambda: None)
    immediate = store.head(current_release_pointer_key())
    assert immediate is not None
    assert immediate.etag == committed.current.precondition.etag
    immediate_pointer = load_lake_model_json(
        store.get_bytes(current_release_pointer_key()), LakeReleasePointer
    )
    assert immediate_pointer == candidate.pointer
    assert immediate_pointer.release_id == first.pointer.release_id
    remote_mirror = tmp_path / "remote-reader"
    _download_lake_closure(store, remote_mirror)

    mirrored_store = _emptied_market(sqlite_path, tmp_path / "mirrored.sqlite")
    with open_lake(mirror=remote_mirror) as (session, cache):
        fixed = resolve_current_release(
            cache.source, catalog=LAKE_DATASETS, policy=release_policy_for_profile("production")
        )
        mirrored = hydrate_market_store(
            session,
            release=fixed,
            cache=cache,
            store=mirrored_store,
            dataset_names=tuple(sorted(build.datasets)),
            catalog=LAKE_DATASETS,
        )
    assert mirrored.release_id == fixed.release_id
    with closing(sqlite3.connect(mirrored_store)) as connection:
        assert connection.execute("PRAGMA quick_check").fetchone() == ("ok",)

    # Use the real reader and prefetch workers with the same test-only key mapping.
    # No objects are pre-downloaded to this mirror; DuckDB reads the verified files.
    monkeypatch.setattr(lake_objects, "Boto3R2Store", store.reader_store)
    direct_mirror = tmp_path / "direct-reader"
    direct_store = _emptied_market(sqlite_path, tmp_path / "direct.sqlite")
    with open_lake(mirror=direct_mirror, bucket=store.bucket) as (session, cache):
        direct = resolve_current_release(
            cache.source, catalog=LAKE_DATASETS, policy=release_policy_for_profile("production")
        )
        with prefetching_hydration_cache(
            cache,
            release=direct,
            dataset_names=tuple(sorted(build.datasets)),
            bucket=store.bucket,
        ) as hydration_cache:
            hydrate_market_store(
                session,
                release=direct,
                cache=hydration_cache,
                store=direct_store,
                dataset_names=tuple(sorted(build.datasets)),
                catalog=LAKE_DATASETS,
            )
    # Reading the same release over HTTP and out of a downloaded mirror has to produce
    # the same rows; comparing the filled tables is what proves it rather than assuming.
    assert _lake_table_contents(direct_store) == _lake_table_contents(mirrored_store)
    assert _lake_table_contents(mirrored_store) == _lake_table_contents(sqlite_path)

    # A run that changes nothing must not move the closure's bytes again.
    # Restaging an unchanged graph does not republish an already active release.
    unchanged = stage_release(
        mirror_root=mirror,
        release_manifest_path=release_path,
        store=store,
        base=read_pointer_snapshot(store),
    )
    assert unchanged.transfers.uploaded_bytes == 0
    assert unchanged.transfers.downloaded_bytes < first.transfers.uploaded_bytes

    # Publishing forward moves current and nothing else: the pointer names exactly the
    # generation just published, and repair is another publication rather than a step
    # backwards.
    successor_id = f"acceptance-{uuid.uuid4().hex}"
    successor_path, _successor = create_release(
        dataset_manifest_paths=[item.manifest_path for item in build.datasets.values()],
        mirror_root=mirror,
        release_id=successor_id,
        created_at=datetime.now(UTC),
        catalog=LAKE_DATASETS,
        policy=release_policy_for_profile("production"),
    )
    _, successor = _stage_pair(store, mirror, successor_path, sqlite_path, tmp_path)
    activate_machine(store, successor, before_switch=lambda: None)
    serving = load_lake_model_json(
        store.get_bytes(current_release_pointer_key()), LakeReleasePointer
    )
    assert serving.release_id == successor_id


@pytest.mark.parametrize("fault", ["put", "head", "get", "conflict", "unknown"])
def test_actual_r2_reconciles_a_real_pointer_commit_after_a_wrapper_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    r2_store: _IsolatedStore,
    fault: Literal["put", "head", "get", "conflict", "unknown"],
) -> None:
    """Keep R2 responsible for the commit while a thin wrapper loses its result."""

    narrow_release_policy(monkeypatch)
    delegate = r2_store
    mirror = tmp_path / "publisher"
    sqlite_path = _tiny_market(tmp_path / "market.sqlite")
    build = export_market_fixture(
        sqlite_path=sqlite_path,
        mirror_root=mirror,
        producer_git_commit="b" * 40,
        expected_store_origin=None,
        catalog=LAKE_DATASETS,
    )
    release_id = f"acceptance-ambiguous-{fault}-{uuid.uuid4().hex}"
    release_path, _release = create_release(
        dataset_manifest_paths=[item.manifest_path for item in build.datasets.values()],
        mirror_root=mirror,
        release_id=release_id,
        created_at=datetime.now(UTC),
        catalog=LAKE_DATASETS,
        policy=release_policy_for_profile("production"),
    )
    pointer_key = current_release_pointer_key()
    _, candidate = _stage_pair(delegate, mirror, release_path, sqlite_path, tmp_path)

    class FaultAfterPointerCommit:
        def __init__(self) -> None:
            self.armed = False

        def head(self, key: str) -> RemoteObject | None:
            if self.armed and key == pointer_key:
                if fault == "head":
                    self.armed = False
                    raise R2Error(
                        "injected one-shot HEAD failure after real commit"
                    ) from EndpointConnectionError(endpoint_url="https://example.invalid")
                if fault == "unknown":
                    raise LakePublishError("injected unreadable pointer after real commit")
            return delegate.head(key)

        def get_bytes(self, key: str) -> bytes:
            if self.armed and key == pointer_key and fault == "get":
                self.armed = False
                raise R2Error(
                    "injected one-shot GET failure after real commit"
                ) from EndpointConnectionError(endpoint_url="https://example.invalid")
            return delegate.get_bytes(key)

        def download_file(self, key: str, path: Path, *, expect_bytes: int | None = None) -> None:
            delegate.download_file(key, path, expect_bytes=expect_bytes)

        def put_file(
            self,
            key: str,
            path: Path,
            *,
            sha256: str,
            content_md5: str,
            content_type: str,
            if_match: str | None = None,
            if_none_match: bool = False,
        ) -> RemoteObject:
            result = delegate.put_file(
                key,
                path,
                sha256=sha256,
                content_md5=content_md5,
                content_type=content_type,
                if_match=if_match,
                if_none_match=if_none_match,
            )
            if key != pointer_key:
                return result
            self.armed = True
            if fault == "conflict":
                successor_id = f"acceptance-successor-{uuid.uuid4().hex}"
                successor_path, _ = create_release(
                    dataset_manifest_paths=[item.manifest_path for item in build.datasets.values()],
                    mirror_root=mirror,
                    release_id=successor_id,
                    created_at=datetime.now(UTC),
                    catalog=LAKE_DATASETS,
                    policy=release_policy_for_profile("production"),
                )
                _, successor = _stage_pair(delegate, mirror, successor_path, sqlite_path, tmp_path)
                activate_machine(delegate, successor, before_switch=lambda: None)
                raise LakePublishError("injected error after a real successor won")
            if fault in {"put", "unknown"}:
                raise LakePublishError("injected response loss after real pointer commit")
            return result

    store = FaultAfterPointerCommit()
    if fault == "conflict":
        with pytest.raises(LakeCASConflict, match="machine current does not match the candidate"):
            activate_machine(store, candidate, before_switch=lambda: None)
        return
    if fault == "unknown":
        with pytest.raises(
            MachineSwitchUnconfirmed, match="machine current switch is not confirmed"
        ):
            activate_machine(store, candidate, before_switch=lambda: None)
        return

    report = activate_machine(store, candidate, before_switch=lambda: None)
    assert report.current.pointer == candidate.pointer
    current = load_lake_model_json(delegate.get_bytes(pointer_key), LakeReleasePointer)
    assert current.release_id == release_id
    assert current == candidate.pointer


def test_actual_r2_wrong_credentials_do_not_leak(r2_store: _IsolatedStore) -> None:
    secret = f"acceptance-secret-{uuid.uuid4().hex}"
    with (
        closing(
            Boto3R2Store(
                bucket=r2_store.bucket,
                env={
                    "PATH": os.environ["PATH"],
                    "R2_ACCOUNT_ID": os.environ["R2_ACCOUNT_ID"],
                    "R2_ACCESS_KEY_ID": "wrong-access-key",
                    "R2_SECRET_ACCESS_KEY": secret,
                },
            )
        ) as store,
        pytest.raises(LakePublishError) as caught,
    ):
        store.head(r2_store.remote_key("lake/acceptance/wrong-credential.json"))
    assert secret not in str(caught.value)
