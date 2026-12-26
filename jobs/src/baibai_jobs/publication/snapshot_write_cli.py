"""Write-side CLI for the market lake."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import sys
import time
from collections.abc import Callable
from contextlib import closing, suppress
from pathlib import Path

from baibai_engine.storage.objects.r2 import LakePublishError
from baibai_engine.storage.snapshots.duck import LakeSession
from baibai_engine.storage.snapshots.hydrate import (
    DehydrateReport,
    HydrateReport,
    LakeHydrateError,
    dehydrate_market_store,
    hydrate_market_store,
)
from baibai_engine.storage.snapshots.objects import (
    MAX_BUFFERED_OBJECT_BYTES,
    LakeCredentialError,
    LakeObjectCache,
    LakeObjectError,
    LakeObjectSource,
    open_lake,
    open_lake_source,
)
from baibai_engine.storage.snapshots.prefetch import prefetching_hydration_cache
from baibai_engine.storage.snapshots.reader import (
    FixedRelease,
    LakeReadError,
    accepted_dataset,
    recheck_current_release,
)
from baibai_engine.storage.snapshots.retained_rows import save_proof
from baibai_engine.storage.snapshots.retention import LakeRetentionError, apply_gc, plan_gc
from baibai_engine.storage.snapshots.transfer import make_market_transfer
from baibai_engine.storage.snapshots.writer import SealedSQLiteSnapshot
from baibai_engine.storage.sqlite.source_cache.lake_origin import (
    LakeStoreOrigin,
    LakeStoreOriginError,
    advance_lake_store_origin,
    read_lake_store_origin_from_connection,
)
from baibai_engine.storage.sqlite.source_cache.read import connect_read_only
from baibai_jobs.publication._snapshot_target import add_release_target, resolve_release_target
from baibai_jobs.publication.datasets import JP_RESEARCH_BALANCES, LAKE_DATASETS, NON_DAILY_DATASETS


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="baibai-jobs snapshots")
    commands = parser.add_subparsers(dest="command", required=True)

    add_write_commands(commands)

    return parser


def add_write_commands(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    for command, mode, help_text in (
        ("hydrate", "full", "fill a market SQLite store's lake tables from one fixed release"),
        (
            "hydrate-for-daily",
            "daily",
            "prepare a machine store for immediate native model integration",
        ),
        (
            "hydrate-portfolio",
            "portfolio",
            "fill only portfolio display inputs inside the store's release",
        ),
    ):
        hydrate = commands.add_parser(command, help=help_text)
        hydrate.set_defaults(handler=_hydrate, mode=mode)
        hydrate.add_argument("--mirror", type=Path, required=True)
        hydrate.add_argument("--store", type=Path, required=True)
        _add_write_source(hydrate)

    dehydrate = commands.add_parser(
        "dehydrate", help="empty a market SQLite copy of every row one release already holds"
    )
    dehydrate.set_defaults(handler=_dehydrate)
    dehydrate.add_argument("--mirror", type=Path, required=True)
    dehydrate.add_argument("--store", type=Path, required=True)
    dehydrate.add_argument(
        "--source", type=Path, help="build this transfer copy from the working store"
    )
    _add_write_source(dehydrate)

    gc = commands.add_parser("gc", help="plan or apply deletion of unreachable objects")
    gc.set_defaults(handler=_gc)
    gc.add_argument("--mirror", type=Path, required=True)
    gc.add_argument(
        "--apply",
        action="store_true",
        help="delete the planned keys; requires the plan hash the dry run printed",
    )
    gc.add_argument("--plan-hash", help="plan hash from the dry run; required with --apply")


def main(argv: list[str]) -> int:
    args = build_parser().parse_args(argv)
    handler: Callable[[argparse.Namespace], int] = args.handler
    return handler(args)


def _add_write_source(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--bucket",
        help="fetch missing objects from this R2 bucket; omit to build from the mirror alone",
    )
    add_release_target(parser)


def _resolve_write_target(
    args: argparse.Namespace, source: LakeObjectSource
) -> tuple[FixedRelease, Callable[[], tuple[str, str]] | None]:
    """Resolve the named release, and say whether the caller asked for "current".

    Only a caller that asked for current gets a re-check: it resolved the pointer
    before the destination lock, so the pointer may move while it waits and finishing
    last must not undo a newer generation. A caller that named a release means what it
    said and is not re-checked.
    """

    release, follows_current = resolve_release_target(args, source)
    if not follows_current:
        return release, None
    return release, lambda: recheck_current_release(source, release)


def _clear_independent_list_cache(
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


def _publication_web_inputs(release: FixedRelease, *, disk_free: int) -> frozenset[str]:
    # The hosted daily runner will publish into this same mirror. Do not fetch a
    # single extra object. Leave at least 15/16 of its free space for SQLite,
    # the seal and other datasets; never carry more than 3 GiB between stages.
    manifest = release.dataset_manifests.get("equity_web.source_responses")
    if manifest is None:
        return frozenset()
    budget = min(3 * 1024**3, disk_free // 16)
    keys = set()
    # A new receipt day normally changes the latest month, whose complete history
    # the same daily run verifies after publication. Preserve those exact bytes first.
    for part in reversed(manifest.partitions):
        for obj in reversed(part.objects):
            if MAX_BUFFERED_OBJECT_BYTES < obj.bytes <= budget:
                keys.add(obj.key)
                budget -= obj.bytes
    return frozenset(keys)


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
    with prefetching_hydration_cache(
        cache, release=release, dataset_names=dataset_names, bucket=bucket
    ) as hydration_cache:
        if (
            mode == "daily"
            and hydration_cache.evict_large_after_read
            and hydration_cache.root.is_dir()
        ):
            hydration_cache.keep_for_export = _publication_web_inputs(
                release, disk_free=shutil.disk_usage(hydration_cache.root).free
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
            prove_retained_dataset="equity_web.source_responses" if mode == "daily" else None,
            prepare_copy=(
                lambda path: _clear_independent_list_cache(
                    release, path=path, mirror=cache.root, bucket=bucket, timed=True
                )
            )
            if mode != "portfolio" and "edinet.list_responses" not in dataset_names
            else None,
        )
        if report.retained_rows is not None:
            # Optional local optimization only; the standard exact export remains valid.
            with suppress(OSError):
                save_proof(cache.root, report.retained_rows)
        return report


def _hydrate(args: argparse.Namespace) -> int:
    try:
        with open_lake(mirror=args.mirror, bucket=args.bucket) as (session, cache):
            release, still_current = _resolve_write_target(args, cache.source)
            report = hydrate_release(
                session,
                cache,
                store=args.store,
                release=release,
                bucket=args.bucket,
                mode=args.mode,
                still_current=still_current,
            )
    except (
        sqlite3.Error,
        LakeCredentialError,
        LakeHydrateError,
        LakeStoreOriginError,
        LakeObjectError,
        LakePublishError,
        LakeReadError,
        OSError,
        ValueError,
    ) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    print(json.dumps(report.as_dict(), sort_keys=True))
    return 0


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
        _clear_independent_list_cache(release, path=path, mirror=mirror, bucket=bucket, timed=True)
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


def _dehydrate(args: argparse.Namespace) -> int:
    """Empty a market SQLite copy of every row the named release already publishes."""

    try:
        with open_lake_source(mirror=args.mirror, bucket=args.bucket) as source:
            release, still_current = _resolve_write_target(args, source)
            if args.source is None:
                _clear_independent_list_cache(
                    release, path=args.store, mirror=args.mirror, bucket=args.bucket, timed=False
                )
                report = dehydrate_market_store(
                    args.store, release=release, still_current=still_current, catalog=LAKE_DATASETS
                )
            else:
                report = prepare_market_transfer(
                    args.source,
                    args.store,
                    release=release,
                    mirror=args.mirror,
                    bucket=args.bucket,
                    still_current=still_current,
                )
    except (
        LakeCredentialError,
        LakeHydrateError,
        LakeObjectError,
        LakePublishError,
        LakeReadError,
        OSError,
        ValueError,
    ) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    print(json.dumps(report.as_dict(), sort_keys=True))
    return 0


def _gc(args: argparse.Namespace) -> int:
    """Plan deletion from the root closure; delete only against that same plan."""

    try:
        plan = plan_gc(args.mirror)
        if args.apply:
            if not args.plan_hash:
                print("error: --apply requires --plan-hash from the dry run", file=sys.stderr)
                return 1
            deleted = apply_gc(args.mirror, plan, plan_hash=args.plan_hash)
            print(
                json.dumps({"deleted": list(deleted), "plan_hash": plan.plan_hash}, sort_keys=True)
            )
            return 0
    except (LakeObjectError, LakeRetentionError, OSError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    print(json.dumps(plan.as_dict(), sort_keys=True))
    return 0
