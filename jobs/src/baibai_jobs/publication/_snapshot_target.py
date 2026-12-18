"""Select the current or an explicitly pinned snapshot release."""

from __future__ import annotations

import argparse

from baibai_engine.storage.snapshots.objects import LakeObjectSource
from baibai_engine.storage.snapshots.reader import (
    FixedRelease,
    LakeReadError,
    resolve_current_release,
    resolve_release,
)
from baibai_jobs.publication.datasets import LAKE_DATASETS
from baibai_jobs.publication.policy import release_policy_for_profile


def add_release_target(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--release", help="use this release instead of the current pointer")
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
    return (
        resolve_current_release(
            source, catalog=LAKE_DATASETS, policy=release_policy_for_profile("production")
        ),
        True,
    )
