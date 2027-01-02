"""Publish one fixed reviewed ETF collection, independently of stocks and the App."""

from __future__ import annotations

import argparse
import re
import stat
import sys
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path

from baibai_engine.opportunities.funds import (
    FundArtifact,
    artifact_bytes,
    decode_fund_artifact,
    decode_fund_view,
    publish_fund_view,
)
from baibai_engine.primitives.json import encode_json
from baibai_engine.storage.filesystem import write_private_bytes_new
from baibai_engine.storage.objects.json import (
    MAX_PRIVATE_OBJECT_BYTES,
    SavedObject,
    put_private,
    read_fixed_private,
    read_private,
)
from baibai_engine.storage.objects.r2 import (
    Boto3R2Store,
    LakeCASConflict,
    LakePublishError,
    ObjectStore,
    R2Error,
    R2OperationStopped,
)

FUND_VIEW_KEY = "opportunities/etf.json"
_DIGEST = re.compile(r"[a-f0-9]{64}")


@dataclass(frozen=True, slots=True)
class PublishedFunds:
    generation: str
    archive_key: str
    archive: SavedObject
    serving: SavedObject
    changed: bool


def _archive(private: ObjectStore, artifact: FundArtifact) -> tuple[str, SavedObject]:
    digest = artifact.generation
    key = f"funds/artifacts/{digest}.json"
    payload = artifact_bytes(artifact)
    saved = read_fixed_private(private, key, sha256=digest)
    if saved is None:
        try:
            put_private(private, key, payload, previous_etag=None, single_attempt=True)
        except LakeCASConflict:
            # A create-only concurrent winner is acceptable only if the bytes match.
            pass
        except R2Error as error:
            if not error.transport_uncertain:
                raise
        saved = read_fixed_private(private, key, sha256=digest)
    if saved is None or saved.payload != payload:
        raise LakePublishError("fund archive readback differs")
    return key, saved


def _matches_current(before: SavedObject, artifact: FundArtifact) -> bool:
    try:
        current = decode_fund_view(before.payload)
        if current.artifact_generation != artifact.generation:
            return False
        expected = publish_fund_view(artifact, now=current.published_at)
    except ValueError:
        # Replacement is bound to the pinned wire even when an old view cannot be decoded.
        return False
    return before.payload == artifact_bytes(expected)


def publish_artifact(
    artifact_payload: bytes,
    *,
    expected_current_wire_sha256: str,
    private: ObjectStore,
    serving: ObjectStore,
    now: datetime,
) -> PublishedFunds:
    """Accept a single complete reviewed collection, never merge or infer one."""
    if (
        expected_current_wire_sha256 != "absent"
        and _DIGEST.fullmatch(expected_current_wire_sha256) is None
    ):
        raise ValueError("expected current fund wire SHA is invalid")
    artifact = decode_fund_artifact(artifact_payload)
    view = publish_fund_view(artifact, now=now)
    payload = artifact_bytes(view)

    before = read_private(serving, FUND_VIEW_KEY)
    previous = sha256(before.payload).hexdigest() if before else "absent"
    unchanged = before is not None and _matches_current(before, artifact)
    if not unchanged and previous != expected_current_wire_sha256:
        raise LakeCASConflict("fund current wire SHA differs")

    key, archived = _archive(private, artifact)
    if unchanged:
        assert before is not None
        after = before
    else:
        try:
            put_private(
                serving,
                FUND_VIEW_KEY,
                payload,
                previous_etag=before.etag if before else None,
                single_attempt=True,
            )
        except R2Error as error:
            if not error.transport_uncertain:
                raise
            # A lost acknowledgment can be resolved by an exact GET, never a second PUT.
        received = read_private(serving, FUND_VIEW_KEY)
        if received is None or received.payload != payload:
            raise LakePublishError("fund publication readback differs")
        after = received

    return PublishedFunds(view.generation, key, archived, after, not unchanged)


def _outside_checkout(path: Path) -> None:
    resolved = path.resolve()
    if any((item / ".git").exists() for item in (resolved, *resolved.parents)):
        raise ValueError("private fund files must be outside a Git checkout")


def _load_payload(path: Path, digest: str) -> bytes:
    if _DIGEST.fullmatch(digest) is None:
        raise ValueError("fund artifact SHA is invalid")
    _outside_checkout(path)
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) & 0o077:
        raise ValueError("fund artifact must be a private regular file")
    with path.open("rb") as stream:
        payload = stream.read(MAX_PRIVATE_OBJECT_BYTES + 1)
    if len(payload) > MAX_PRIVATE_OBJECT_BYTES or sha256(payload).hexdigest() != digest:
        raise ValueError("fund artifact does not match the fixed SHA")
    return payload


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="baibai-jobs publish-funds", description=__doc__)
    parser.add_argument("--artifact", type=Path, required=True)
    parser.add_argument("--artifact-sha256", required=True)
    parser.add_argument(
        "--expected-current-wire-sha256", required=True, help="verified current wire SHA or absent"
    )
    parser.add_argument("--receipt-dir", type=Path, required=True, help="new private directory")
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
                    "archive_etag": result.archive.etag,
                    "archive_sha256": sha256(result.archive.payload).hexdigest(),
                    "serving_etag": result.serving.etag,
                    "serving_sha256": sha256(result.serving.payload).hexdigest(),
                    "changed": result.changed,
                }
            ).encode(),
        )
    except (OSError, RuntimeError, ValueError, R2OperationStopped) as error:
        # The authored evidence and readback are private; log only the failure class.
        print(f"fund publication failed: {type(error).__name__}", file=sys.stderr)
        return 1
    print("fund publication verified; private receipt saved")
    return 0
