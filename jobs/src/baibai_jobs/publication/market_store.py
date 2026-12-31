"""Hydrate and compact a disposable Market against one fixed Lake release."""

from __future__ import annotations

import os
import sqlite3
import time
from collections.abc import Callable
from contextlib import closing, suppress
from pathlib import Path

from baibai_engine.data_collection.receipts.public_pages.receipt_set import fixed_receipt_set
from baibai_engine.data_collection.receipts.public_pages.snapshot_contracts import (
    EQUITY_WEB_RECEIPT_HEADERS as RECEIPT_HEADERS,
)
from baibai_engine.data_collection.receipts.public_pages.snapshot_contracts import (
    EQUITY_WEB_SOURCE_RESPONSES as RAW_RECEIPTS,
)
from baibai_engine.storage.snapshots.duck import LakeSession
from baibai_engine.storage.snapshots.hydrate import (
    DehydrateReport,
    HydrateReport,
    LakeHydrateError,
    hydrate_market_store,
)
from baibai_engine.storage.snapshots.objects import LakeObjectCache
from baibai_engine.storage.snapshots.prefetch import prefetching_hydration_cache
from baibai_engine.storage.snapshots.reader import FixedRelease, accepted_dataset
from baibai_engine.storage.snapshots.retained_rows import save_proof
from baibai_engine.storage.snapshots.transfer import make_market_transfer
from baibai_engine.storage.snapshots.writer import SealedSQLiteSnapshot
from baibai_engine.storage.sqlite.source_cache.lake_origin import (
    LakeStoreOrigin,
    advance_lake_store_origin,
    read_lake_store_origin_from_connection,
)
from baibai_engine.storage.sqlite.source_cache.read import connect_read_only
from baibai_jobs.publication.datasets import JP_RESEARCH_BALANCES, LAKE_DATASETS, NON_DAILY_DATASETS


def clear_independent_list_cache(
    release: FixedRelease, *, path: Path, mirror: Path, bucket: str | None, timed: bool
) -> None:
    if "edinet.list_responses" in release.dataset_names() or not path.exists():
        return
    with closing(connect_read_only(path)) as connection:
        if connection.execute("SELECT 1 FROM edinet_list_responses LIMIT 1").fetchone() is None:
            return
    from baibai_engine.data_collection.providers.edinet.list_native import EdinetListL1
    from baibai_engine.storage.objects.r2 import Boto3R2Store
    from baibai_jobs.integration.edinet_list_native import clear_verified_receipt_cache

    if bucket is None:
        raise ValueError("native EDINET receipt cache verification requires --bucket")
    started = time.perf_counter() if timed else None
    with closing(Boto3R2Store(bucket=bucket)) as store:
        fixed = EdinetListL1(store, mirror / "edinet-native").freeze()
        verified = clear_verified_receipt_cache(fixed, path)
    if started is not None and verified:
        # Use the unbuffered stderr descriptor: a failed flush can otherwise be
        # retried during interpreter shutdown and fail the verified transfer.
        with suppress(OSError):
            os.write(
                2,
                (
                    "snapshot: phase=verify_native_edinet_list_cache state=done "
                    f"elapsed_seconds={time.perf_counter() - started:.3f} "
                    f"verified_rows={verified}\n"
                ).encode("ascii"),
            )


def _daily_rebuilds_prices(release: FixedRelease, store: Path) -> bool:
    """Only the normal empty transfer already bound to this release can defer its prices."""
    name = "jquants.daily_bars"
    manifest = release.dataset_manifests.get(name)
    if manifest is None or len(release.dataset_manifests) == 1:
        return False
    if accepted_dataset(release, LAKE_DATASETS[name]) != LAKE_DATASETS[name]:
        return False
    if not all(
        len(part.sources) == 1
        and part.sources[0].kind == "native_l1"
        and part.sources[0].namespace == "jquants-price"
        for part in manifest.partitions
    ):
        return False
    with closing(connect_read_only(store)) as connection:
        return (
            read_lake_store_origin_from_connection(connection)
            == LakeStoreOrigin(release.release_id, release.manifest_sha256)
            and connection.execute("SELECT 1 FROM jquants_daily_bars LIMIT 1").fetchone() is None
        )


