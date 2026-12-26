"""Deterministic market SQLite export to source-owned L1 and processed L2 Parquet."""

from __future__ import annotations

import hashlib
import shutil
import sqlite3
import sys
import time
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime
from itertools import groupby, islice
from pathlib import Path
from types import MappingProxyType
from typing import Literal

import pyarrow as pa  # type: ignore[import-untyped]
import pyarrow.parquet as pq  # type: ignore[import-untyped]

from baibai_engine.storage.snapshots.contracts import (
    PROJECTION_REVISION_METADATA_KEY,
    LakeDataset,
    ParquetSourceKind,
    Period,
    freeze_catalog,
    period_label,
    period_values,
)
from baibai_engine.storage.snapshots.immutable import (
    ImmutableInstallError,
    install_immutable_bytes,
    install_immutable_file,
)
from baibai_engine.storage.snapshots.keys import (
    canonical_object_key,
    dataset_manifest_key,
    validate_identifier,
)
from baibai_engine.storage.snapshots.models import (
    CoverageStatus,
    DatasetManifest,
    LakeObject,
    ManifestTotals,
    NativeL1SourceRef,
    PartitionManifest,
    SourceRef,
    SQLiteSnapshotSourceRef,
    canonical_lake_model_bytes,
    load_lake_model_json,
    parquet_source_kind,
    validate_dataset_contract,
)
from baibai_engine.storage.snapshots.retained_rows import (
    RetainedRowsProof,
    RowSetDigest,
    update_row_digest,
)
from baibai_engine.storage.snapshots.sources import sha256_file
from baibai_engine.storage.sqlite.snapshot import backup_to_new_file
from baibai_engine.storage.sqlite.source_cache.coverage import range_covered
from baibai_engine.storage.sqlite.source_cache.lake_origin import (
    LakeStoreOrigin,
    LakeStoreOriginError,
    read_lake_store_origin_from_connection,
)
from baibai_engine.storage.sqlite.source_cache.schema import SQLITE_SCHEMA_VERSION

type _SQLiteRow = tuple[str | bytes | int | float | None, ...]

_ROW_GROUP_SIZE = 65_536
_BINARY_VERIFY_BYTES = 1024 * 1024
_BINARY_VERIFY_GROUPS = 64
_PARQUET_VERSION = "2.6"
_COMPRESSION = "zstd"
_COMPRESSION_LEVEL = 9


class LakeBuildError(RuntimeError):
    pass


def _phase_progress(phase: str, started: float | None = None) -> float:
    now = time.perf_counter()
    state = "start" if started is None else f"done elapsed_seconds={now - started:.3f}"
    print(f"lake snapshot: phase={phase} state={state}", file=sys.stderr, flush=True)
    return now


@dataclass(frozen=True)
class LakeBuildReport:
    manifest_path: Path
    manifest: DatasetManifest
    partitions: int
    """How many partitions this build derived — every one the store holds."""
    new_objects: int
    """How many content-addressed keys the build installed that the mirror lacked."""


@dataclass(frozen=True)
class LakeExportReport:
    snapshot: SQLiteSnapshotSourceRef
    store_origin: LakeStoreOrigin | None
    datasets: Mapping[str, LakeBuildReport]
    empty_datasets: tuple[str, ...] = ()
    """Declared datasets whose source table currently holds no rows.

    This does not distinguish not-yet-acquired data from a verified empty response
    or a derivation that withdrew its previous result.
    """


@dataclass(frozen=True)
class SealedSQLiteSnapshot:
    """A sealed read of the market store, valid only inside the operation that took it."""

    path: Path
    ref: SQLiteSnapshotSourceRef
    sealed_at: datetime


@dataclass(frozen=True)
class _BuiltPartition:
    period: Period
    staged_path: Path | None
    manifest: PartitionManifest
    row_digest: bytes | None = None


def sqlite_seal_capacity(source: Path, mirror_root: Path) -> tuple[int, int, int]:
    # Before the first seal, probe the filesystem on which staging will be created.
    workspace = mirror_root / "lake" / "staging"
    while not workspace.exists():
        workspace = workspace.parent
    size = source.stat().st_size
    return size, max(size * 2, 64 * 1024 * 1024), shutil.disk_usage(workspace).free


@contextmanager
def sealed_sqlite_snapshot(
    *,
    sqlite_path: Path,
    mirror_root: Path,
    snapshot_id: str | None = None,
) -> Iterator[SealedSQLiteSnapshot]:
    """Give one operation a fixed read of the market store, then take it back.

    The sealed copy is the size of the whole store. It exists to stop the store from
    moving underneath a build that reads it for minutes, which is a property of the
    operation and not of anything the operation publishes — so it is scoped to the
    operation. What outlives it is the identity in the reference, which is what lets a
    later reader ask whether a store generation it holds is the one a cohort read. The
    seal is byte-deterministic for an unchanged store, so that question is answerable by
    re-sealing the store and comparing digests.
    """

    started = _phase_progress("seal")
    captured_at = datetime.now(UTC)
    actual_id = snapshot_id or f"snapshot-{uuid.uuid4().hex}"
    validate_identifier(actual_id, label="snapshot_id")
    workspace = _workspace_path(mirror_root, "staging", actual_id)
    if workspace.exists():
        raise LakeBuildError(f"snapshot workspace already exists: {actual_id}")
    workspace.mkdir(parents=True)
    sealed = workspace / "snapshot.sqlite"
    try:
        try:
            source_bytes, required, free_bytes = sqlite_seal_capacity(sqlite_path, mirror_root)
            print(
                f"lake snapshot capacity: source_bytes={source_bytes} "
                f"required_bytes={required} free_bytes={free_bytes} "
                f"sufficient={str(free_bytes >= required).lower()}",
                file=sys.stderr,
                flush=True,
            )
            if free_bytes < required:
                raise LakeBuildError("insufficient disk space for a sealed SQLite snapshot")
            backup_started = _phase_progress("seal.backup")
            schema_version = backup_to_new_file(sqlite_path, sealed)
            _phase_progress("seal.backup", backup_started)
            if schema_version != SQLITE_SCHEMA_VERSION:
                raise LakeBuildError(
                    f"market SQLite schema: {schema_version}; expected {SQLITE_SCHEMA_VERSION}"
                )
            hash_started = _phase_progress("seal.sha256")
            digest = sha256_file(sealed)
            _phase_progress("seal.sha256", hash_started)
            ref = SQLiteSnapshotSourceRef(
                kind="sqlite_snapshot",
                source_id=f"market-v{schema_version}-{digest[:24]}",
                sha256=digest,
                schema_version=schema_version,
                captured_at=captured_at,
            )
        except (OSError, sqlite3.Error, ValueError) as exc:
            raise LakeBuildError(f"SQLite snapshot capture failed: {exc}") from exc
        _phase_progress("seal", started)
        yield SealedSQLiteSnapshot(path=sealed, ref=ref, sealed_at=datetime.now(UTC))
    finally:
        shutil.rmtree(workspace, ignore_errors=True)


