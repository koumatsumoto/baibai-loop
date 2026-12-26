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


def _matches_current_artifact(before: SavedObject, artifact: StrategyArtifact) -> bool:
    """Only an exact current-schema projection can prove an idempotent publication."""
    try:
        current = decode_strategy_view(before.payload)
    except ValueError:
        # Replacement identity is the pinned wire body, not a decoded old schema.
        return False
    if current.generation != artifact.generation:
        return False
    expected = publish_strategy_view(artifact, now=current.published_at)
    return before.payload == artifact_bytes(expected)


def publish_artifact(
    artifact_payload: bytes,
    *,
    expected_current_wire_sha256: str,
    private: ObjectStore,
    serving: ObjectStore,
    now: datetime,
) -> PublishedStrategy:
    """Keep the fixed private comparison, then conditionally replace current.

    No retry of a conflicting or unconfirmed current write. Replacing current
    requires its exact wire SHA and ETag, independent of its previous schema.
    Only an exact current-schema projection of this generation is idempotent.
    """
    if (
        expected_current_wire_sha256 != "absent"
        and _DIGEST.fullmatch(expected_current_wire_sha256) is None
    ):
        raise ValueError("expected current strategy wire SHA is invalid")
    artifact = decode_artifact(artifact_payload)
    view = publish_strategy_view(artifact, now=now)
    payload = artifact_bytes(view)
    before = read_private(serving, STRATEGY_VIEW_KEY)
    previous = sha256(before.payload).hexdigest() if before else "absent"
    unchanged = before is not None and _matches_current_artifact(before, artifact)
    if not unchanged and previous != expected_current_wire_sha256:
        raise LakeCASConflict("strategy current wire SHA differs")
    key, archived = _archive_artifact(private, artifact)
    changed = not unchanged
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
    parser.add_argument(
        "--expected-current-wire-sha256", required=True, help="verified current wire SHA or absent"
    )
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
                expected_current_wire_sha256=args.expected_current_wire_sha256,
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