def hydrate_release(
    session: LakeSession,
    cache: LakeObjectCache,
    *,
    store: Path,
    release: FixedRelease,
    bucket: str | None,
    mode: str,
    still_current: Callable[[], tuple[str, str]] | None = None,
) -> HydrateReport:
    """Fill the working store from one resolved release, never from a second head."""
    deferred = None
    cold_originals = mode in {"daily", "full"} and fixed_receipt_set(release) is not None
    if mode == "portfolio":
        # Portfolio facts live in App. Only prices and the calendar come from Market.
        dataset_names: tuple[str, ...] = (
            "jquants.daily_bars",
            "jquants.market_calendar",
        )
    else:
        dataset_names = release.dataset_names()
        if mode == "daily":
            if _daily_rebuilds_prices(release, store):
                deferred = "jquants.daily_bars"
            dataset_names = tuple(
                name
                for name in dataset_names
                if name not in NON_DAILY_DATASETS and name != deferred
            )
        if cold_originals:
            dataset_names = tuple(name for name in dataset_names if name != RAW_RECEIPTS.name)
    if cold_originals:
        accepted_dataset(release, RECEIPT_HEADERS)
    with prefetching_hydration_cache(
        cache, release=release, dataset_names=dataset_names, bucket=bucket
    ) as hydration_cache:
        if cold_originals and hydration_cache.evict_large_after_read:
            # A no-new receipt operation retains the exact existing header
            # manifest. Keep these already-read objects for ordinary staging,
            # which requires their local bytes. Original bodies stay cold.
            hydration_cache.keep_for_export |= frozenset(
                obj.key
                for part in release.dataset_manifest(RECEIPT_HEADERS.name).partitions
                for obj in part.objects
            )
        report = hydrate_market_store(
            session,
            release=release,
            cache=hydration_cache,
            store=store,
            dataset_names=dataset_names,
            still_current=still_current,
            catalog=LAKE_DATASETS,
            require_empty_dataset=deferred,
            prove_retained_dataset=RECEIPT_HEADERS.name if cold_originals else None,
            prepare_copy=(
                lambda path: clear_independent_list_cache(
                    release, path=path, mirror=cache.root, bucket=bucket, timed=True
                )
            )
            if mode != "portfolio" and "edinet.list_responses" not in dataset_names
            else None,
        )
        if cold_originals:
            if report.retained_rows is None:
                raise LakeHydrateError("native receipt header hydration has no exact proof")
            # The native daily operation requires this metadata-only proof.
            save_proof(cache.root, report.retained_rows)
        return report


def prepare_market_transfer(
    source: Path | SealedSQLiteSnapshot,
    output: Path,
    *,
    release: FixedRelease,
    mirror: Path,
    bucket: str | None,
    still_current: Callable[[], tuple[str, str]] | None = None,
    expected_seal_origin: LakeStoreOrigin | None = None,
) -> DehydrateReport:
    def prepare_copy(path: Path) -> None:
        if isinstance(source, SealedSQLiteSnapshot):
            # The seal remains the original model input. Only its compact transfer
            # copy advances to the already staged release, using the prior export origin.
            advance_lake_store_origin(
                path,
                expected=expected_seal_origin,
                target=LakeStoreOrigin(release.release_id, release.manifest_sha256),
            )
        clear_independent_list_cache(release, path=path, mirror=mirror, bucket=bucket, timed=True)
        # A full fill of the previous release can leave these derived balances in the
        # working database. Only the transfer copy drops them; bounded research reads L1.
        with closing(sqlite3.connect(path)) as copy, copy:
            for dataset in JP_RESEARCH_BALANCES:
                if dataset.name not in release.dataset_manifests:
                    copy.execute(f"DELETE FROM {dataset.sqlite_table}")  # nosec B608 -- fixed contracts

    return make_market_transfer(
        source,
        output,
        release=release,
        still_current=still_current,
        catalog=LAKE_DATASETS,
        prepare_copy=prepare_copy,
    )