def export_dataset_snapshot(
    *,
    dataset: LakeDataset,
    mirror_root: Path,
    producer_git_commit: str,
    source_snapshot: SealedSQLiteSnapshot,
    build_id: str | None = None,
    created_at: datetime | None = None,
    native_source: NativeL1SourceRef | None = None,
    native_coverage_status: CoverageStatus | None = None,
    object_date_grain: Literal["day", "month"] | None = None,
    previous: DatasetManifest | None = None,
    unavailable_dates: tuple[date, ...] = (),
    projection_revision: str | None = None,
) -> LakeBuildReport:
    """Derive every partition of one dataset from the sealed snapshot.

    The sealed snapshot is passed in rather than captured here: it belongs to the
    operation, and one export writes every dataset from one seal. Native lineage
    is supplied only for projections rebuilt from that fixed input in this operation.

    Existing binary source objects may be reused after comparison to this seal.
    They do not supply rows: the final manifest still has to match all of SQLite.
    """

    started = _phase_progress(f"export.{dataset.name}")
    if (native_source is None) != (native_coverage_status is None):
        raise ValueError("native lineage and its coverage must be provided together")
    if native_source is not None and dataset.layer != "l2_processed":
        raise ValueError("native lineage requires a derived L2 dataset")
    object_date_grain = object_date_grain or dataset.object_date_grain
    if object_date_grain == "month" and dataset.primary_key[:1] != (dataset.date_column,):
        raise ValueError("month-split objects require the date as the first primary key")
    now = (created_at or datetime.now(UTC)).astimezone(UTC)
    actual_build_id = build_id or f"{now:%Y%m%dT%H%M%SZ}-sqlite-{uuid.uuid4().hex[:8]}"
    validate_identifier(actual_build_id, label="build_id")
    staging_root = _workspace_path(mirror_root, "staging", actual_build_id)
    if staging_root.exists():
        raise LakeBuildError(f"build workspace already exists: {actual_build_id}")
    snapshot = source_snapshot
    staging_root.mkdir(parents=True)

    try:
        with _open_immutable(snapshot.path) as connection:
            _validate_sqlite_contract(connection, dataset)
            periods = _selected_periods(connection, dataset)
            if not periods:
                raise LakeBuildError("dataset holds no rows")
            built = []
            previous_parts = (
                _manifest_partitions(previous)
                if previous is not None and previous.contract_version == dataset.contract_version
                else {}
            )
            date_index = tuple(column.name for column in dataset.columns).index(dataset.date_column)
            for period in periods:
                prior = previous_parts.get(period)
                reuse = (
                    prior is not None
                    and previous is not None
                    and previous.dataset == dataset.name
                    and previous.layer == dataset.layer
                    and tuple(previous.partition_by) == dataset.partition_by
                    and dataset.layer == "l1_source"
                    and dataset.has_binary_payload
                    and object_date_grain == "day"
                    and projection_revision is None
                    and any(_mirror_path(mirror_root, obj.key).is_file() for obj in prior.objects)
                )
                if object_date_grain == "day" and prior is not None and len(prior.objects) == 1:
                    if reuse and (
                        checked := _checked_binary_object(
                            mirror_root,
                            dataset,
                            period,
                            prior.objects[0],
                            _period_rows(connection, dataset, period),
                            snapshot.ref,
                        )
                    ):
                        built.append(checked)
                        continue
                    whole = _build_period(
                        dataset=dataset,
                        period=period,
                        staging_root=staging_root,
                        rows=_period_rows(connection, dataset, period),
                        sources=(native_source or snapshot.ref,),
                        projection_revision=projection_revision,
                    )
                    if whole.manifest.objects == prior.objects:
                        built.append(whole)
                        continue
                    assert whole.staged_path is not None
                    whole.staged_path.unlink()
                prior_days = (
                    {
                        _object_date(_mirror_path(mirror_root, obj.key), dataset=dataset): obj
                        for obj in prior.objects
                    }
                    if reuse and prior is not None
                    else {}
                )
                rows = _period_rows(
                    connection, dataset, period, date_first=object_date_grain == "day"
                )
                groups = (
                    groupby(
                        rows,
                        key=lambda row: (
                            str(row[date_index])[:7]
                            if object_date_grain == "month"
                            else str(row[date_index])
                        ),
                    )
                    if object_date_grain is not None
                    else ((None, rows),)
                )
                for day, group in groups:
                    if day is not None and (obj := prior_days.get(day)) is not None:
                        if checked := _checked_binary_object(
                            mirror_root, dataset, period, obj, group, snapshot.ref
                        ):
                            built.append(checked)
                            continue
                        # Comparison may have consumed part of this group. Re-read
                        # only this changed day, in the same primary-key order.
                        group = _period_rows(connection, dataset, period, on=day)
                    built.append(
                        _build_period(
                            dataset=dataset,
                            period=period,
                            staging_root=staging_root,
                            rows=group,
                            sources=(native_source or snapshot.ref,),
                            object_label=day,
                            projection_revision=projection_revision,
                        )
                    )
            coverage_status, coverage_start, data_as_of, population_count = _coverage_assessment(
                connection, dataset
            )

        ordered = tuple(
            PartitionManifest(
                values=period_values(dataset, period),
                objects=tuple(obj for item in items for obj in item.manifest.objects),
                sources=items[0].manifest.sources,
            )
            for period, group in groupby(built, key=lambda item: item.period)
            if (items := list(group))
        )
        totals = ManifestTotals(
            objects=sum(len(item.objects) for item in ordered),
            bytes=sum(obj.bytes for item in ordered for obj in item.objects),
            rows=sum(obj.rows for item in ordered for obj in item.objects),
        )
        manifest = DatasetManifest(
            manifest_version=2,
            dataset=dataset.name,
            layer=dataset.layer,
            contract_version=dataset.contract_version,
            build_id=actual_build_id,
            sources=(),
            producer_git_commit=producer_git_commit,
            created_at=now,
            coverage_start=coverage_start,
            data_as_of=data_as_of,
            population_count=population_count,
            coverage_status=native_coverage_status or coverage_status,
            unavailable_dates=unavailable_dates,
            partition_by=dataset.partition_by,
            partitions=ordered,
            totals=totals,
        )
        new_objects = _promote_partitions(mirror_root, built)
        reused = {
            (item.period, item.manifest.objects[0]): item.row_digest
            for item in built
            if item.row_digest is not None
        }
        if reused:
            _snapshot_parity(
                sqlite_path=snapshot.path,
                mirror_root=mirror_root,
                manifest=manifest,
                dataset=dataset,
                checked=reused,
            )
        else:
            validate_snapshot_parity(
                sqlite_path=snapshot.path,
                mirror_root=mirror_root,
                manifest=manifest,
                dataset=dataset,
            )
        if reused:
            print(
                f"lake snapshot: verified reuse dataset={dataset.name} objects={len(reused)} "
                f"bytes={sum(obj.bytes for _, obj in reused)}",
                file=sys.stderr,
                flush=True,
            )
        manifest_path = _mirror_path(
            mirror_root,
            dataset_manifest_key(
                dataset=dataset.name,
                build_id=actual_build_id,
            ),
        )
        _write_immutable(manifest_path, canonical_lake_model_bytes(manifest))
        shutil.rmtree(staging_root)
        _phase_progress(f"export.{dataset.name}", started)
        return LakeBuildReport(
            manifest_path=manifest_path,
            manifest=manifest,
            partitions=len(ordered),
            new_objects=new_objects,
        )
    except Exception as exc:
        # The staging tree is left where it is. It is under no manifest, so the collector
        # takes it on the staging grace, and moving it somewhere with a longer one would
        # only keep an accident report nobody opens.
        if isinstance(exc, (LakeBuildError, ValueError)):
            raise
        raise LakeBuildError(str(exc)) from exc


