"""Write-side CLI for the market lake."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections.abc import Callable
from pathlib import Path

from baibai_engine.storage.objects.r2 import LakePublishError
from baibai_engine.storage.snapshots.hydrate import LakeHydrateError, dehydrate_market_store
from baibai_engine.storage.snapshots.objects import (
    LakeCredentialError,
    LakeObjectCache,
    LakeObjectError,
    LakeObjectSource,
    open_lake,
    open_lake_source,
)
from baibai_engine.storage.snapshots.reader import (
    FixedRelease,
    LakeReadError,
    materialize_release_metadata,
    partition_objects,
    recheck_current_release,
    resolve_release,
)
from baibai_engine.storage.snapshots.retention import LakeRetentionError, apply_gc, plan_gc
from baibai_engine.storage.sqlite.source_cache.lake_origin import LakeStoreOriginError
from baibai_jobs.publication._snapshot_target import add_release_target, resolve_release_target
from baibai_jobs.publication.datasets import LAKE_DATASETS
from baibai_jobs.publication.market_store import (
    clear_independent_list_cache,
    hydrate_release,
    prepare_market_transfer,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="baibai-jobs snapshots")
    commands = parser.add_subparsers(dest="command", required=True)

    add_write_commands(commands)

    return parser


def add_write_commands(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    mirror = commands.add_parser(
        "mirror", help="retain and verify every object of one fixed published Lake release"
    )
    mirror.set_defaults(handler=_mirror)
    mirror.add_argument("--mirror", type=Path, required=True)
    mirror.add_argument("--release", required=True)
    mirror.add_argument("--manifest-sha256", required=True)
    mirror.add_argument(
        "--bucket", help="fetch missing or damaged objects; omit for local verification"
    )

    for command, mode, help_text in (
        ("hydrate", "full", "fill a fixed Market's SQLite tables (native originals stay in Lake)"),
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


def _mirror(args: argparse.Namespace) -> int:
    """Retain the physical closure, including originals omitted from SQLite hydration."""
    try:
        with open_lake_source(mirror=args.mirror, bucket=args.bucket) as source:
            release = resolve_release(source, args.release, manifest_sha256=args.manifest_sha256)
            cache = LakeObjectCache(root=args.mirror, source=source)
            # Manifest validation already prohibits repeated keys and binds each to its dataset.
            # Do not use the hydration cache: its large-object eviction is for temporary stores.
            for name in release.dataset_names():
                for item in partition_objects(release.dataset_manifest(name).partitions):
                    cache.materialize(item)
            materialize_release_metadata(cache, release)
    except (
        LakeCredentialError,
        LakeObjectError,
        LakeReadError,
        LakePublishError,
        OSError,
        ValueError,
    ) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    transfers = cache.transfers
    print(
        json.dumps(
            {
                "schema_version": 1,
                "kind": "lake_mirror",
                "status": "ok",
                "complete": True,
                "release_id": release.release_id,
                "manifest_sha256": release.manifest_sha256,
                "data_as_of": release.data_as_of.isoformat(),
                "objects": transfers.fetched_objects + transfers.reused_objects,
                "bytes": transfers.fetched_bytes + transfers.reused_bytes,
                "dataset_coverage": {
                    name: release.dataset_manifest(name).coverage_status
                    for name in release.dataset_names()
                },
                "transfers": transfers.as_dict(),
            },
            sort_keys=True,
        )
    )
    return 0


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


def _dehydrate(args: argparse.Namespace) -> int:
    """Empty a market SQLite copy of every row the named release already publishes."""

    try:
        with open_lake_source(mirror=args.mirror, bucket=args.bucket) as source:
            release, still_current = _resolve_write_target(args, source)
            if args.source is None:
                clear_independent_list_cache(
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
