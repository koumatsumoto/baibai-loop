"""Publish one sealed lake graph under an explicit mutable-pointer precondition."""

from __future__ import annotations

import base64
import hashlib
import os
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path

from baibai_engine.storage.objects.r2 import (
    Boto3R2Store,
    CheckedObjectMetadataReader,
    LakeCASConflict,
    LakePublishError,
    ObjectStore,
    RemoteObject,
)
from baibai_engine.storage.snapshots.keys import (
    current_release_pointer_key as lake_current_release_pointer_key,
)
from baibai_engine.storage.snapshots.keys import dataset_manifest_key as lake_dataset_manifest_key
from baibai_engine.storage.snapshots.keys import release_manifest_key as lake_release_manifest_key
from baibai_engine.storage.snapshots.models import DatasetManifest as LakeDatasetManifest
from baibai_engine.storage.snapshots.models import L1DatasetSourceRef as LakeL1DatasetSourceRef
from baibai_engine.storage.snapshots.models import NativeL1SourceRef as LakeNativeL1SourceRef
from baibai_engine.storage.snapshots.models import ReleaseManifest as LakeReleaseManifest
from baibai_engine.storage.snapshots.models import (
    SQLiteSnapshotSourceRef as LakeSQLiteSnapshotSourceRef,
)
from baibai_engine.storage.snapshots.models import (
    canonical_lake_model_bytes,
    load_lake_model_json,
)
from baibai_engine.storage.snapshots.models import (
    validate_release_policy as validate_lake_release_policy,
)
from baibai_engine.storage.snapshots.reader import FixedRelease
from baibai_engine.storage.snapshots.release import LakeReleasePointer
from baibai_engine.storage.snapshots.sources import sha256_file, stream_checksums
from baibai_jobs.publication.datasets import LAKE_DATASETS
from baibai_jobs.publication.policy import release_policy_for_profile

_MAX_POINTER_BYTES = 64 * 1024


@dataclass(frozen=True, slots=True)
class PointerPrecondition:
    """The exact mutable-pointer generation a publication started from."""

    etag: str | None


@dataclass(frozen=True, slots=True)
class PointerSnapshot:
    pointer: LakeReleasePointer | None
    precondition: PointerPrecondition
    payload: bytes | None = field(default=None, compare=False, repr=False)


def read_pointer_snapshot(store: ObjectStore, *, single_attempt: bool = False) -> PointerSnapshot:
    """Read and validate the exact mutable-pointer generation visible now."""

    key = lake_current_release_pointer_key()
    remote: RemoteObject | None
    if isinstance(store, CheckedObjectMetadataReader):
        if single_attempt and isinstance(store, Boto3R2Store):
            response = store.get_checked_object(
                key, max_bytes=_MAX_POINTER_BYTES, single_attempt=True
            )
        else:
            response = store.get_checked_object(key, max_bytes=_MAX_POINTER_BYTES)
        if response is None:
            return PointerSnapshot(pointer=None, precondition=PointerPrecondition(etag=None))
        payload, remote = response
        _validate_pointer_bytes(key, remote, payload)
    else:
        publication = _RemotePublication(store=store)
        remote = publication.head(key)
        if remote is None:
            return PointerSnapshot(pointer=None, precondition=PointerPrecondition(etag=None))
        payload = publication.read_pointer(key, remote)
    try:
        pointer = load_lake_model_json(payload, LakeReleasePointer)
    except ValueError:
        raise LakePublishError("serving pointer is invalid") from None
    return PointerSnapshot(pointer, PointerPrecondition(etag=remote.etag), payload)