def retain_dataset_snapshot(
    *,
    dataset: LakeDataset,
    source_snapshot: SealedSQLiteSnapshot,
    mirror_root: Path,
    previous: DatasetManifest,
    proof: RetainedRowsProof,
    previous_manifest_sha256: str,
    producer_git_commit: str,
) -> LakeBuildReport | None:
    """Reuse immutable Parquet objects, deriving a new manifest from this exact seal."""
    if (
        not dataset.has_binary_payload
        or dataset.layer != "l1_source"
        or proof.dataset != dataset.name
        or proof.dataset_manifest_sha256 != previous_manifest_sha256
        or proof.rows != previous.totals.rows
    ):
        return None
    validate_dataset_contract(previous, dataset)
    if any(
        not isinstance(source, SQLiteSnapshotSourceRef)
        or source.schema_version != source_snapshot.ref.schema_version
        for part in previous.partitions
        for source in part.sources
    ):
        return None
    manifest_path = _mirror_path(
        mirror_root, dataset_manifest_key(dataset=dataset.name, build_id=previous.build_id)
    )
    if sha256_file(manifest_path) != previous_manifest_sha256:
        raise LakeBuildError("retained input manifest differs from its verified identity")
    if hashlib.sha256(canonical_lake_model_bytes(previous)).hexdigest() != previous_manifest_sha256:
        return None
    if proof.observed_as_of != previous.data_as_of or previous.unavailable_dates:
        return None
    now = datetime.now(UTC)
    build_id = f"{now:%Y%m%dT%H%M%SZ}-sqlite-{uuid.uuid4().hex[:8]}"
    parts = {
        tuple(int(part.values[name]) for name in previous.partition_by): part.model_copy(
            update={"sources": (source_snapshot.ref,)}
        )
        for part in previous.partitions
    }
    new_objects = 0
    with _open_immutable(source_snapshot.path) as connection:
        _validate_sqlite_contract(connection, dataset)
        origin = read_lake_store_origin_from_connection(connection)
        if origin is None or origin.release_manifest_sha256 != proof.release_sha256:
            return None
        cutoff = previous.data_as_of.isoformat()
        table = dataset.sqlite_table
        column = dataset.date_column
        scope = f"FROM {table} WHERE {column}<=?"
        # A different prefix count proves change. Equality still requires all values.
        count = connection.execute(f"SELECT COUNT(*) {scope}", (cutoff,)).fetchone()[0]  # nosec B608
        if count != proof.rows:
            return None
        whole_count = connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]  # nosec B608
        coverage_status, coverage_start, data_as_of, population_count = _coverage_assessment(
            connection, dataset
        )
        if (coverage_status, coverage_start, population_count) != (
            previous.coverage_status,
            previous.coverage_start,
            previous.population_count,
        ):
            return None
        days: tuple[date, ...] = ()
        if whole_count != proof.rows:
            # Only the existing receipt-owner day layout supports this optional append.
            boundary = (previous.data_as_of.year, previous.data_as_of.month)
            if (
                dataset.name != "equity_web.source_responses"
                or dataset.object_date_grain != "day"
                or dataset.partition_by != ("year", "month")
                or max(parts) != boundary
            ):
                return None
            day_sql = f"SELECT DISTINCT {column} FROM {table} WHERE {column}>? ORDER BY {column}"  # nosec B608
            days = tuple(
                _iso_date(row[0], dataset=dataset) for row in connection.execute(day_sql, (cutoff,))
            )
            if not days or days[-1] != data_as_of or days[0] <= previous.data_as_of:
                return None
            if (days[0].year, days[0].month) == boundary and not proof.last_partition_daily:
                return None
        elif data_as_of != previous.data_as_of:
            return None
        started = _phase_progress(f"retain.{dataset.name}")
        names = ", ".join(column.name for column in dataset.columns)
        identity = RowSetDigest()
        # The whole-column comparison uses one table scan, not a BLOB lookup per date key.
        prefix_sql = f"SELECT {names} FROM {table} NOT INDEXED WHERE {column}<=?"  # nosec B608
        identity.add(connection.execute(prefix_sql, (cutoff,)))
        matches = identity.result() == (proof.rows, proof.row_sha256)
        _phase_progress(f"retain.{dataset.name}", started)
        if not matches:
            return None
        if days:
            appended, new_objects = _append_new_receipt_days(
                connection=connection,
                dataset=dataset,
                mirror_root=mirror_root,
                build_id=build_id,
                snapshot=source_snapshot,
                days=days,
            )
            if (
                sum(obj.rows for part in appended for obj in part.objects)
                != whole_count - proof.rows
            ):
                raise LakeBuildError("receipt append does not cover the complete suffix")
            for part in appended:
                period = tuple(int(part.values[name]) for name in dataset.partition_by)
                if (old := parts.get(period)) is not None:
                    part = part.model_copy(update={"objects": old.objects + part.objects})
                parts[period] = part
    # The retained objects and any independently checked suffix describe this seal.
    ordered = tuple(part for _, part in sorted(parts.items()))
    manifest = previous.model_copy(
        update={
            "build_id": build_id,
            "producer_git_commit": producer_git_commit,
            "created_at": now,
            "coverage_start": coverage_start,
            "data_as_of": data_as_of,
            "coverage_status": coverage_status,
            "population_count": population_count,
            "partitions": ordered,
            "totals": ManifestTotals(
                objects=sum(len(part.objects) for part in ordered),
                bytes=sum(obj.bytes for part in ordered for obj in part.objects),
                rows=sum(obj.rows for part in ordered for obj in part.objects),
            ),
        }
    )
    manifest_path = _mirror_path(
        mirror_root, dataset_manifest_key(dataset=dataset.name, build_id=build_id)
    )
    _write_immutable(manifest_path, canonical_lake_model_bytes(manifest))
    return LakeBuildReport(
        manifest_path=manifest_path,
        manifest=manifest,
        partitions=len(manifest.partitions),
        new_objects=new_objects,
    )


