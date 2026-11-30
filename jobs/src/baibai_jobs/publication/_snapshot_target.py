"""The three ways snapshot commands name a single fixed release."""

from __future__ import annotations

import argparse
from pathlib import Path

from baibai_engine.storage.snapshots.models import LakeReleaseSourceRef, load_lake_model_json
from baibai_engine.storage.snapshots.objects import LakeObjectSource
from baibai_engine.storage.snapshots.reader import (
    FixedRelease,
    LakeReadError,
    resolve_current_release,
    resolve_release,
    resolve_release_ref,
)
from baibai_jobs.publication.datasets import LAKE_DATASETS
from baibai_jobs.publication.policy import release_policy_for_profile


def add_release_target(parser: argparse.ArgumentParser) -> None:
    target = parser.add_mutually_exclusive_group()
    target.add_argument("--release", help="use this release instead of the current pointer")
    target.add_argument(
        "--release-ref", type=Path, help="use a typed digest-pinned release reference"
    )
    parser.add_argument("--manifest-sha256", help="required digest when --release is used")


def resolve_release_target(
    args: argparse.Namespace, source: LakeObjectSource
) -> tuple[FixedRelease, bool]:
    """Return the fixed release and whether it was selected through the current pointer."""
    if args.release is not None:
        if args.manifest_sha256 is None:
            raise LakeReadError("--release requires --manifest-sha256")
        return resolve_release(source, args.release, manifest_sha256=args.manifest_sha256), False
    if args.manifest_sha256 is not None:
        raise LakeReadError("--manifest-sha256 is valid only with --release")
    if args.release_ref is not None:
        reference = load_lake_model_json(args.release_ref.read_bytes(), LakeReleaseSourceRef)
        return resolve_release_ref(source, reference), False
    return (
        resolve_current_release(
            source, catalog=LAKE_DATASETS, policy=release_policy_for_profile("production")
        ),
        True,
    )