@dataclass(frozen=True)
class TransferReport:
    """What this publication actually moved, so "differential" is an observation.

    Object counts alone cannot tell a run that uploaded one changed month from a run
    that re-read the whole history to check it, which is exactly the difference this
    architecture exists to produce.
    """

    uploaded_objects: int
    reused_objects: int
    uploaded_bytes: int
    downloaded_bytes: int
    head_requests: int
    get_requests: int

    def as_dict(self) -> dict[str, int]:
        return {
            "downloaded_bytes": self.downloaded_bytes,
            "get_requests": self.get_requests,
            "head_requests": self.head_requests,
            "reused_objects": self.reused_objects,
            "uploaded_bytes": self.uploaded_bytes,
            "uploaded_objects": self.uploaded_objects,
        }


@dataclass(frozen=True)
class PublishReport:
    release_id: str
    transfers: TransferReport
    pointer_etag: str
    local_graph_seconds: float
    remote_closure_seconds: float
    pointer_seconds: float

    def as_dict(self) -> dict[str, object]:
        return {
            "release_id": self.release_id,
            "pointer_etag": self.pointer_etag,
            **self.transfers.as_dict(),
        }


@dataclass
class _RemotePublication:
    """One publication's remote reads: counted, bounded, and never repeated.

    A newly written object is read back in full: that is the only evidence that the
    bytes this run sealed are the bytes the store now holds. An object that was
    already present is proved by its identity metadata, which was bound to its bytes
    by Content-MD5 on the immutable write, and by the reader, which fails closed on
    the SHA-256 of everything it uses.
    """

    store: ObjectStore
    verified_readback_root: Path | None = None
    retain_verified_readback: Callable[[str, Path], None] | None = None
    uploaded_objects: int = 0
    reused_objects: int = 0
    uploaded_bytes: int = 0
    downloaded_bytes: int = 0
    head_requests: int = 0
    get_requests: int = 0

    def report(self) -> TransferReport:
        return TransferReport(
            uploaded_objects=self.uploaded_objects,
            reused_objects=self.reused_objects,
            uploaded_bytes=self.uploaded_bytes,
            downloaded_bytes=self.downloaded_bytes,
            head_requests=self.head_requests,
            get_requests=self.get_requests,
        )

    def head(self, key: str) -> RemoteObject | None:
        self.head_requests += 1
        return self.store.head(key)

    def get_bytes(self, key: str) -> bytes:
        payload = self.store.get_bytes(key)
        self.get_requests += 1
        self.downloaded_bytes += len(payload)
        return payload

    def accept_existing(
        self,
        remote: RemoteObject | None,
        *,
        key: str,
        expected_sha256: str,
        expected_size: int,
        content_type: str,
        read_back: bool = False,
    ) -> None:
        """Prove an already-fetched HEAD result describes the identity the graph names."""

        if remote is None:
            raise LakePublishError(f"remote object is missing: {key}")
        if (
            remote.size != expected_size
            or remote.metadata.get("sha256") != expected_sha256
            or remote.metadata.get("integrity") != "content-md5-v1"
            or not remote.metadata.get("content-md5")
            or remote.content_type != content_type
        ):
            raise LakePublishError(f"remote object metadata postcondition failed: {key}")
        if read_back:
            self._require_bytes(
                key=key, expected_sha256=expected_sha256, expected_size=expected_size
            )

    def put(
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
        """Write one object and record the request the adapter makes to prove it landed.

        Every remote request this publication causes is counted in one place. Letting the
        adapter make an uncounted one leaves the transfer report arguing for differential
        cost with a figure smaller than the cost.
        """

        result = self.store.put_file(
            key,
            path,
            sha256=sha256,
            content_md5=content_md5,
            content_type=content_type,
            if_match=if_match,
            if_none_match=if_none_match,
        )
        self.head_requests += 1
        return result

    def read_pointer(self, key: str, remote: RemoteObject) -> bytes:
        """Read the one mutable object, proving its bytes against its own identity."""

        if remote.size > _MAX_POINTER_BYTES:
            raise LakePublishError(f"remote pointer exceeds its size limit: {key}")
        payload = self.get_bytes(key)
        _validate_pointer_bytes(key, remote, payload)
        return payload

    def require_pointer_bytes(self, *, key: str, expected: bytes) -> None:
        """Prove the pointer this run switched now holds exactly the bytes it wrote."""

        remote = self.head(key)
        if remote is None:
            raise LakePublishError(f"remote pointer is missing after its switch: {key}")
        if self.read_pointer(key, remote) != expected:
            raise LakePublishError(f"remote pointer bytes postcondition failed: {key}")

    def _require_bytes(self, *, key: str, expected_sha256: str, expected_size: int) -> None:
        destination = (
            _mirror_path(self.verified_readback_root, key)
            if self.verified_readback_root is not None
            else None
        )
        if destination is not None:
            destination.parent.mkdir(parents=True, exist_ok=True)
        temporary_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                prefix="baibai-lake-readback-",
                dir=None if destination is None else destination.parent,
                delete=False,
            ) as target:
                temporary_path = Path(target.name)
            self.store.download_file(key, temporary_path, expect_bytes=expected_size)
            self.get_requests += 1
            self.downloaded_bytes += temporary_path.stat().st_size
            if (
                temporary_path.stat().st_size != expected_size
                or sha256_file(temporary_path) != expected_sha256
            ):
                raise LakePublishError(f"remote object bytes postcondition failed: {key}")
            if destination is not None:
                temporary_path.replace(destination)
            elif self.retain_verified_readback is not None:
                # Mandatory GET and validation used the original scratch location.
                # This alternative is best effort, unlike verified_readback_root.
                with suppress(OSError):
                    self.retain_verified_readback(key, temporary_path)
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)