def _append_new_receipt_days(
    *,
    connection: sqlite3.Connection,
    dataset: LakeDataset,
    mirror_root: Path,
    build_id: str,
    snapshot: SealedSQLiteSnapshot,
    days: tuple[date, ...],
) -> tuple[tuple[PartitionManifest, ...], int]:
    """Build and check only the strictly later days of a proved unchanged receipt prefix."""
    started = _phase_progress(f"append.{dataset.name}")
    staging_root = _workspace_path(mirror_root, "staging", build_id)
    staging_root.mkdir(parents=True)
    built = []
    for day in days:
        period = (day.year, day.month)
        label = day.isoformat()
        built.append(
            _build_period(
                dataset=dataset,
                period=period,
                staging_root=staging_root,
                rows=_period_rows(connection, dataset, period, on=label),
                sources=(snapshot.ref,),
                object_label=label,
            )
        )
    new_objects = _promote_partitions(mirror_root, built)
    for day, item in zip(days, built, strict=True):
        obj = item.manifest.objects[0]
        _validate_parquet(
            _mirror_path(mirror_root, obj.key),
            dataset=dataset,
            period=item.period,
            expected_rows=_period_rows(connection, dataset, item.period, on=day.isoformat()),
            expected_object=obj,
            unversioned=True,
        )
    partitions = tuple(
        PartitionManifest(
            values=period_values(dataset, period),
            objects=tuple(obj for item in group for obj in item.manifest.objects),
            sources=(snapshot.ref,),
        )
        for period, group in groupby(built, key=lambda item: item.period)
    )
    shutil.rmtree(staging_root)
    _phase_progress(f"append.{dataset.name}", started)
    return partitions, new_objects


