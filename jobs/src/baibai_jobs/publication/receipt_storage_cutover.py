"""One explicit fixed-pair storage cutover, not a source or model generation.

Every old original and every unchanged Lake object belongs to the predecessor
graph. Only the newly derived header projection and outer publication change.
The normal producer never invokes this operation implicitly.
"""

from __future__ import annotations

import sqlite3
import sys
import tempfile
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from typing import Protocol
from uuid import uuid4

from baibai_engine.data_collection.receipts.public_pages.receipt_set import receipt_header_identity
from baibai_engine.data_collection.receipts.public_pages.snapshot_contracts import (
    EQUITY_WEB_RECEIPT_HEADERS as HEADER,
)
from baibai_engine.data_collection.receipts.public_pages.snapshot_contracts import (
    EQUITY_WEB_SOURCE_RESPONSES as RAW,
)
from baibai_engine.machine_analysis.generation.contracts import (
    GenerationMetadata,
    InputSnapshot,
    ModelGenerationStream,
    StoragePredecessor,
)
from baibai_engine.machine_analysis.generation.query import (
    stream_generation_subjects_from_connection,
)
from baibai_engine.machine_analysis.generation.store import ModelGenerationStore
from baibai_engine.machine_analysis.screening.discovery_contract import discovery_publication_id
from baibai_engine.machine_analysis.screening.selection_query import (
    find_publication_header,
    read_case_for_header,
)
from baibai_engine.machine_analysis.screening.selection_store import ScreeningSelectionStore
from baibai_engine.storage.objects.r2 import LakePublishError, PinnedDownloadStore
from baibai_engine.storage.snapshots import writer
from baibai_engine.storage.snapshots.duck import lake_session
from baibai_engine.storage.snapshots.keys import dataset_manifest_key
from baibai_engine.storage.snapshots.objects import LakeObjectCache, LakeObjectSource
from baibai_engine.storage.snapshots.reader import (
    accepted_dataset,
    materialize_partitions,
    materialize_release_metadata,
)
from baibai_engine.storage.snapshots.release import create_release
from baibai_engine.storage.snapshots.sources import sha256_file
from baibai_engine.storage.sqlite.machine_analysis import connect_read_only
from baibai_engine.storage.sqlite.snapshot import create_snapshot, validate_snapshot
from baibai_engine.storage.sqlite.source_cache.lake_origin import (
    LakeStoreOrigin,
    advance_lake_store_origin,
)
from baibai_engine.storage.sqlite.source_cache.schema import (
    RECEIPT_STORAGE_SCHEMA_VERSION,
    SQLITE_SCHEMA_VERSION,
    migrate_empty_receipt_projection,
    validate_receipt_storage_schema,
)
from baibai_jobs.publication.datasets import (
    RECEIPT_STORAGE_DATASETS,
    RECEIPT_STORAGE_LEGACY_DATASETS,
)
from baibai_jobs.publication.lease import LeaseError, PublicationLeaseHandle, verify_held
from baibai_jobs.publication.machine_current import (
    MachineCommit,
    MachineWriteStore,
    finish_machine_retirement,
    publish_staged_machine,
)
from baibai_jobs.publication.machine_pull import PulledMachine, pull_current_machine
from baibai_jobs.publication.policy import RECEIPT_STORAGE_POLICY
from baibai_jobs.publication.receipt_set import build_receipt_set, export_receipt_headers
from baibai_jobs.publication.snapshot_release import stage_release


class CutoverStore(PinnedDownloadStore, MachineWriteStore, Protocol):
    pass


