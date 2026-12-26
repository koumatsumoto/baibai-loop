"""Publish a reviewed private Strategy artifact to one authenticated read model."""

from __future__ import annotations

import argparse
import re
import stat
import sys
from contextlib import ExitStack, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path

from baibai_engine.primitives.json import encode_json
from baibai_engine.storage.filesystem import write_private_bytes_new
from baibai_engine.storage.objects.json import (
    MAX_PRIVATE_OBJECT_BYTES,
    SavedObject,
    put_private,
    read_private,
)
from baibai_engine.storage.objects.r2 import (
    Boto3R2Store,
    LakeCASConflict,
    LakePublishError,
    ObjectStore,
)
from baibai_engine.strategy_lab.artifact import (
    StrategyArtifact,
    artifact_bytes,
    decode_artifact,
    decode_strategy_view,
    publish_strategy_view,
)

STRATEGY_VIEW_KEY = "views/strategy.json"
_DIGEST = re.compile(r"[a-f0-9]{64}")


@dataclass(frozen=True)
class PublishedStrategy:
    generation: str
    archive_key: str
    archive_etag: str
    archive_sha256: str
    serving: SavedObject
    changed: bool


def _archive_artifact(private: ObjectStore, artifact: StrategyArtifact) -> tuple[str, SavedObject]:
    key = f"strategy/artifacts/{artifact.generation}.json"
    payload = artifact_bytes(artifact)
    saved = read_private(private, key)
    if saved is None:
        # A content-addressed key may already have been installed; only its
        # exact bytes prove that it is the same artifact.
        with suppress(LakeCASConflict):
            put_private(private, key, payload, previous_etag=None, single_attempt=True)
        saved = read_private(private, key)
    if saved is None or saved.payload != payload:
        raise LakePublishError("strategy artifact readback differs")
    return key, saved


def publish_artifact(
    artifact_payload: bytes,
    *,
    expected_generation: str,
    private: ObjectStore,
    serving: ObjectStore,
    now: datetime,
) -> PublishedStrategy:
    """Keep the fixed private comparison, then conditionally replace current.

    No retry of a conflicting or unconfirmed current write. The same generation
    is idempotent, and its original publication time is retained.
    """
    if expected_generation != "absent" and _DIGEST.fullmatch(expected_generation) is None:
        raise ValueError("expected strategy generation is invalid")
    artifact = decode_artifact(artifact_payload)
    view = publish_strategy_view(artifact, now=now)
    payload = artifact_bytes(view)
    before = read_private(serving, STRATEGY_VIEW_KEY)
    previous = decode_strategy_view(before.payload).generation if before else "absent"
    if previous not in (expected_generation, artifact.generation):
        raise LakeCASConflict("strategy current generation differs")
    key, archived = _archive_artifact(private, artifact)
    changed = previous != artifact.generation
    if changed:
        put_private(
            serving,
            STRATEGY_VIEW_KEY,
            payload,
            previous_etag=before.etag if before else None,
            single_attempt=True,
        )
        after = read_private(serving, STRATEGY_VIEW_KEY)
        if after is None or after.payload != payload:
            raise LakePublishError("strategy publication readback differs")
    else:
        assert before is not None
        after = before
    return PublishedStrategy(
        generation=artifact.generation,
        archive_key=key,
        archive_etag=archived.etag,
        archive_sha256=sha256(archived.payload).hexdigest(),
        serving=after,
        changed=changed,
    )


def _outside_checkout(path: Path) -> None:
    resolved = path.resolve()
    if any((item / ".git").exists() for item in (resolved, *resolved.parents)):
        raise ValueError("private strategy files must be outside a Git checkout")


def _load_payload(path: Path, digest: str) -> bytes:
    if _DIGEST.fullmatch(digest) is None:
        raise ValueError("strategy artifact SHA-256 is invalid")
    _outside_checkout(path)
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) & 0o077:
        raise ValueError("strategy artifact must be a private regular file")
    with path.open("rb") as stream:
        payload = stream.read(MAX_PRIVATE_OBJECT_BYTES + 1)
    if len(payload) > MAX_PRIVATE_OBJECT_BYTES or sha256(payload).hexdigest() != digest:
        raise ValueError("strategy artifact does not match the fixed SHA")
    return payload


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="baibai-jobs publish-strategy", description=__doc__)
    parser.add_argument("--artifact", type=Path, required=True)
    parser.add_argument("--artifact-sha256", required=True)
    parser.add_argument("--expected-generation", required=True, help="current generation or absent")
    parser.add_argument(
        "--receipt-dir", type=Path, required=True, help="new private output directory"
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        payload = _load_payload(args.artifact, args.artifact_sha256)
        _outside_checkout(args.receipt_dir)
        args.receipt_dir.mkdir(mode=0o700, exist_ok=False)
        with ExitStack() as stack:
            private = Boto3R2Store(bucket="baibai-stores", verify_put_with_head=False)
            stack.callback(private.close)
            serving = Boto3R2Store(bucket="baibai-serving", verify_put_with_head=False)
            stack.callback(serving.close)
            result = publish_artifact(
                payload,
                expected_generation=args.expected_generation,
                private=private,
                serving=serving,
                now=datetime.now(UTC),
            )
        write_private_bytes_new(args.receipt_dir / "view.json", result.serving.payload)
        write_private_bytes_new(
            args.receipt_dir / "receipt.json",
            encode_json(
                {
                    "generation": result.generation,
                    "archive_key": result.archive_key,
                    "archive_etag": result.archive_etag,
                    "archive_sha256": result.archive_sha256,
                    "serving_etag": result.serving.etag,
                    "serving_sha256": sha256(result.serving.payload).hexdigest(),
                    "changed": result.changed,
                }
            ).encode(),
        )
    except (OSError, RuntimeError, ValueError) as error:
        # This command handles private comparison content. Neither a validation
        # error nor a successful receipt may be printed in shared CI logs.
        print(f"strategy publication failed: {type(error).__name__}", file=sys.stderr)
        return 1
    print("strategy publication verified; private receipt saved")
    return 0