def export_market_snapshot(
    *,
    catalog: Mapping[str, LakeDataset],
    source_snapshot: SealedSQLiteSnapshot,
    mirror_root: Path,
    producer_git_commit: str,
    expected_store_origin: LakeStoreOrigin | None,
    created_at: datetime | None = None,
    allow_empty: bool = False,
    previous: Mapping[str, DatasetManifest] | None = None,
) -> LakeExportReport:
    """同じsealをモデル生成にも渡せるよう、snapshotの寿命はcallerが所有する。"""
    catalog = freeze_catalog(catalog)
    snapshot = source_snapshot
    with _open_immutable(snapshot.path) as probe:
        try:
            store_origin = read_lake_store_origin_from_connection(probe)
        except LakeStoreOriginError as exc:
            raise LakeBuildError(f"sealed SQLite store origin is invalid: {exc}") from exc
        if store_origin != expected_store_origin:
            raise LakeBuildError(
                "sealed SQLite store origin differs from the serving lake release; "
                "hydrate from current before publishing"
            )
        # Empty source tables produce no partition. Omit them here without claiming
        # why they are empty; release policy decides whether an omitted dataset is
        # allowed for this generation.
        populated = tuple(name for name in sorted(catalog) if _has_rows(probe, catalog[name]))
    if not populated and not allow_empty:
        raise LakeBuildError("no lake dataset holds a row in this SQLite generation")
    reports = {
        dataset_name: export_dataset_snapshot(
            dataset=catalog[dataset_name],
            mirror_root=mirror_root,
            producer_git_commit=producer_git_commit,
            source_snapshot=snapshot,
            created_at=created_at,
            previous=previous.get(dataset_name) if previous is not None else None,
        )
        for dataset_name in populated
    }
    return LakeExportReport(
        snapshot=snapshot.ref,
        store_origin=store_origin,
        datasets=MappingProxyType(reports),
        empty_datasets=tuple(name for name in sorted(catalog) if name not in reports),
    )


def _has_rows(connection: sqlite3.Connection, dataset: LakeDataset) -> bool:
    row = connection.execute(
        f"SELECT 1 FROM {dataset.sqlite_table} LIMIT 1"  # nosec B608
    ).fetchone()
    return row is not None


def validate_snapshot_parity(
    *,
    dataset: LakeDataset,
    sqlite_path: Path,
    mirror_root: Path,
    manifest: DatasetManifest,
) -> None:
    """Check that the manifest describes the same periods SQLite holds, and their rows.

    The period inventory is compared first: a period present in one side and absent
    from the other is a hole no per-partition check would look at, and answering it
    costs one query. Every partition's rows are then compared in full.
    """
    _snapshot_parity(
        dataset=dataset,
        sqlite_path=sqlite_path,
        mirror_root=mirror_root,
        manifest=manifest,
        checked={},
    )


def _snapshot_parity(
    *,
    dataset: LakeDataset,
    sqlite_path: Path,
    mirror_root: Path,
    manifest: DatasetManifest,
    checked: Mapping[tuple[Period, LakeObject], bytes],
) -> None:
    validate_dataset_contract(manifest, dataset)
    with _open_immutable(sqlite_path) as connection:
        _validate_sqlite_contract(connection, dataset)
        source_periods = set(_selected_periods(connection, dataset))
        partitions = _manifest_partitions(manifest)
        if source_periods != set(partitions):
            raise LakeBuildError("SQLite and manifest partition inventories differ")
        for period, partition in partitions.items():
            # Day bounds matter only when the logical key is not already date ordered.
            # Whole-month objects keep primary-key order.
            days = (
                {
                    obj.key: _object_date(mirror_root / obj.key, dataset=dataset)
                    for obj in partition.objects
                }
                if len(partition.objects) > 1 and dataset.primary_key[:1] != (dataset.date_column,)
                else {}
            )
            date_first = bool(days) and all(day is not None for day in days.values())
            rows = _period_rows(connection, dataset, period, date_first=date_first)
            objects = sorted(
                partition.objects,
                key=lambda item: (days[item.key] if date_first else "", item.min_key),
            )
            source_kind = parquet_source_kind(partition.sources)
            for obj in objects:
                expected = islice(rows, obj.rows)
                if (
                    source_kind == "sqlite_snapshot"
                    and (proof := checked.get((period, obj))) is not None
                ):
                    # The final bytes and the ordered SQLite values must separately still
                    # match the pair we actually decoded together during this export.
                    _require_object_bytes(mirror_root / obj.key, obj)
                    if _row_digest(expected) != proof:
                        raise LakeBuildError(
                            f"Parquet values or row order differ from SQLite: {obj.key}"
                        )
                    continue
                _validate_parquet(
                    mirror_root / obj.key,
                    dataset=dataset,
                    period=period,
                    expected_rows=expected,
                    expected_object=obj,
                    source_kind=source_kind,
                )
            if next(rows, None) is not None:
                raise LakeBuildError("manifest objects omit SQLite partition rows")


def _row_batch_size(dataset: LakeDataset) -> int:
    # A source ZIP can be large; keep at most one archive row in an Arrow batch.
    # Ordinary scalar observations keep the existing row-group budget.
    return 1 if dataset.has_binary_payload else _ROW_GROUP_SIZE