def _carry_runs(pulled: PulledMachine, *, target: Path, origin: LakeStoreOrigin) -> None:
    runs, base, pointer = pulled.runs, pulled.model_base, pulled.current.pointer
    if runs is None or base is None or pointer is None or pointer.machine is None:
        raise LakePublishError(
            "receipt storage cutover requires the complete previous Machine pair"
        )
    member = pointer.machine.runs
    with closing(connect_read_only(runs)) as source:
        source.execute("BEGIN")
        header = find_publication_header(source, selection_id=base.selection_id)
        saved = read_case_for_header(source, header, market="JP")
        if saved is None:
            raise LakePublishError("receipt storage cutover lacks the previous selection")
        prior, digest = saved
        if prior.generation != base.generation or prior.generation.storage_predecessor is not None:
            raise LakePublishError(
                "receipt storage cutover requires the original legacy generation"
            )
        previous = StoragePredecessor(
            market_release_id=pulled.release.release_id,
            market_manifest_sha256=pulled.release.manifest_sha256,
            runs_member_key=member.key,
            runs_member_size=member.size,
            runs_sha256=sha256_file(runs),
            generation_id=prior.generation.generation_id,
            selection_id=prior.selection_id,
            selection_payload_sha256=digest,
            published_at=prior.published_at,
        )
        metadata = GenerationMetadata.model_validate(
            {
                **prior.generation.model_dump(mode="python"),
                "generation_id": f"models-{origin.release_id}",
                "inputs": {
                    **prior.generation.inputs,
                    "market": InputSnapshot(
                        kind="lake_release",
                        reference=origin.release_id,
                        sha256=origin.release_manifest_sha256,
                    ),
                },
                "storage_predecessor": previous,
            }
        )
        old_count = source.execute(
            "SELECT count(*) FROM generated_model WHERE generation_id=?",
            (prior.generation.generation_id,),
        ).fetchone()[0]
        with stream_generation_subjects_from_connection(
            source, prior.generation.generation_id, subjects=tuple(prior.generation.subject_plan)
        ) as models:
            if models is None or models[0] != prior.generation:
                raise LakePublishError("receipt storage cutover lacks the previous models")
            saved_models = ModelGenerationStore(target).publish_stream(
                ModelGenerationStream(
                    metadata,
                    prior.selection.universe_tickers,
                    (model for _, group in models[1] for model in group),
                )
            )
        if saved_models.model_count != old_count:
            raise LakePublishError("receipt storage cutover did not carry every saved model")
        selection = ScreeningSelectionStore(target)
        selection.publish(
            discovery_publication_id(metadata.generation_id),
            replace(prior.selection, generation_id=metadata.generation_id),
        )
        us = find_publication_header(source, market="US")
        if us is not None and (
            read_case_for_header(source, us, market="US") is None
            or not selection.retain_latest_us(runs)
        ):
            raise LakePublishError("receipt storage cutover cannot carry the fixed US publication")


def _require_empty_lake_projections(connection: sqlite3.Connection) -> None:
    tables = {
        row[0] for row in connection.execute("SELECT name FROM sqlite_schema WHERE type='table'")
    }
    for dataset in RECEIPT_STORAGE_LEGACY_DATASETS.values():
        # A few historical objects have no SQLite table; a compact predecessor
        # nevertheless contains no rows in any installed Lake-owned projection.
        # Only the fixed legacy catalog supplies SQL table identifiers.
        table = dataset.sqlite_table
        if (
            table in tables
            and connection.execute(
                f'SELECT 1 FROM "{table}" LIMIT 1'  # nosec B608
            ).fetchone()
        ):
            raise LakePublishError(f"legacy compact Market has nonempty Lake projection: {table}")