def _validate_pointer_bytes(key: str, remote: RemoteObject, payload: bytes) -> None:
    if (
        not remote.etag
        or not 0 < remote.size <= _MAX_POINTER_BYTES
        or len(payload) != remote.size
        or remote.metadata.get("sha256") != hashlib.sha256(payload).hexdigest()
        or remote.metadata.get("integrity") != "content-md5-v1"
        or not remote.metadata.get("content-md5")
        or remote.content_type != "application/json"
    ):
        raise LakePublishError(f"remote pointer bytes differ from their identity: {key}")


def publish_release(
    *,
    mirror_root: Path,
    release_manifest_path: Path,
    store: ObjectStore,
    pointer_precondition: PointerPrecondition | None = None,
    expected_release_sha256: str | None = None,
    before_pointer_switch: Callable[[], None] | None = None,
    verified_readback_root: Path | None = None,
    retain_verified_readback: Callable[[str, Path], None] | None = None,
) -> PublishReport:
    """Upload immutable graph nodes, then atomically switch the one mutable pointer."""
    publication = _RemotePublication(
        store=store,
        verified_readback_root=verified_readback_root,
        retain_verified_readback=retain_verified_readback,
    )
    pointer_key = lake_current_release_pointer_key()
    if pointer_precondition is None:
        initial = publication.head(pointer_key)
        if initial is not None:
            try:
                initial_pointer = load_lake_model_json(
                    publication.read_pointer(pointer_key, initial), LakeReleasePointer
                )
            except ValueError:
                raise LakePublishError("serving pointer is invalid") from None
            _require_lake_only(initial_pointer)
        pointer_precondition = PointerPrecondition(etag=None if initial is None else initial.etag)
    staged = _stage_release(
        publication, mirror_root, release_manifest_path, expected_release_sha256
    )
    pointer = staged.pointer
    pointer_started = _phase_progress("pointer")
    current = publication.head(pointer_key)
    if current is not None:
        serving = load_lake_model_json(
            publication.read_pointer(pointer_key, current), LakeReleasePointer
        )
        _require_lake_only(serving)
        # Republishing the same release is the retry of an interrupted publication, and
        # it has to be exactly the same release rather than the same name.
        if serving.release_id == pointer.release_id:
            if (
                serving.manifest_key != pointer.manifest_key
                or serving.manifest_sha256 != pointer.manifest_sha256
            ):
                raise LakePublishError("current pointer reuses release ID with different identity")
            _phase_progress("pointer", pointer_started)
            return PublishReport(
                release_id=pointer.release_id,
                transfers=publication.report(),
                pointer_etag=current.etag,
                local_graph_seconds=staged.local_graph_seconds,
                remote_closure_seconds=staged.remote_closure_seconds,
                pointer_seconds=time.perf_counter() - pointer_started,
            )
    with tempfile.NamedTemporaryFile(prefix="baibai-lake-pointer-", suffix=".json") as temporary:
        temporary.write(canonical_lake_model_bytes(pointer))
        temporary.flush()
        pointer_payload = Path(temporary.name).read_bytes()
        # A long export/upload can outlive the caller's publication lease. The
        # pointer ETag protects its generation, while this checks the caller's
        # authority immediately before the conditional write. A failed guard is
        # not an ambiguous attempted switch and must never enter reconciliation.
        if before_pointer_switch is not None:
            before_pointer_switch()
        try:
            result = publication.put(
                pointer_key,
                Path(temporary.name),
                sha256=hashlib.sha256(pointer_payload).hexdigest(),
                content_md5=base64.b64encode(
                    hashlib.md5(pointer_payload, usedforsecurity=False).digest()
                ).decode(),
                content_type="application/json",
                if_match=pointer_precondition.etag,
                if_none_match=pointer_precondition.etag is None,
            )
            publication.require_pointer_bytes(key=pointer_key, expected=pointer_payload)
        except LakePublishError as exc:
            result = _reconcile_pointer_switch(
                publication,
                key=pointer_key,
                expected=pointer_payload,
                cause=exc,
            )
    _phase_progress("pointer", pointer_started)
    return PublishReport(
        release_id=pointer.release_id,
        transfers=publication.report(),
        pointer_etag=result.etag,
        local_graph_seconds=staged.local_graph_seconds,
        remote_closure_seconds=staged.remote_closure_seconds,
        pointer_seconds=time.perf_counter() - pointer_started,
    )