def _build_period(
    *,
    dataset: LakeDataset,
    period: Period,
    staging_root: Path,
    rows: Iterable[tuple[object, ...]],
    sources: tuple[SourceRef, ...],
    object_label: str | None = None,
    projection_revision: str | None = None,
) -> _BuiltPartition:
    label = "-" + object_label if object_label else ""
    provisional = staging_root / f"{dataset.sqlite_table}-{period_label(period)}{label}.parquet"
    pk_indexes = _pk_indexes(dataset)
    batch_size = _row_batch_size(dataset)
    iterator = iter(rows)
    count = 0
    min_key: tuple[str, ...] | None = None
    max_key: tuple[str, ...] | None = None
    schema = dataset.arrow_schema_for(parquet_source_kind(sources))
    with pq.ParquetWriter(
        provisional,
        schema,
        compression=_COMPRESSION,
        compression_level=_COMPRESSION_LEVEL,
        data_page_version="1.0",
        use_dictionary=False,
        version=_PARQUET_VERSION,
        write_statistics=[
            column.name for column in dataset.columns if column.sqlite_type != "BLOB"
        ],
    ) as writer:
        if projection_revision is not None:
            # Footerだけに置き、旧readerが検証するArrow schemaは変えない。
            writer.add_key_value_metadata(
                {PROJECTION_REVISION_METADATA_KEY: projection_revision.encode()}
            )
        while batch := list(islice(iterator, batch_size)):
            table = pa.Table.from_arrays(
                [
                    pa.array(values, type=column.arrow_type)
                    for column, values in zip(
                        dataset.columns, zip(*batch, strict=True), strict=True
                    )
                ],
                schema=schema,
            )
            writer.write_table(table, row_group_size=batch_size)
            count += len(batch)
            for row in batch:
                key = tuple(str(row[index]) for index in pk_indexes)
                min_key = key if min_key is None else min(min_key, key)
                max_key = key if max_key is None else max(max_key, key)
    if min_key is None or max_key is None:
        raise LakeBuildError("cannot build an empty calendar partition")
    content_sha256 = sha256_file(provisional)
    object_key = canonical_object_key(
        layer=dataset.layer,
        dataset=dataset.name,
        contract_version=dataset.contract_version,
        partition_values=period_values(dataset, period),
        partition_by=dataset.partition_by,
        content_sha256=content_sha256,
    )
    staged = staging_root / object_key
    staged.parent.mkdir(parents=True, exist_ok=True)
    provisional.replace(staged)
    lake_object = LakeObject(
        key=object_key,
        sha256=content_sha256,
        bytes=staged.stat().st_size,
        rows=count,
        min_key=min_key,
        max_key=max_key,
    )
    return _BuiltPartition(
        period=period,
        staged_path=staged,
        manifest=PartitionManifest(
            values=period_values(dataset, period),
            objects=(lake_object,),
            sources=sources,
        ),
    )


def _checked_binary_object(
    mirror: Path,
    dataset: LakeDataset,
    period: Period,
    obj: LakeObject,
    rows: Iterable[_SQLiteRow],
    source: SQLiteSnapshotSourceRef,
) -> _BuiltPartition | None:
    """Compare the physical original to this seal, never just its row count or clock."""
    path = _mirror_path(mirror, obj.key)
    try:
        digest = hashlib.sha256()
        _validate_parquet(
            path,
            dataset=dataset,
            period=period,
            expected_rows=_digest_rows(rows, digest.update),
            expected_object=obj,
            unversioned=True,
        )
    except (OSError, ValueError, LakeBuildError):
        return None
    return _BuiltPartition(
        period,
        None,
        PartitionManifest(values=period_values(dataset, period), objects=(obj,), sources=(source,)),
        digest.digest(),
    )


def _coverage_assessment(
    connection: sqlite3.Connection, dataset: LakeDataset
) -> tuple[CoverageStatus, date, date, int | None]:
    """Derive operational coverage from the evidence defined for this SQLite source."""
    bounds = connection.execute(
        f"SELECT MIN({dataset.date_column}), MAX({dataset.date_column}) "  # nosec B608
        f"FROM {dataset.sqlite_table}"  # nosec B608
    ).fetchone()
    if bounds is None or bounds[0] is None or bounds[1] is None:
        raise LakeBuildError(f"{dataset.name} has no coverage bounds")
    start = _iso_date(bounds[0], dataset=dataset)
    end = _iso_date(bounds[1], dataset=dataset)
    population_count: int | None = None
    if dataset.population_column is not None:
        population_count = int(
            connection.execute(
                f"SELECT COUNT(DISTINCT {dataset.population_column}) "  # nosec B608
                f"FROM {dataset.sqlite_table}"  # nosec B608
            ).fetchone()[0]
        )
        if population_count <= 0:
            raise LakeBuildError(f"{dataset.name} has no {dataset.population_column} population")
    return _coverage_status(connection, dataset, start=start, end=end), start, end, population_count


def _coverage_status(
    connection: sqlite3.Connection, dataset: LakeDataset, *, start: date, end: date
) -> CoverageStatus:
    if dataset.coverage_authority == "unproven":
        # Nothing records what was fetched and the rows carry no invariant to check them
        # against, so the build can say what it holds and not that it holds everything.
        return "partial"
    source = dataset.coverage_source_name
    has_non_ok = connection.execute(
        "SELECT 1 FROM source_coverage WHERE source = ? "
        "AND coverage_start <= ? AND coverage_end >= ? AND status != 'ok' LIMIT 1",
        (source, end.isoformat(), start.isoformat()),
    ).fetchone()
    if has_non_ok is not None:
        return "partial"
    return "complete" if range_covered(connection, source, start, end) else "partial"


def _binary_verify_batches(metadata: Iterable[tuple[int, int]]) -> Iterator[tuple[int, list[int]]]:
    """Group small one-row archives within their uncompressed byte and count budgets."""
    groups: list[int] = []
    size = 0
    for index, (rows, nbytes) in enumerate(metadata):
        # Old multirow groups have no per-row size bound. Keep their original
        # one-row read, as for any single large or unknown-size archive.
        small = rows == 1 and 0 < nbytes <= _BINARY_VERIFY_BYTES
        if groups and (
            not small
            or size + nbytes > _BINARY_VERIFY_BYTES
            or len(groups) == _BINARY_VERIFY_GROUPS
        ):
            yield len(groups), groups
            groups, size = [], 0
        if small:
            groups.append(index)
            size += nbytes
        else:
            yield 1, [index]
    if groups:
        yield len(groups), groups


