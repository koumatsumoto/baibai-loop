"""Market lake CLI dispatch, manifest reads, and local object inventory."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable
from pathlib import Path

import yaml
from pydantic import JsonValue

from baibai_engine.data_collection.providers.edinet.fields import parse_doc_id
from baibai_engine.machine_analysis.observations.financials.edinet_facts.models import (
    filing_identity,
)
from baibai_engine.machine_analysis.observations.financials.edinet_facts.reader import (
    read_segment_facts,
)
from baibai_engine.primitives.stocks import normalize_ticker
from baibai_engine.storage.snapshots.inventory import inventory
from baibai_engine.storage.snapshots.objects import (
    LakeCredentialError,
    LakeObjectCache,
    LakeObjectError,
    open_lake_source,
)
from baibai_engine.storage.snapshots.reader import LakeReadError, resolve_release
from baibai_jobs.publication._snapshot_target import add_release_target, resolve_release_target


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="baibai-jobs snapshots")
    subparsers = parser.add_subparsers(dest="command", required=True)

    inventory_parser = subparsers.add_parser(
        "inventory",
        help="list object/byte totals and capacity classes in a local mirror",
    )
    inventory_parser.set_defaults(handler=_read)
    inventory_parser.add_argument(
        "--root",
        type=Path,
        default=Path("stores"),
        help="local bucket mirror root; the lake namespace is the lake/ subtree below it",
    )
    inventory_parser.add_argument("--format", choices=("yaml", "json"), default="yaml")

    resolve_parser = subparsers.add_parser(
        "resolve",
        help="resolve one fixed release and print the immutable identity a run would use",
    )
    resolve_parser.set_defaults(handler=_read)
    resolve_parser.add_argument("--mirror", type=Path, required=True)
    resolve_parser.add_argument(
        "--bucket", help="read manifests from this R2 bucket instead of the local mirror"
    )
    add_release_target(resolve_parser)
    resolve_parser.add_argument("--format", choices=("yaml", "json"), default="yaml")
    segments = subparsers.add_parser(
        "edinet-segments",
        help="read one named annual filing's published segment facts from a fixed release",
    )
    segments.set_defaults(handler=_read)
    segments.add_argument("--mirror", type=Path, required=True)
    segments.add_argument("--bucket", help="read missing objects from this R2 bucket")
    segments.add_argument("--release", required=True)
    segments.add_argument("--manifest-sha256", required=True)
    segments.add_argument("--ticker", required=True)
    segments.add_argument("--doc-id", required=True)
    segments.add_argument("--submitted-at", required=True, help="exact EDINET submission, JST")
    segments.add_argument("--format", choices=("yaml", "json"), default="json")
    from baibai_jobs.publication.snapshot_write_cli import add_write_commands

    add_write_commands(subparsers)
    return parser


def _emit(payload: dict[str, JsonValue], output_format: str) -> None:
    if output_format == "json":
        print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
    else:
        print(yaml.safe_dump(payload, sort_keys=False))


def _resolved_release(args: argparse.Namespace) -> dict[str, JsonValue]:
    """Freeze one release and describe it, without dereferencing any data object."""

    with open_lake_source(mirror=args.mirror, bucket=args.bucket) as source:
        release, _ = resolve_release_target(args, source)
    return {
        "schema_version": 1,
        "kind": "lake_release",
        "status": "ok",
        "release_id": release.release_id,
        "manifest_key": release.manifest_key,
        "manifest_sha256": release.manifest_sha256,
        "data_as_of": release.data_as_of.isoformat(),
        "datasets": [
            {
                "dataset": name,
                "build_id": manifest.build_id,
                "contract_version": manifest.contract_version,
                "data_as_of": manifest.data_as_of.isoformat(),
                "coverage_status": manifest.coverage_status,
                "manifest_sha256": release.dataset_manifest_sha256[name],
                "partitions": len(manifest.partitions),
                "objects": manifest.totals.objects,
                "bytes": manifest.totals.bytes,
                "rows": manifest.totals.rows,
            }
            for name, manifest in sorted(release.dataset_manifests.items())
        ],
    }


def _read(args: argparse.Namespace) -> int:
    try:
        if args.command == "inventory":
            payload = inventory(args.root)
        elif args.command == "edinet-segments":
            identity = filing_identity(
                normalize_ticker(args.ticker), parse_doc_id(args.doc_id), args.submitted_at
            )
            with open_lake_source(mirror=args.mirror, bucket=args.bucket) as source:
                release = resolve_release(
                    source, args.release, manifest_sha256=args.manifest_sha256
                )
                payload = read_segment_facts(
                    release, LakeObjectCache(root=args.mirror, source=source), identity
                )
        else:
            payload = _resolved_release(args)
        _emit(payload, args.format)
        return 0
    except (LakeCredentialError, LakeObjectError, LakeReadError, OSError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1


def main(argv: list[str] | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    parser = build_parser()
    if not arguments or arguments[0] in {"-h", "--help"}:
        parser.print_help()
        return 0
    args = parser.parse_args(arguments)
    handler: Callable[[argparse.Namespace], int] = args.handler
    return handler(args)


if __name__ == "__main__":
    raise SystemExit(main())