def _require_lake_only(pointer: LakeReleasePointer) -> None:
    if pointer.machine is not None:
        raise LakePublishError("cannot replace machine current with a Lake-only pointer")


@dataclass(frozen=True, slots=True)
class StagedLake:
    pointer: LakeReleasePointer
    transfers: TransferReport
    local_graph_seconds: float
    remote_closure_seconds: float
    base: PointerSnapshot | None


def stage_release(
    *,
    mirror_root: Path,
    release_manifest_path: Path,
    store: ObjectStore,
    base: PointerSnapshot,
    expected_release_sha256: str | None = None,
    retained_base: FixedRelease | None = None,
    retained_datasets: frozenset[str] = frozenset(),
    verified_readback_root: Path | None = None,
    retain_verified_readback: Callable[[str, Path], None] | None = None,
) -> StagedLake:
    """Stage the verified immutable graph without reading or changing current."""
    publication = _RemotePublication(
        store=store,
        verified_readback_root=verified_readback_root,
        retain_verified_readback=retain_verified_readback,
    )
    return _stage_release(
        publication,
        mirror_root,
        release_manifest_path,
        expected_release_sha256,
        base=base,
        retained_base=retained_base,
        retained_datasets=retained_datasets,
    )


def _retained_prior_keys(
    prior: LakeDatasetManifest, current: LakeDatasetManifest
) -> frozenset[str] | None:
    """An unchanged input or the complete immutable receipt prefix of a later watermark."""
    # Use the pinned partition field order, not JSON mapping insertion order.
    before = {
        tuple(part.values[name] for name in prior.partition_by): part.objects
        for part in prior.partitions
    }
    after = {
        tuple(part.values[name] for name in current.partition_by): part.objects
        for part in current.partitions
    }
    if current.data_as_of == prior.data_as_of:
        if tuple(before.items()) != tuple(after.items()) or prior.totals != current.totals:
            return None
    else:
        if (
            prior.dataset != "equity_web.source_responses"
            or prior.partition_by != ("year", "month")
            or current.data_as_of <= prior.data_as_of
            or current.totals.objects <= prior.totals.objects
            or current.totals.rows <= prior.totals.rows
        ):
            return None
        boundary = (prior.data_as_of.year, prior.data_as_of.month)
        if tuple(period for period in after if period in before) != tuple(before):
            return None
        # All old objects remain in their exact partition and original order;
        # only the last prior month and newer months may have new local objects.
        if any(
            after.get(period, ())[: len(objects)] != objects for period, objects in before.items()
        ):
            return None
        if any(
            period < boundary and before.get(period) != objects for period, objects in after.items()
        ):
            return None
    return frozenset(obj.key for objects in before.values() for obj in objects)