def _digest_rows(
    rows: Iterable[_SQLiteRow],
    update: Callable[[bytes], object],
) -> Iterator[_SQLiteRow]:
    # Only SQLite scalar tuples cross this in-process comparison. Format 2 tags and
    # frames values without reference-identity encoding; no bytes are loaded or persisted.
    for row in rows:
        update_row_digest(row, update)
        yield row


def _row_digest(rows: Iterable[_SQLiteRow]) -> bytes:
    digest = hashlib.sha256()
    for _ in _digest_rows(rows, digest.update):
        pass
    return digest.digest()


def _require_object_bytes(path: Path, expected_object: LakeObject) -> None:
    if not path.is_file() or path.stat().st_size <= 0:
        raise LakeBuildError(f"Parquet object missing or empty: {path}")
    if sha256_file(path) != expected_object.sha256 or path.stat().st_size != expected_object.bytes:
        raise LakeBuildError(f"Parquet checksum or size mismatch: {path}")


def _validate_parquet(
    path: Path,
    *,
    dataset: LakeDataset,
    period: Period,
    expected_rows: Iterable[tuple[object, ...]],
    expected_object: LakeObject,
    source_kind: ParquetSourceKind = "sqlite_snapshot",
    unversioned: bool = False,
) -> None:
    _require_object_bytes(path, expected_object)
    names = tuple(column.name for column in dataset.columns)
    date_index = names.index(dataset.date_column)
    pk_indexes = _pk_indexes(dataset)
    prefix = f"{period_label(period)}-"
    expected = iter(expected_rows)
    previous_key: tuple[str, ...] | None = None
    min_key: tuple[str, ...] | None = None
    max_key: tuple[str, ...] | None = None
    count = 0
    with pq.ParquetFile(path, pre_buffer=False) as parquet:
        if unversioned and PROJECTION_REVISION_METADATA_KEY in (parquet.metadata.metadata or {}):
            raise LakeBuildError(f"unexpected projection revision: {path}")
        if not parquet.schema_arrow.equals(
            dataset.arrow_schema_for(source_kind), check_metadata=True
        ):
            raise LakeBuildError(f"Parquet Arrow schema mismatch: {path}")
        plan: Iterable[tuple[int, list[int] | None]] = [(_ROW_GROUP_SIZE, None)]
        if dataset.has_binary_payload:
            meta = parquet.metadata
            groups = (meta.row_group(index) for index in range(meta.num_row_groups))
            plan = _binary_verify_batches(
                (group.num_rows, group.total_byte_size) for group in groups
            )
        batches = (
            batch
            for size, indices in plan
            for batch in parquet.iter_batches(batch_size=size, row_groups=indices)
        )
        for batch in batches:
            actual = list(zip(*(column.to_pylist() for column in batch.columns), strict=True))
            if actual != list(islice(expected, len(actual))):
                raise LakeBuildError(f"Parquet values or row order differ from SQLite: {path}")
            count += len(actual)
            for row in actual:
                key = tuple(str(row[index]) for index in pk_indexes)
                # Row parity above preserves SQLite primary-key order, so duplicates
                # are adjacent even across Parquet batches.
                if key == previous_key:
                    raise LakeBuildError(f"Parquet primary key is not unique: {path}")
                previous_key = key
                min_key = key if min_key is None else min(min_key, key)
                max_key = key if max_key is None else max(max_key, key)
                if not str(row[date_index]).startswith(prefix):
                    raise LakeBuildError(f"Parquet row escapes its calendar partition: {path}")
    if next(expected, None) is not None:
        raise LakeBuildError(f"Parquet values or row order differ from SQLite: {path}")
    if count != expected_object.rows:
        raise LakeBuildError(f"Parquet row count mismatch: {path}")
    if min_key is None or min_key != expected_object.min_key or max_key != expected_object.max_key:
        raise LakeBuildError(f"Parquet min/max primary key mismatch: {path}")


def _selected_periods(connection: sqlite3.Connection, dataset: LakeDataset) -> tuple[Period, ...]:
    parts = _period_sql_parts(dataset)
    query = (
        f"SELECT DISTINCT {', '.join(parts)} "  # nosec B608
        f"FROM (SELECT DISTINCT {dataset.date_column} FROM {dataset.sqlite_table}) "
        f"ORDER BY {', '.join(str(index) for index in range(1, len(parts) + 1))}"
    )
    return tuple(tuple(int(part) for part in row) for row in connection.execute(query))


def _period_sql_parts(dataset: LakeDataset) -> tuple[str, ...]:
    """The ISO date substrings that name one partition, in layout order.

    ISO dates sort and slice as text, so the grain is a prefix length rather than a date
    function: the same expression names the partition and orders the result.
    """

    year = f"substr({dataset.date_column}, 1, 4)"
    if dataset.partition_grain == "year":
        return (year,)
    return (year, f"substr({dataset.date_column}, 6, 2)")