def cutover_receipt_storage(
    *,
    store: CutoverStore,
    source: LakeObjectSource,
    expected: LakeStoreOrigin,
    directory: Path,
    lease: PublicationLeaseHandle,
    producer_git_commit: str,
) -> tuple[MachineCommit, bool]:
    """One fixed predecessor, one existing Machine CAS, and no acquisition or ACK."""
    if SQLITE_SCHEMA_VERSION != RECEIPT_STORAGE_SCHEMA_VERSION:
        raise LakePublishError("receipt storage cutover is not activated in this checkout")
    if lease.purpose != "daily":
        raise LeaseError("receipt storage cutover requires the daily lease")

    def while_held() -> None:
        verify_held(store, lease)

    while_held()
    directory.mkdir(parents=True, exist_ok=True)
    with (
        tempfile.TemporaryDirectory(dir=directory, prefix=".receipt-storage-cutover-") as tmp,
        pull_current_machine(
            store, source, directory=directory, receipt_storage_cutover_from=expected
        ) as pulled,
        lake_session() as session,
    ):
        fixed = pulled.release
        if RAW.name not in fixed.dataset_manifests or HEADER.name in fixed.dataset_manifests:
            raise LakePublishError("receipt storage cutover requires the legacy original owner")
        old_raw = fixed.dataset_manifest(RAW.name)
        if old_raw.receipt_object_set_source() is not None:
            raise LakePublishError("receipt storage cutover cannot migrate a native receipt set")

        # This one-time full proof cannot be replaced by current HEAD metadata.
        # All old immutable bodies and unchanged objects must remain locally
        # verified through stage; the normal daily path will no longer do this.
        mirror = Path(tmp) / "mirror"
        mirror.mkdir()
        originals_bytes = sum(item.totals.bytes for item in fixed.manifest.datasets.values())
        assert pulled.runs is not None
        old_runs_bytes = pulled.runs.stat().st_size
        old_market_bytes, old_seal_reserve, free = writer.sqlite_seal_capacity(
            pulled.market, mirror
        )
        # Before any body read, reserve exact fixed object bytes and space for
        # the ordinary next pair and working seal. Actual header size is not
        # known until the originals are derived; recheck it before export.
        required = originals_bytes + 2 * (old_runs_bytes + old_market_bytes) + old_seal_reserve
        print(
            f"receipt storage cutover capacity: fixed_object_bytes={originals_bytes} "
            f"minimum_working_bytes={required} free_bytes={free}",
            file=sys.stderr,
            flush=True,
        )
        if free < required:
            raise LakePublishError("insufficient disk space for the fixed cutover originals")
        with closing(sqlite3.connect(pulled.market)) as connection:
            with connection:
                connection.execute("BEGIN IMMEDIATE")
                _require_empty_lake_projections(connection)
                migrate_empty_receipt_projection(connection)
            cache = LakeObjectCache(root=mirror, source=source)
            materialize_release_metadata(cache, fixed)
            # Unchanged native and SQLite-derived datasets are not reprojected.
            for name, manifest in fixed.dataset_manifests.items():
                if name != RAW.name:
                    materialize_partitions(
                        cache,
                        dataset=accepted_dataset(fixed, RECEIPT_STORAGE_LEGACY_DATASETS[name]),
                        partitions=manifest.partitions,
                    )
            build = build_receipt_set(
                connection,
                session=session,
                cache=cache,
                release=fixed,
                build_id=f"receipt-cutover-{uuid4().hex}",
                producer_git_commit=producer_git_commit,
            )

        header_market_bytes, seal_reserve, free = writer.sqlite_seal_capacity(pulled.market, mirror)
        # Reserve the measured working DB again for the derived Parquet and the
        # compact copy, plus the existing seal and prior-sized next Runs. These
        # are operational headroom checks, not promises of compressed size.
        required = seal_reserve + 2 * (header_market_bytes + old_runs_bytes)
        print(
            f"receipt storage cutover capacity: derived_market_bytes={header_market_bytes} "
            f"remaining_working_bytes={required} free_bytes={free}",
            file=sys.stderr,
            flush=True,
        )
        if free < required:
            raise LakePublishError("insufficient disk space to stage the derived receipt headers")
        with writer.sealed_sqlite_snapshot(
            sqlite_path=pulled.market, mirror_root=mirror
        ) as snapshot:
            header = export_receipt_headers(
                source_snapshot=snapshot,
                prepared=build,
                mirror_root=mirror,
                producer_git_commit=producer_git_commit,
                build_id=build.raw.manifest.build_id,
            )

        dataset_paths = [
            mirror / dataset_manifest_key(dataset=name, build_id=item.build_id)
            for name, item in fixed.manifest.datasets.items()
            if name != RAW.name
        ]
        release_path, release = create_release(
            catalog=RECEIPT_STORAGE_DATASETS,
            policy=RECEIPT_STORAGE_POLICY,
            dataset_manifest_paths=[*dataset_paths, build.raw.manifest_path, header.manifest_path],
            mirror_root=mirror,
        )
        # The predecessor's compact Market already omitted every Lake-owned
        # projection. Only our just-exported header rows have to be removed.
        origin = LakeStoreOrigin(release.release_id, sha256_file(release_path))
        with closing(sqlite3.connect(pulled.market)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            if receipt_header_identity(connection) != build.header_identity:
                raise LakePublishError("receipt storage cutover headers changed before transfer")
            connection.execute("DELETE FROM equity_web_receipt_headers")
            validate_receipt_storage_schema(connection)
        advance_lake_store_origin(pulled.market, expected=expected, target=origin)
        market, runs = Path(tmp) / "market.sqlite", Path(tmp) / "runs.sqlite"
        create_snapshot(pulled.market, market, compact=True)
        if validate_snapshot(market) != RECEIPT_STORAGE_SCHEMA_VERSION:
            raise LakePublishError("receipt storage cutover produced an incorrect compact schema")
        _carry_runs(pulled, target=runs, origin=origin)

        # Reconfirm the same captured head and actual lease before staging any
        # remote changes. The existing writer alone owns commit/reconciliation.
        ready = finish_machine_retirement(store, pulled.current, while_held=while_held)
        staged = stage_release(
            mirror_root=mirror,
            release_manifest_path=release_path,
            store=store,
            base=pulled.current,
            retained_base=fixed,
            retained_datasets=frozenset({RAW.name}),
            expected_release_sha256=origin.release_manifest_sha256,
        )
        while_held()
        return publish_staged_machine(
            store,
            lake=staged,
            market=market,
            runs=runs,
            base=ready,
            while_held=while_held,
        )