def _stage_release(
    publication: _RemotePublication,
    mirror_root: Path,
    release_manifest_path: Path,
    expected_release_sha256: str | None,
    *,
    base: PointerSnapshot | None = None,
    retained_base: FixedRelease | None = None,
    retained_datasets: frozenset[str] = frozenset(),
) -> StagedLake:
    if retained_datasets and (
        retained_base is None
        or base is None
        or base.pointer is None
        or retained_base.release_id != base.pointer.release_id
        or retained_base.manifest_sha256 != base.pointer.manifest_sha256
        or retained_base.manifest_key != base.pointer.manifest_key
    ):
        raise LakePublishError("retained datasets require the fixed serving base")
    local_graph_started = _phase_progress("local_graph")
    root = mirror_root.resolve()
    resolved_release_path = release_manifest_path.resolve()
    if not resolved_release_path.is_relative_to(root):
        raise LakePublishError("release manifest path escapes mirror root")
    release_payload = resolved_release_path.read_bytes()
    release_sha256 = hashlib.sha256(release_payload).hexdigest()
    if expected_release_sha256 is not None and release_sha256 != expected_release_sha256:
        raise LakePublishError("release manifest changed after its publication was planned")
    release = load_lake_model_json(release_payload, LakeReleaseManifest)
    if not retained_datasets <= set(release.datasets):
        raise LakePublishError("retained dataset is missing from the new release")
    expected_release_key = lake_release_manifest_key(release_id=release.release_id)
    expected_release_path = _mirror_path(mirror_root, expected_release_key)
    if resolved_release_path != expected_release_path:
        raise LakePublishError("release manifest path does not match its release_id")

    uploads: list[tuple[str, Path | None, str, str, int]] = []
    manifests: dict[str, LakeDatasetManifest] = {}
    for dataset_name, release_dataset in sorted(release.datasets.items()):
        manifest_key = lake_dataset_manifest_key(
            dataset=dataset_name,
            build_id=release_dataset.build_id,
        )
        manifest_path = _mirror_path(mirror_root, manifest_key)
        manifest_payload = manifest_path.read_bytes()
        manifest = load_lake_model_json(manifest_payload, LakeDatasetManifest)
        if (
            manifest.dataset != dataset_name
            or manifest.layer != release_dataset.layer
            or manifest.build_id != release_dataset.build_id
            or manifest.contract_version != release_dataset.contract_version
            or hashlib.sha256(manifest_payload).hexdigest() != release_dataset.manifest_sha256
        ):
            raise LakePublishError(f"release and dataset manifest disagree: {dataset_name}")
        manifests[dataset_name] = manifest
        retained_keys: frozenset[str] = frozenset()
        if dataset_name in retained_datasets:
            prior = (
                retained_base.dataset_manifests.get(dataset_name)
                if retained_base is not None
                else None
            )
            prior_entry = (
                retained_base.manifest.datasets.get(dataset_name)
                if retained_base is not None
                else None
            )
            if (
                prior is None
                or prior_entry is None
                or retained_base is None
                or prior.dataset != dataset_name
                or prior.layer != "l1_source"
                or dataset_name not in LAKE_DATASETS
                or not LAKE_DATASETS[dataset_name].has_binary_payload
                or hashlib.sha256(canonical_lake_model_bytes(prior)).hexdigest()
                != prior_entry.manifest_sha256
                or prior_entry.manifest_sha256
                != retained_base.dataset_manifest_sha256.get(dataset_name)
                or prior.layer != manifest.layer
                or prior.contract_version != manifest.contract_version
                or prior.partition_by != manifest.partition_by
                or prior.coverage_start != manifest.coverage_start
                or prior.coverage_status != manifest.coverage_status
                or prior.population_count != manifest.population_count
                or prior.unavailable_dates != manifest.unavailable_dates
                or {
                    source.schema_version
                    for part in prior.partitions
                    for source in part.sources
                    if isinstance(source, LakeSQLiteSnapshotSourceRef)
                }
                != {
                    source.schema_version
                    for part in manifest.partitions
                    for source in part.sources
                    if isinstance(source, LakeSQLiteSnapshotSourceRef)
                }
                or (prior_keys := _retained_prior_keys(prior, manifest)) is None
            ):
                raise LakePublishError(
                    f"retained input differs from the fixed base: {dataset_name}"
                )
            retained_keys = prior_keys
        for partition in manifest.partitions:
            for source in partition.sources:
                if not isinstance(
                    source,
                    (LakeSQLiteSnapshotSourceRef, LakeL1DatasetSourceRef, LakeNativeL1SourceRef),
                ):
                    raise LakePublishError("lake graph contains an unsupported source reference")
            for item in partition.objects:
                # The exact retained base object was already authenticated in
                # hydration; remote closure is still required, but not a new copy.
                object_path = (
                    None if item.key in retained_keys else _mirror_path(mirror_root, item.key)
                )
                if object_path is not None and (
                    sha256_file(object_path) != item.sha256
                    or object_path.stat().st_size != item.bytes
                ):
                    raise LakePublishError(f"local object does not match manifest: {item.key}")
                uploads.append(
                    (
                        item.key,
                        object_path,
                        "application/vnd.apache.parquet",
                        item.sha256,
                        item.bytes,
                    )
                )
        uploads.append(
            (
                manifest_key,
                manifest_path,
                "application/json",
                release_dataset.manifest_sha256,
                len(manifest_payload),
            )
        )
    uploads.append(
        (
            expected_release_key,
            resolved_release_path,
            "application/json",
            release_sha256,
            len(release_payload),
        )
    )

    validate_lake_release_policy(
        release, manifests, catalog=LAKE_DATASETS, policy=release_policy_for_profile("production")
    )
    # Reject conflicting shared keys before upload, then verify each unique graph
    # node once. Immutable writes keep that proof valid through the pointer switch.
    inventory: dict[str, tuple[str, int, str]] = {}
    for key, _, content_type, expected_sha256, expected_size in uploads:
        expected = (expected_sha256, expected_size, content_type)
        previous_expected = inventory.setdefault(key, expected)
        if previous_expected != expected:
            raise LakePublishError(f"remote graph has conflicting identities: {key}")
    _phase_progress("local_graph", local_graph_started)
    remote_closure_started = _phase_progress("remote_closure")
    # Only small HEAD responses overlap. Sealing, PUT and full readback remain
    # serial so publication does not multiply its large-object scratch space.
    unique_uploads = tuple(dict.fromkeys(uploads))
    with ThreadPoolExecutor(max_workers=8) as workers:
        heads = workers.map(publication.store.head, inventory, buffersize=8)
        for upload, existing in zip(unique_uploads, heads, strict=True):
            key, path, content_type, expected_sha256, expected_size = upload
            publication.head_requests += 1
            _ensure_immutable(
                publication,
                key=key,
                path=path,
                content_type=content_type,
                expected_sha256=expected_sha256,
                expected_size=expected_size,
                existing=existing,
            )

    _phase_progress("remote_closure", remote_closure_started)
    return StagedLake(
        pointer=LakeReleasePointer(
            release_id=release.release_id,
            manifest_key=expected_release_key,
            manifest_sha256=release_sha256,
        ),
        transfers=publication.report(),
        local_graph_seconds=remote_closure_started - local_graph_started,
        remote_closure_seconds=time.perf_counter() - remote_closure_started,
        base=base,
    )


