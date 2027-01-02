"""Publish or read the independent world observation view under its existing owners."""

from __future__ import annotations

import argparse
import os
import re

# Fixed read-only gh command on the trusted Actions runner.
import subprocess  # nosec B404
import sys
from collections.abc import Callable
from contextlib import closing, suppress
from dataclasses import dataclass
from datetime import UTC, date, datetime
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Protocol

from baibai_engine.primitives.json import encode_json
from baibai_engine.primitives.time import JST
from baibai_engine.storage.filesystem import write_private_bytes_new
from baibai_engine.storage.objects.json import SavedObject, put_private, read_private
from baibai_engine.storage.objects.r2 import (
    Boto3R2Store,
    LakePublishError,
    ObjectStore,
    PinnedDownloadStore,
    R2Error,
    R2OperationStopped,
)
from baibai_engine.storage.snapshots.sources import sha256_file
from baibai_engine.world_economy.publication_receipt import (
    WorldCanonicalCheck,
    WorldViewReceipt,
)
from baibai_engine.world_economy.view import (
    WORLD_VIEW_MAX_BYTES,
    WorldView,
    decode_world_view,
    require_world_publication_ready,
    world_view_bytes,
)
from baibai_jobs.integration.economic_sources import read_canonical
from baibai_jobs.publication.lease import PublicationLeaseHandle, _load_handle, verify_held

WORLD_VIEW_KEY = "views/world.json"


@dataclass(frozen=True, slots=True)
class WorldReadback:
    serving: SavedObject
    receipt: WorldViewReceipt


class WorldProjection(Protocol):
    def __call__(
        self, source: Path, /, *, as_of: date, known_at: datetime, published_at: datetime
    ) -> WorldView: ...


def _now() -> datetime:
    return datetime.now(UTC)