def _period_rows(
    connection: sqlite3.Connection,
    dataset: LakeDataset,
    period: Period,
    *,
    date_first: bool = False,
    on: str | None = None,
) -> Iterator[_SQLiteRow]:
    columns = ", ".join(column.name for column in dataset.columns)
    primary_keys = dataset.primary_key
    order = ", ".join(
        dict.fromkeys((dataset.date_column, *primary_keys)) if date_first else primary_keys
    )
    # Numeric calendar prefixes need no case folding; GLOB can use the date's BINARY index.
    match, value = ("=", on) if on is not None else ("GLOB", f"{period_label(period)}-*")
    scope = f"FROM {dataset.sqlite_table} WHERE {dataset.date_column} {match} ? ORDER BY {order}"
    if (
        date_first
        and on is None
        and dataset.object_date_grain == "day"
        and dataset.has_binary_payload
        and len(primary_keys) == 1
        and primary_keys[0] != dataset.date_column
        and not connection.execute(
            "SELECT sqlite_compileoption_used('ENABLE_SORTER_REFERENCES')"
        ).fetchone()[0]
    ):
        # Date order can spill a whole month of BLOBs into SQLite's temp sorter.
        # Sort only the unique key, then read the row on the same sealed connection.
        (primary_key,) = primary_keys
        ordered_keys = f"SELECT {primary_key} {scope}"
        full_row = f"SELECT {columns} FROM {dataset.sqlite_table} WHERE {primary_key}=?"  # nosec B608
        keys = connection.execute(ordered_keys, (value,))
        lookup = connection.cursor()
        for key in keys:
            row = lookup.execute(full_row, key).fetchone()
            if row is None:
                raise LakeBuildError("sealed SQLite partition lost its primary-key row")
            yield tuple(row)
        return
    for row in connection.execute(f"SELECT {columns} {scope}", (value,)):
        yield tuple(row)


def _object_date(path: Path, *, dataset: LakeDataset) -> str | None:
    """Read a daily object's actual date without changing the manifest contract."""
    index = tuple(column.name for column in dataset.columns).index(dataset.date_column)
    try:
        with pq.ParquetFile(path, pre_buffer=False) as parquet:
            days = set()
            for group in range(parquet.metadata.num_row_groups):
                statistics = parquet.metadata.row_group(group).column(index).statistics
                if statistics is None or not statistics.has_min_max or statistics.null_count:
                    return None
                if statistics.min != statistics.max:
                    return None
                days.add(statistics.min)
            return str(next(iter(days))) if len(days) == 1 else None
    except (OSError, ValueError):
        # The normal object verification below owns missing/corrupt-file errors.
        return None


def _validate_sqlite_contract(connection: sqlite3.Connection, dataset: LakeDataset) -> None:
    version = int(connection.execute("PRAGMA user_version").fetchone()[0])
    if version != SQLITE_SCHEMA_VERSION:
        raise LakeBuildError(f"market SQLite schema is {version}; expected {SQLITE_SCHEMA_VERSION}")
    actual = tuple(connection.execute(f"PRAGMA table_info({dataset.sqlite_table})"))
    expected = tuple(
        (
            index,
            column.name,
            column.sqlite_type,
            0 if column.nullable else 1,
            column.sqlite_default,
            column.primary_key_ordinal,
        )
        for index, column in enumerate(dataset.columns)
    )
    if actual != expected:
        raise LakeBuildError(f"market SQLite table contract mismatch: {dataset.sqlite_table}")


def _manifest_partitions(manifest: DatasetManifest) -> dict[Period, PartitionManifest]:
    """Key each partition by the calendar period its own manifest layout names.

    The layout is read from the manifest rather than the dataset contract so that a
    manifest written under a different grain is keyed by what it actually says. The
    reader refuses that manifest separately; keying it by today's contract instead would
    silently reinterpret its partitions first.
    """

    layout = tuple(manifest.partition_by)
    return {tuple(int(item.values[name]) for name in layout): item for item in manifest.partitions}


def _promote_partitions(mirror_root: Path, built: Sequence[_BuiltPartition]) -> int:
    created = 0
    for item in built:
        if item.staged_path is None:
            continue
        target = _mirror_path(mirror_root, item.manifest.objects[0].key)
        try:
            if install_immutable_file(
                target,
                item.staged_path,
                expected_sha256=item.manifest.objects[0].sha256,
            ):
                created += 1
        except ImmutableInstallError as exc:
            raise LakeBuildError(f"content-addressed key collision: {target}") from exc
    return created


def _iso_date(value: object, *, dataset: LakeDataset) -> date:
    if not isinstance(value, str):
        raise LakeBuildError(f"{dataset.name} date column must contain ISO text")
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise LakeBuildError(f"{dataset.name} date column must contain ISO text") from None


@contextmanager
def _open_immutable(path: Path) -> Iterator[sqlite3.Connection]:
    with closing(
        sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro&immutable=1", uri=True)
    ) as connection:
        yield connection


def _pk_indexes(dataset: LakeDataset) -> tuple[int, ...]:
    names = tuple(column.name for column in dataset.columns)
    return tuple(names.index(name) for name in dataset.primary_key)


def _write_immutable(path: Path, payload: bytes) -> None:
    try:
        install_immutable_bytes(
            path,
            payload,
            validate=lambda value: load_lake_model_json(value, DatasetManifest),
        )
    except ImmutableInstallError as exc:
        raise LakeBuildError(str(exc)) from exc


def _workspace_path(mirror_root: Path, area: str, identifier: str) -> Path:
    root = mirror_root.resolve()
    parent = root / "lake" / area
    if parent.exists() and parent.is_symlink():
        raise LakeBuildError(f"lake {area} workspace cannot be a symlink")
    resolved_parent = parent.resolve()
    if not resolved_parent.is_relative_to(root):
        raise LakeBuildError(f"lake {area} workspace escapes the mirror")
    path = (resolved_parent / identifier).resolve()
    if not path.is_relative_to(resolved_parent):
        raise LakeBuildError(f"lake {area} workspace escapes the mirror")
    return path


def _mirror_path(mirror_root: Path, key: str) -> Path:
    root = mirror_root.resolve()
    path = (root / key).resolve()
    if not path.is_relative_to(root):
        raise LakeBuildError("lake object escapes mirror root")
    return path
