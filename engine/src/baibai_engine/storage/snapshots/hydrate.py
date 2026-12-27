"""固定releaseと実行用SQLiteの間でlake所有tableを展開・除去する。

実行DBの制約・索引とlake外の状態を失わないよう、元DBのcopyへ展開する。
除去は公開済みのupload copyだけが対象で、値の同一性はcallerが保証する。
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import closing, suppress
from dataclasses import dataclass
from datetime import date
from pathlib import Path

import pyarrow.parquet as pq  # type: ignore[import-untyped]

from baibai_engine.storage.snapshots.contracts import (
    LakeDataset,
    freeze_catalog,
)
from baibai_engine.storage.snapshots.duck import LakeSession
from baibai_engine.storage.snapshots.models import PartitionManifest, validate_source_generations
from baibai_engine.storage.snapshots.objects import (
    MAX_BUFFERED_OBJECT_BYTES,
    LakeObjectCache,
    TransferAccounting,
)
from baibai_engine.storage.snapshots.reader import (
    FixedRelease,
    accepted_dataset,
    iter_partition_rows,
    materialize_partitions,
    materialize_release_metadata,
    partition_objects,
    selected_partitions,
)
from baibai_engine.storage.snapshots.retained_rows import RetainedRowsProof, RowSetDigest
from baibai_engine.storage.snapshots.retention import exclusive_lock
from baibai_engine.storage.sqlite.snapshot import backup_to_new_file, validate_snapshot
from baibai_engine.storage.sqlite.source_cache.lake_origin import (
    LakeStoreOrigin,
    LakeStoreOriginError,
    read_lake_store_origin,
    read_lake_store_origin_from_connection,
    write_lake_store_origin,
)

_MIN_FREE_BYTES = 64 * 1024 * 1024


class LakeHydrateError(RuntimeError):
    """The market store cannot be filled from the release, or emptied against it."""


@dataclass(frozen=True, slots=True)
class PlannedDataset:
    dataset: str
    build_id: str
    contract_version: int
    manifest_sha256: str


@dataclass(frozen=True, slots=True)
class PlannedObject:
    dataset: str
    object_key: str
    sha256: str
    bytes: int
    rows: int


@dataclass(frozen=True, slots=True)
class ReleaseLoadPlan:
    """Exactly which objects a fill would read, and how many rows they must produce."""

    source_release_id: str
    source_release_manifest_sha256: str
    data_as_of: date
    datasets: tuple[PlannedDataset, ...]
    objects: tuple[PlannedObject, ...]


def plan_release_load(
    release: FixedRelease,
    *,
    catalog: Mapping[str, LakeDataset],
    dataset_names: Sequence[str],
) -> tuple[ReleaseLoadPlan, dict[str, tuple[PartitionManifest, ...]]]:
    """Resolve the exact objects a fill would read, before reading any of them."""
    catalog = freeze_catalog(catalog)

    if not dataset_names:
        raise LakeHydrateError("a load plan must contain at least one dataset")
    if len(set(dataset_names)) != len(dataset_names):
        raise LakeHydrateError("a load plan cannot list the same dataset twice")
    datasets = [accepted_dataset(release, catalog[name]) for name in sorted(dataset_names)]
    partitions: dict[str, tuple[PartitionManifest, ...]] = {}
    entries: list[PlannedDataset] = []
    objects: list[PlannedObject] = []
    for dataset in datasets:
        selected = selected_partitions(release, dataset.name)
        if not selected:
            raise LakeHydrateError(f"release publishes no partition for {dataset.name}")
        partitions[dataset.name] = selected
        manifest = release.dataset_manifest(dataset.name)
        entries.append(
            PlannedDataset(
                dataset=dataset.name,
                build_id=manifest.build_id,
                contract_version=manifest.contract_version,
                manifest_sha256=release.dataset_manifest_sha256[dataset.name],
            )
        )
        objects.extend(
            PlannedObject(
                dataset=dataset.name,
                object_key=item.key,
                sha256=item.sha256,
                bytes=item.bytes,
                rows=item.rows,
            )
            for item in partition_objects(selected)
        )
    plan = ReleaseLoadPlan(
        source_release_id=release.release_id,
        source_release_manifest_sha256=release.manifest_sha256,
        data_as_of=release.data_as_of,
        datasets=tuple(sorted(entries, key=lambda item: item.dataset)),
        objects=tuple(sorted(objects, key=lambda item: (item.dataset, item.object_key))),
    )
    return plan, partitions


def expected_row_totals(plan: ReleaseLoadPlan) -> dict[str, int]:
    expected: dict[str, int] = {}
    for item in plan.objects:
        expected[item.dataset] = expected.get(item.dataset, 0) + item.rows
    return dict(sorted(expected.items()))


def sqlite_projection_names(release: FixedRelease) -> tuple[str, ...]:
    """Published datasets whose rows belong to the working SQLite projection.

    ReceiptObjectSetSourceRef is restricted by the graph contract to the
    immutable equity Web originals. Their verified headers and all other
    datasets still belong to the SQLite projection.
    """
    return tuple(
        name
        for name in release.dataset_names()
        if release.dataset_manifest(name).receipt_object_set_source() is None
    )


@dataclass(frozen=True, slots=True)
class HydrateReport:
    path: Path
    release_id: str
    release_manifest_sha256: str
    data_as_of: date
    schema_version: int
    rows: Mapping[str, int]
    transfers: TransferAccounting
    retained_rows: RetainedRowsProof | None = None

    def as_dict(self) -> dict[str, object]:
        return {
            "data_as_of": self.data_as_of.isoformat(),
            "release_id": self.release_id,
            "release_manifest_sha256": self.release_manifest_sha256,
            "rows": dict(sorted(self.rows.items())),
            "schema_version": self.schema_version,
            "store": str(self.path),
            **self.transfers.as_dict(),
        }


def hydrate_market_store(
    session: LakeSession,
    *,
    catalog: Mapping[str, LakeDataset],
    release: FixedRelease,
    cache: LakeObjectCache,
    store: Path,
    dataset_names: Sequence[str],
    still_current: Callable[[], tuple[str, str]] | None = None,
    require_empty_dataset: str | None = None,
    prepare_copy: Callable[[Path], None] | None = None,
    prove_retained_dataset: str | None = None,
) -> HydrateReport:
    """Replace the lake-owned tables of ``store`` with the contents of one release.

    A caller that asked for "the current release" resolved the pointer before taking the
    lock, so the fill re-asks under it through ``still_current`` and refuses rather than
    installing a generation the pointer has already moved past. A caller's preparation
    of independent cache rows applies only to the same disposable copy being filled.
    """
    catalog = freeze_catalog(catalog)

    if not store.is_file():
        raise LakeHydrateError(f"market store does not exist: {store}")
    plan, partitions = plan_release_load(release, dataset_names=dataset_names, catalog=catalog)
    require_still_current(still_current, release)
    with exclusive_lock(store.with_name(f".{store.name}.lock"), subject="market store"):
        require_row_counts_within_release(store, plan, catalog=catalog)
        if prepare_copy is None:
            require_safe_hydrate_transition(store, release=release, plan=plan, catalog=catalog)
        require_free_capacity(store.parent, store=store)
        before = cache.transfers.as_dict()
        temporary = store.with_name(f".{store.name}.{os.getpid()}.{uuid.uuid4().hex}.hydrating")
        rows: dict[str, int] = {}
        retained_rows: RetainedRowsProof | None = None
        try:
            schema_version = backup_to_new_file(store, temporary)
            if prepare_copy is not None:
                prepare_copy(temporary)
                require_safe_hydrate_transition(
                    temporary, release=release, plan=plan, catalog=catalog
                )
            connection = sqlite3.connect(temporary)
            try:
                connection.execute("PRAGMA journal_mode=OFF")
                if require_empty_dataset is not None:
                    # Check the actual captured copy, not just a pre-lock planning read.
                    if read_lake_store_origin_from_connection(connection) != LakeStoreOrigin(
                        release.release_id, release.manifest_sha256
                    ):
                        raise LakeHydrateError(
                            "deferred native input no longer has the fixed store origin"
                        )
                    deferred = catalog[require_empty_dataset]
                    _require_contract_shape(connection, deferred)
                    if connection.execute(
                        f"SELECT 1 FROM {deferred.sqlite_table} LIMIT 1"  # nosec B608
                    ).fetchone():
                        raise LakeHydrateError(f"{require_empty_dataset} is not empty in transfer")
                for name in sorted(partitions):
                    dataset = accepted_dataset(release, catalog[name])
                    _require_contract_shape(connection, dataset)
                    # The store's own DDL is what gets restored, so the fill cannot
                    # invent an index the schema does not declare or lose one it does.
                    # Loading into an indexed table costs several times the load itself.
                    indexes = _detach_secondary_indexes(connection, dataset)
                    connection.execute(f"DELETE FROM {dataset.sqlite_table}")  # nosec B608
                    identity = RowSetDigest() if name == prove_retained_dataset else None
                    rows[name] = load_dataset_rows(
                        connection,
                        session=session,
                        cache=cache,
                        dataset=dataset,
                        partitions=partitions[name],
                        row_identity=identity,
                    )
                    for statement in indexes:
                        connection.execute(statement)
                    if identity is not None:
                        count, digest = identity.result()
                        maximum = connection.execute(
                            f"SELECT MAX({dataset.date_column}) FROM {dataset.sqlite_table}"  # nosec B608
                        ).fetchone()[0]
                        # A malformed date must not turn the optional proof into a hydrate failure.
                        try:
                            observed = date.fromisoformat(maximum)
                        except (TypeError, ValueError):
                            continue
                        if observed.isoformat() != maximum:
                            continue
                        retained_rows = RetainedRowsProof(
                            release_sha256=release.manifest_sha256,
                            dataset_manifest_sha256=release.dataset_manifest_sha256[name],
                            dataset=name,
                            rows=count,
                            row_sha256=digest,
                            observed_as_of=observed,
                        )
                write_lake_store_origin(
                    connection,
                    LakeStoreOrigin(
                        release_id=release.release_id,
                        release_manifest_sha256=release.manifest_sha256,
                    ),
                )
                connection.commit()
            finally:
                connection.close()
            _require_published_rows(rows, expected_row_totals(plan))
            try:
                filled_version = validate_snapshot(temporary)
            except sqlite3.DatabaseError as error:
                raise LakeHydrateError("hydrated market store failed validation") from error
            if filled_version != schema_version:
                raise LakeHydrateError(
                    f"hydration moved the market schema version from {schema_version} "
                    f"to {filled_version}"
                )
            materialize_release_metadata(cache, release)
            require_still_current(still_current, release)
            durable_replace(temporary, store)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
    return HydrateReport(
        path=store,
        release_id=release.release_id,
        release_manifest_sha256=release.manifest_sha256,
        data_as_of=release.data_as_of,
        schema_version=schema_version,
        rows=dict(sorted(rows.items())),
        transfers=cache.transfers.since(before),
        retained_rows=retained_rows,
    )


def require_safe_hydrate_transition(
    store: Path,
    *,
    catalog: Mapping[str, LakeDataset],
    release: FixedRelease,
    plan: ReleaseLoadPlan,
) -> None:
    """Let only a store-wide fill move the store-wide release identity.

    A partial fill is a repair inside an already established generation. Moving an
    older store to a new release requires every dataset that release publishes; any row
    from a registry dataset it omits must be dealt with explicitly rather than being
    mistaken for a post-release local change.
    """

    try:
        origin = read_lake_store_origin(store)
    except LakeStoreOriginError as exc:
        raise LakeHydrateError(str(exc)) from exc
    target = LakeStoreOrigin(
        release_id=release.release_id,
        release_manifest_sha256=release.manifest_sha256,
    )
    selected = frozenset(item.dataset for item in plan.datasets)
    published = frozenset(release.dataset_names())
    if selected != published:
        if origin != target:
            raise LakeHydrateError(
                "partial hydration can only repair a store already bound to the target release"
            )
        return
    if origin == target:
        return

    omitted = tuple(sorted(set(catalog) - published))
    with closing(sqlite3.connect(f"{store.resolve().as_uri()}?mode=ro", uri=True)) as connection:
        for name in omitted:
            dataset = catalog[name]
            if (
                name == "equity_web.source_responses"
                and connection.execute(
                    "SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?",
                    (dataset.sqlite_table,),
                ).fetchone()
                is None
            ):
                # The native original owner has no SQLite table, including a
                # fixed release that has not received its first public page.
                continue
            try:
                held = int(
                    connection.execute(
                        f"SELECT COUNT(*) FROM {dataset.sqlite_table}"  # nosec B608
                    ).fetchone()[0]
                )
            except sqlite3.OperationalError as exc:
                raise LakeHydrateError(
                    f"market store does not carry {dataset.sqlite_table}: {store}"
                ) from exc
            if held:
                raise LakeHydrateError(
                    f"{name} holds {held} row(s) but target release {release.release_id} "
                    "does not publish it; publish or explicitly discard those rows before "
                    "changing the store origin"
                )


@dataclass(frozen=True, slots=True)
class DehydrateReport:
    path: Path
    release_id: str
    removed_rows: Mapping[str, int]
    bytes_before: int
    bytes_after: int

    def as_dict(self) -> dict[str, object]:
        return {
            "bytes_after": self.bytes_after,
            "bytes_before": self.bytes_before,
            "release_id": self.release_id,
            "removed_rows": dict(sorted(self.removed_rows.items())),
            "store": str(self.path),
        }


def dehydrate_market_store(
    store: Path,
    *,
    catalog: Mapping[str, LakeDataset],
    release: FixedRelease,
    still_current: Callable[[], tuple[str, str]] | None = None,
) -> DehydrateReport:
    """Empty every lake-owned table of ``store``, keeping only what the lake does not hold.

    Run only on an upload copy after publishing local changes, not on the working store.
    Matching origin and row counts are required, but do not prove equality of row values.
    The caller must not change lake-owned rows between publication and this snapshot.
    """
    return _dehydrate_copy(
        store, catalog=catalog, release=release, still_current=still_current, omitted={}
    )


def _dehydrate_copy(
    store: Path,
    *,
    catalog: Mapping[str, LakeDataset],
    release: FixedRelease,
    still_current: Callable[[], tuple[str, str]] | None,
    omitted: Mapping[str, int],
) -> DehydrateReport:
    catalog = freeze_catalog(catalog)

    if not store.is_file():
        raise LakeHydrateError(f"market store does not exist: {store}")
    try:
        origin = read_lake_store_origin(store)
    except LakeStoreOriginError as exc:
        raise LakeHydrateError(str(exc)) from exc
    expected_origin = LakeStoreOrigin(
        release_id=release.release_id,
        release_manifest_sha256=release.manifest_sha256,
    )
    if origin != expected_origin:
        raise LakeHydrateError(
            "market store origin does not match the release selected for dehydration"
        )
    require_still_current(still_current, release)
    projected = sqlite_projection_names(release)
    cold = release.dataset_manifests.keys() - set(projected)
    if cold:
        # Omit only the explicitly native source owner from SQLite counts, not
        # arbitrary L1 data or mismatching/half-cutover header graphs.
        validate_source_generations(release.manifest, release.dataset_manifests)
        for name in cold:
            accepted_dataset(release, catalog[name])
    published = expected_row_totals(
        plan_release_load(release, dataset_names=projected, catalog=catalog)[0]
    )
    bytes_before = store.stat().st_size
    removed: dict[str, int] = {}
    connection = sqlite3.connect(store)
    try:
        for name, dataset in sorted(catalog.items()):
            if name in cold or (
                name == "equity_web.source_responses" and name not in release.dataset_manifests
            ):
                has_raw_table = (
                    connection.execute(
                        "SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?",
                        (dataset.sqlite_table,),
                    ).fetchone()
                    is not None
                )
                if omitted.get(dataset.sqlite_table, 0) or (
                    has_raw_table
                    and connection.execute(
                        f"SELECT 1 FROM {dataset.sqlite_table} LIMIT 1"  # nosec B608
                    ).fetchone()
                    is not None
                ):
                    raise LakeHydrateError("native receipt originals must not remain in SQLite")
                # The original object set was staged by the Lake owner. No
                # original rows were removed from this compact SQLite copy.
                continue
            held = int(
                connection.execute(
                    f"SELECT COUNT(*) FROM {dataset.sqlite_table}"  # nosec B608
                ).fetchone()[0]
            )
            if dataset.sqlite_table in omitted:
                if held or name not in release.dataset_manifests:
                    raise LakeHydrateError("a projected transfer table had unexpected rows")
                held = omitted[dataset.sqlite_table]
            if name not in release.dataset_manifests:
                if held:
                    raise LakeHydrateError(
                        f"{name} holds {held} row(s) the release does not publish; "
                        "emptying it would drop rows no release can restore"
                    )
                continue
            if held != published.get(name, 0):
                raise LakeHydrateError(
                    f"{name} holds {held} row(s) but release {release.release_id} "
                    f"publishes {published.get(name, 0)}; publish before emptying"
                )
            if dataset.sqlite_table not in omitted:
                connection.execute(f"DELETE FROM {dataset.sqlite_table}")  # nosec B608
            removed[name] = held
        connection.commit()
        connection.execute("VACUUM")
    finally:
        connection.close()
    return DehydrateReport(
        path=store,
        release_id=release.release_id,
        removed_rows=dict(sorted(removed.items())),
        bytes_before=bytes_before,
        bytes_after=store.stat().st_size,
    )


def require_row_counts_within_release(
    store: Path, plan: ReleaseLoadPlan, *, catalog: Mapping[str, LakeDataset]
) -> None:
    """Reject a store containing more rows than the release, per dataset.

    Hydration replaces lake-owned rows. This count check catches excess local rows,
    not all unpublished changes: equal or smaller counts can contain local edits too.
    Callers must hydrate before editing and publish those edits before hydrating again.
    A publication release-base check does not protect an independent hydrate call.
    """

    expected = expected_row_totals(plan)
    with closing(sqlite3.connect(f"{store.resolve().as_uri()}?mode=ro", uri=True)) as connection:
        for name in sorted(expected):
            dataset = catalog[name]
            try:
                held = int(
                    connection.execute(
                        f"SELECT COUNT(*) FROM {dataset.sqlite_table}"  # nosec B608
                    ).fetchone()[0]
                )
            except sqlite3.OperationalError as exc:
                # This runs before the copy, so it is also the first place a path that
                # is a readable database but not a market store shows itself.
                raise LakeHydrateError(
                    f"market store does not carry {dataset.sqlite_table}: {store}"
                ) from exc
            if held > expected[name]:
                raise LakeHydrateError(
                    f"{name} holds {held} row(s) but release {plan.source_release_id} "
                    f"publishes {expected[name]}; filling would drop rows no release can "
                    "restore. Publish them first, or re-fetch them after filling"
                )


def require_still_current(
    still_current: Callable[[], tuple[str, str]] | None, release: FixedRelease
) -> None:
    """The full identity, not the name: an ID can be reused for different bytes.

    A recovery tool that republishes a manifest under an existing release ID would pass
    a name comparison while pointing at a different graph, and the store filled from the
    old bytes would take the destination.
    """

    if still_current is None:
        return
    actual = still_current()
    expected = (release.release_id, release.manifest_sha256)
    if actual != expected:
        raise LakeHydrateError(
            f"the current release moved while this store was being used: "
            f"{expected[0]} is no longer current ({actual[0]} is)"
        )


def require_free_capacity(parent: Path, *, store: Path) -> None:
    """Check space for the initial copy, not a guessed Parquet expansion factor.

    Source archives and scalar rows have different compression ratios. Growth while
    loading can still fail; the temporary-copy path must preserve the current store.
    """
    required = max(_MIN_FREE_BYTES, store.stat().st_size)
    if shutil.disk_usage(parent).free < required:
        raise LakeHydrateError(f"hydration requires at least {required} free bytes in {parent}")


def durable_replace(temporary: Path, destination: Path) -> None:
    with temporary.open("rb") as source:
        os.fsync(source.fileno())
    rollback = destination.with_name(
        f".{destination.name}.{os.getpid()}.{uuid.uuid4().hex}.rollback"
    )
    try:
        directory = os.open(destination.parent, os.O_RDONLY | os.O_DIRECTORY)
    except OSError as exc:
        raise LakeHydrateError(
            "market store filesystem does not support directory durability"
        ) from exc
    try:
        # Prove this filesystem supports directory fsync before changing the
        # visible destination. The second fsync makes the rename durable.
        os.fsync(directory)
        had_previous = destination.exists()
        if had_previous:
            rollback.hardlink_to(destination)
            os.fsync(directory)
        try:
            temporary.replace(destination)
        except BaseException:
            rollback.unlink(missing_ok=True)
            os.fsync(directory)
            raise
        try:
            os.fsync(directory)
        except OSError as exc:
            try:
                if had_previous:
                    rollback.replace(destination)
                else:
                    destination.unlink(missing_ok=True)
                os.fsync(directory)
            except OSError as recovery_error:
                raise LakeHydrateError(
                    "market store publication durability failed and rollback could not be proven"
                ) from recovery_error
            raise LakeHydrateError(
                "market store publication durability failed; the previous generation was restored"
            ) from exc
        with suppress(OSError):
            rollback.unlink(missing_ok=True)
            # The new destination is already durable. A retained hidden hard link
            # does not change the store path or its contents.
    finally:
        os.close(directory)


def load_dataset_rows(
    connection: sqlite3.Connection,
    *,
    session: LakeSession,
    cache: LakeObjectCache,
    dataset: LakeDataset,
    partitions: Sequence[PartitionManifest],
    row_identity: RowSetDigest | None = None,
) -> int:
    """Load one dataset a partition at a time, in bounded row batches.

    Each partition follows its dataset's month or year grain; objects are verified before
    they are read, so neither the objects nor the rows of the whole dataset are ever
    held at once. SQLite stores the table in its primary-key B-tree, so the order
    partitions arrive in does not change the result.
    """

    names = tuple(column.name for column in dataset.columns)
    statement = (
        f"INSERT INTO {dataset.sqlite_table}({', '.join(names)}) "  # nosec B608
        f"VALUES ({', '.join('?' for _ in names)})"
    )
    loaded = 0
    for partition in partitions:
        paths = materialize_partitions(cache, dataset=dataset, partitions=(partition,))
        try:
            batches = (
                _binary_hydrate_batches(paths, names)
                if dataset.has_binary_payload
                else iter_partition_rows(session, dataset=dataset, paths=paths, columns=names)
            )
            for batch in batches:
                if row_identity is not None:
                    row_identity.add(batch)
                connection.executemany(statement, batch)
                loaded += len(batch)
        finally:
            # The R2 mirror is a derived cache. Retaining a 4 GB archive beside the
            # growing SQLite copy can exhaust a hosted runner even with bounded reads.
            if cache.evict_large_after_read:
                for item, path in zip(partition.objects, paths, strict=True):
                    if (
                        item.bytes > MAX_BUFFERED_OBJECT_BYTES
                        and item.key not in cache.keep_for_export
                    ):
                        path.unlink(missing_ok=True)
    return loaded


def _binary_hydrate_batches(
    paths: Sequence[Path], names: tuple[str, ...]
) -> Iterator[list[tuple[object, ...]]]:
    """Read BLOB objects one row at a time without sorting the full payload.

    The snapshot writer stores one BLOB row per Parquet row group. Arrow streams
    those groups, while SQLite's primary-key B-tree supplies the final table order.
    The normal exact reader keeps its separate primary-key-ordered query.
    """

    for path in paths:
        try:
            # Prefetch could retain many BLOB row groups despite the one-row batch.
            parquet = pq.ParquetFile(path, pre_buffer=False)
            try:
                for batch in parquet.iter_batches(
                    batch_size=1, columns=list(names), use_threads=False
                ):
                    yield [tuple(row[name] for name in names) for row in batch.to_pylist()]
            finally:
                parquet.close()
        except (OSError, ValueError) as exc:
            raise LakeHydrateError(f"binary Parquet object could not be read: {path}") from exc


def _require_contract_shape(connection: sqlite3.Connection, dataset: LakeDataset) -> None:
    """Refuse a store whose table has drifted from the dataset contract.

    The contract was derived from this schema, so the two agreeing is the premise of
    the whole fill. Comparing the ordered names rather than the set is deliberate: a
    reordered column reaches the same insert (which names its columns) but means the
    schema moved without a contract bump, and that is exactly what has to be caught
    before a build publishes objects under the unchanged contract version.
    """

    actual = tuple(
        str(row[1]) for row in connection.execute(f"PRAGMA table_info({dataset.sqlite_table})")
    )
    expected = tuple(column.name for column in dataset.columns)
    if actual != expected:
        raise LakeHydrateError(
            f"market table {dataset.sqlite_table} does not match the {dataset.name} "
            f"contract: store has {actual}, contract declares {expected}"
        )


def _detach_secondary_indexes(
    connection: sqlite3.Connection, dataset: LakeDataset
) -> tuple[str, ...]:
    """Drop the table's explicit indexes and return the DDL that recreates them.

    Indexes SQLite created for a primary key or a unique constraint carry no DDL and
    cannot be dropped; they stay, which is what keeps the load's key semantics intact.
    """

    declared = tuple(
        (str(row[0]), str(row[1]))
        for row in connection.execute(
            "SELECT name, sql FROM sqlite_master "
            "WHERE type = 'index' AND tbl_name = ? AND sql IS NOT NULL "
            "ORDER BY name",
            (dataset.sqlite_table,),
        )
    )
    for name, _ in declared:
        quoted_name = name.replace('"', '""')
        connection.execute(f'DROP INDEX "{quoted_name}"')
    return tuple(statement for _, statement in declared)


def _require_published_rows(loaded: Mapping[str, int], published: Mapping[str, int]) -> None:
    for name in sorted(set(loaded) | set(published)):
        if loaded.get(name, 0) != published.get(name, 0):
            raise LakeHydrateError(
                f"hydration loaded {loaded.get(name, 0)} row(s) for {name}; "
                f"the release manifest published {published.get(name, 0)}"
            )