def _require_current_main() -> None:
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return
    expected = os.environ.get("GITHUB_SHA", "")
    repository = os.environ.get("GITHUB_REPOSITORY", "")
    if not re.fullmatch(r"[0-9a-f]{40}", expected) or repository != "koumatsumoto/baibai-loop":
        raise ValueError("cannot verify world publisher revision")
    # Repository is exact-allowlisted; no shell or dynamic command is used.
    result = subprocess.run(  # nosec B603 B607
        [
            "gh",
            "api",
            "--hostname",
            "github.com",
            "--method",
            "GET",
            f"repos/{repository}/git/ref/heads/main",
            "--jq",
            ".object.sha",
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if result.returncode != 0 or result.stdout.strip() != expected:
        raise ValueError("main changed or could not be verified before world publication")


def _readback(
    saved: SavedObject, *, verified_at: datetime, checked: WorldCanonicalCheck | None = None
) -> WorldReadback:
    view = decode_world_view(saved.payload)
    receipt = WorldViewReceipt(
        generation=view.generation,
        view_sha256=sha256(saved.payload).hexdigest(),
        serving_etag=saved.etag,
        verified_at=verified_at,
        checked_canonical=checked,
    )
    if verified_at < view.published_at:
        raise LakePublishError("world publication follows its readback clock")
    return WorldReadback(saved, receipt)


def read_current(serving: ObjectStore, *, clock: Callable[[], datetime] = _now) -> WorldReadback:
    """Fix the exact authenticated serving body and actual readback clock once."""
    saved = read_private(serving, WORLD_VIEW_KEY, max_bytes=WORLD_VIEW_MAX_BYTES)
    if saved is None:
        raise LakePublishError("world view is not published")
    return _readback(saved, verified_at=clock())


def publish_current(
    private: PinnedDownloadStore,
    serving: ObjectStore,
    *,
    lease: PublicationLeaseHandle,
    scratch: Path,
    project: WorldProjection,
    as_of: date | None = None,
    clock: Callable[[], datetime] = _now,
    before_put: Callable[[], None] = _require_current_main,
) -> WorldReadback:
    """Keep the last good view on source or validation failure, never write other views."""
    if lease.purpose not in ("materialize", "operator"):
        raise ValueError("world publication requires the materialize or operator lease")
    verify_held(private, lease, now=clock())
    with TemporaryDirectory(prefix="world-canonical-", dir=scratch) as temporary:
        source = Path(temporary) / "indicators.sqlite"
        canonical = read_canonical(private, source)
        digest = sha256_file(source)
        known_at = clock()
        if (
            not canonical.etag
            or canonical.size != source.stat().st_size
            or canonical.metadata.get("sha256") != digest
            or (canonical.last_modified is not None and canonical.last_modified > known_at)
        ):
            raise LakePublishError("world canonical snapshot failed integrity")
        day = as_of or known_at.astimezone(JST).date()
        if day > known_at.astimezone(JST).date():
            raise ValueError("world period cutoff follows the verified observation clock")
        proposed = project(source, as_of=day, known_at=known_at, published_at=known_at)
        require_world_publication_ready(proposed)
    before = read_private(serving, WORLD_VIEW_KEY, max_bytes=WORLD_VIEW_MAX_BYTES)
    current = decode_world_view(before.payload) if before is not None else None
    if current is not None and (
        proposed.as_of < current.as_of or proposed.known_at < current.known_at
    ):
        raise ValueError("world publication would replace a later observation")
    changed = current is None or current.generation != proposed.generation
    if changed:
        # The checked canonical copy was current on both sides of its one download.
        # The existing lease excludes canonical writers and is verified again at PUT.
        proposed = WorldView.model_validate(
            proposed.model_dump(mode="python") | {"published_at": clock()}
        )
        payload = world_view_bytes(proposed)
        before_put()
        verify_held(private, lease, now=clock())
        try:
            put_private(
                serving,
                WORLD_VIEW_KEY,
                payload,
                previous_etag=before.etag if before else None,
                max_bytes=WORLD_VIEW_MAX_BYTES,
                single_attempt=True,
            )
        except R2Error as error:
            if not error.transport_uncertain:
                raise
            # A lost acknowledgement admits one exact readback, never a second PUT.
        after = read_private(serving, WORLD_VIEW_KEY, max_bytes=WORLD_VIEW_MAX_BYTES)
        if after is None or after.payload != payload:
            raise LakePublishError("world publication readback differs")
    else:
        assert before is not None
        after = before
    checked = WorldCanonicalCheck(
        sha256=digest,
        etag=canonical.etag,
        size=canonical.size,
        checked_at=known_at,
        changed=changed,
    )
    return _readback(after, verified_at=clock(), checked=checked)


def _outside_checkout(path: Path) -> None:
    resolved = path.resolve()
    if any((item / ".git").exists() for item in (resolved, *resolved.parents)):
        raise ValueError("private world readback must be outside a Git checkout")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="baibai-jobs world-view", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    publish = commands.add_parser("publish", help="publish verified current world observations")
    publish.add_argument("--lease-handle", type=Path, required=True)
    publish.add_argument("--scratch", type=Path, required=True)
    publish.add_argument("--asof", type=date.fromisoformat)
    read = commands.add_parser("read", help="fix the current world view for one research cycle")
    for command in (publish, read):
        command.add_argument(
            "--receipt-dir", type=Path, required=True, help="new private directory"
        )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    created_receipt_dir = False
    try:
        _outside_checkout(args.receipt_dir)
        args.receipt_dir.mkdir(mode=0o700, exist_ok=False)
        created_receipt_dir = True
        with closing(
            Boto3R2Store(
                bucket=os.environ.get("R2_SERVING_BUCKET") or "baibai-serving",
                verify_put_with_head=False,
            )
        ) as serving:
            if args.command == "publish":
                from baibai_engine.world_economy.projection import prepare_world_view

                _outside_checkout(args.scratch)
                with closing(
                    Boto3R2Store(bucket=os.environ.get("R2_STORES_BUCKET") or "baibai-stores")
                ) as private:
                    result = publish_current(
                        private,
                        serving,
                        lease=_load_handle(args.lease_handle),
                        scratch=args.scratch,
                        project=prepare_world_view,
                        as_of=args.asof,
                    )
            else:
                result = read_current(serving)
        write_private_bytes_new(args.receipt_dir / "view.json", result.serving.payload)
        write_private_bytes_new(
            args.receipt_dir / "receipt.json",
            encode_json(result.receipt.model_dump(mode="json")).encode(),
        )
    except (
        OSError,
        RuntimeError,
        ValueError,
        subprocess.SubprocessError,
        R2OperationStopped,
    ) as error:
        # Keep protected readback content and credential-bearing exception details private.
        if created_receipt_dir:
            with suppress(OSError):
                args.receipt_dir.rmdir()
        print(f"world view failed: {type(error).__name__}", file=sys.stderr)
        return 1
    print("world view verified; private readback saved")
    return 0