def _phase_progress(phase: str, started: float | None = None) -> float:
    now = time.perf_counter()
    state = "start" if started is None else f"done elapsed_seconds={now - started:.3f}"
    print(f"lake publication: phase={phase} state={state}", file=sys.stderr, flush=True)
    return now


def _reconcile_pointer_switch(
    publication: _RemotePublication,
    *,
    key: str,
    expected: bytes,
    cause: Exception,
) -> RemoteObject:
    """Resolve a conditional PUT whose remote commit result is ambiguous."""

    try:
        remote = publication.head(key)
        if remote is None:
            raise LakePublishError("lake pointer is absent after an ambiguous switch")
        actual = publication.read_pointer(key, remote)
    except LakePublishError as reconciliation_error:
        raise LakePublishError(
            "lake current pointer switch outcome is unknown; resolve current before retrying"
        ) from reconciliation_error
    if actual == expected:
        return remote
    raise LakeCASConflict("lake current pointer moved to a different release") from cause


def _ensure_immutable(
    publication: _RemotePublication,
    *,
    key: str,
    path: Path | None,
    content_type: str,
    expected_sha256: str,
    expected_size: int,
    existing: RemoteObject | None,
) -> bool:
    if existing is not None:
        publication.accept_existing(
            existing,
            key=key,
            expected_sha256=expected_sha256,
            expected_size=expected_size,
            content_type=content_type,
        )
        publication.reused_objects += 1
        return False
    if path is None:
        raise LakePublishError(f"retained immutable object is missing: {key}")
    with _sealed_upload(path) as (sealed, digest, content_md5, size):
        if digest != expected_sha256 or size != expected_size:
            raise LakePublishError(f"local upload source differs from graph identity: {key}")
        uploaded = True
        try:
            existing = publication.put(
                key,
                sealed,
                sha256=digest,
                content_md5=content_md5,
                content_type=content_type,
                if_none_match=True,
            )
        except LakeCASConflict:
            uploaded = False
            existing = publication.head(key)
    # The PUT has consumed the sealed upload. Release those bytes before the full
    # remote readback; large first-publication objects otherwise need two copies.
    publication.accept_existing(
        existing,
        key=key,
        expected_sha256=digest,
        expected_size=size,
        content_type=content_type,
        read_back=uploaded,
    )
    if uploaded:
        publication.uploaded_objects += 1
        publication.uploaded_bytes += size
    else:
        publication.reused_objects += 1
    return uploaded


def _mirror_path(mirror_root: Path, key: str) -> Path:
    root = mirror_root.resolve()
    path = (root / key).resolve()
    try:
        path.relative_to(root)
    except ValueError as exc:
        raise LakePublishError(f"lake object escapes mirror root: {key}") from exc
    return path


@contextmanager
def _sealed_upload(path: Path) -> Iterator[tuple[Path, str, str, int]]:
    """Capture one stable local byte sequence for hash, upload, and verification."""
    temporary_path: Path | None = None
    try:
        with path.open("rb") as source:
            before = os.fstat(source.fileno())
            with tempfile.NamedTemporaryFile(prefix="baibai-lake-upload-", delete=False) as target:
                temporary_path = Path(target.name)
                digest, content_md5, size = stream_checksums(source, copy_to=target.write)
                target.flush()
                os.fsync(target.fileno())
            after = os.fstat(source.fileno())
        if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
            after.st_dev,
            after.st_ino,
            after.st_size,
            after.st_mtime_ns,
        ) or size != after.st_size:
            raise LakePublishError(f"local upload source changed while sealing: {path}")
        assert temporary_path is not None
        yield temporary_path, digest, content_md5, size
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)
