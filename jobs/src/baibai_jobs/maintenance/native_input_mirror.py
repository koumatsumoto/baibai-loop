"""Mirror exact retained native inputs from an explicit finite, digest-pinned plan."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Lock
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from baibai_engine.primitives.json import unique_json_object
from baibai_engine.storage.filesystem import fsync_directory, write_bytes_atomic
from baibai_engine.storage.objects.r2 import Boto3R2Store, LakePublishError, R2OperationStopped
from baibai_engine.storage.snapshots.sources import sha256_file

_SHA = r"[0-9a-f]{64}"
_RELATIVE_KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*(?:/[A-Za-z0-9][A-Za-z0-9._-]*)+")
_JQUANTS = (
    r"(?:daily-bars|financial-summaries|market-calendar|master|"
    r"margin-alerts|margin-interest|short-sale-reports)"
)
_FIXED_JQUANTS = (
    r"(?:price|financial|market-calendar|margin-alerts|margin-interest|short-sale-reports)"
)
_CONTENT_KEYS = (
    rf"l1/edinet/archives/v1/objects/({_SHA})\.zip",
    rf"l1/edinet/lists/v1/objects/({_SHA})\.body\.gz",
    rf"l1/jquants/{_JQUANTS}/v1/packs/({_SHA})\.json\.gz",
    rf"fixed-inputs/edinet/v1/(?:selections|lists|archives)/({_SHA})\.json",
    rf"fixed-inputs/jquants-{_FIXED_JQUANTS}/v1/(?:selections|months)/({_SHA})\.json",
    rf"fixed-inputs/economic/v1/({_SHA})\.json",
    rf"l1/sec/edgar/v1/objects/({_SHA})",
)
_NAMED_KEYS = frozenset(
    {
        "l1/sec/edgar/v1/current.json.zst",
        "l1/alpaca/sip-history/v1/roster.json",
        "l1/alpaca/sip-split-window/v2/current.json.zst",
        "l1/alpaca/current-split-prices.sqlite.zst",
        "l1/nasdaq/symbol-history-boundaries/v1/current.json",
        "l2/us/sec-financial/v1/current.bin",
        "market/listing-master/current.json",
    }
)
_NAMED_PATTERNS = (
    r"l1/edinet/(?:archives|lists)/v1/head\.json",
    rf"l1/jquants/{_JQUANTS}/v1/head\.json",
    r"l1/alpaca/sip-daily/v1/[0-9]{4}-[0-9]{2}-[0-9]{2}\.json",
    (
        r"l1/alpaca/sip-history/v1/[0-9]{4}/(?:through-[0-9]{4}-[0-9]{2}-[0-9]{2}/)?"
        r"(?:calendar\.json|manifest\.json|chunks/[0-9]{4}\.json)"
    ),
)
# Verified GET reads one bounded payload. Four concurrent reads admit up to 256 MiB
# of body bytes, not a claim about total process memory.
_MAX_OBJECT_BYTES = 64 * 1024**2
_WORKERS = 4
type _Size = Annotated[int, Field(strict=True, gt=0, le=_MAX_OBJECT_BYTES)]


class NativeMirrorError(ValueError):
    """The supplied plan or one exact local/remote body cannot be accepted."""


def _validate_key(key: str, digest: str) -> None:
    if not _RELATIVE_KEY.fullmatch(key):
        raise NativeMirrorError("invalid relative native object key")
    for pattern in _CONTENT_KEYS:
        match = re.fullmatch(pattern, key)
        if match is not None:
            if match.group(1) != digest:
                raise NativeMirrorError("content-addressed native key differs from its digest")
            return
    if key in _NAMED_KEYS or any(re.fullmatch(pattern, key) for pattern in _NAMED_PATTERNS):
        return
    raise NativeMirrorError("native object key is outside the supported input owners")


class _Entry(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    key: Annotated[str, Field(strict=True)]
    sha256: Annotated[str, Field(pattern=rf"^{_SHA}$", strict=True)]
    bytes: _Size | None
    max_bytes: _Size | None = None

    @model_validator(mode="after")
    def _fixed_identity(self) -> Self:
        if (self.bytes is None) == (self.max_bytes is None):
            raise NativeMirrorError(
                "specify exact bytes or an explicit bound when bytes are unknown"
            )
        _validate_key(self.key, self.sha256)
        return self

    @property
    def bound(self) -> int:
        if self.bytes is not None:
            return self.bytes
        assert self.max_bytes is not None
        return self.max_bytes

    def accepts_size(self, size: int) -> bool:
        return 0 < size <= self.bound and (self.bytes is None or self.bytes == size)


class _Plan(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    format: Literal["native-mirror-plan-v1"]
    entries: Annotated[tuple[_Entry, ...], Field(min_length=1)]


def _read_plan(path: Path, expected_sha256: str) -> tuple[_Entry, ...]:
    payload = path.read_bytes()
    if (
        not re.fullmatch(_SHA, expected_sha256)
        or hashlib.sha256(payload).hexdigest() != expected_sha256
    ):
        raise NativeMirrorError("native mirror plan digest differs")
    try:
        plan = _Plan.model_validate(json.loads(payload, object_pairs_hook=unique_json_object))
    except ValueError:
        # Do not include arbitrary malformed input values in operational logs.
        raise NativeMirrorError("invalid native mirror plan") from None
    unique: dict[str, _Entry] = {}
    for entry in plan.entries:
        previous = unique.setdefault(entry.key, entry)
        if previous != entry:
            raise NativeMirrorError("conflicting native object identity in plan")
    return tuple(unique.values())


def _destination(root: Path, key: str) -> Path:
    path = root / key
    if (
        root not in path.parents
        or path.resolve() != path
        or any(
            candidate.is_symlink()
            for candidate in (path, *path.parents)
            if root in candidate.parents
        )
    ):
        raise NativeMirrorError("native mirror path escapes its root or uses a symlink")
    if any(
        parent.exists() and not parent.is_dir() for parent in path.parents if root in parent.parents
    ):
        raise NativeMirrorError("native mirror destination has a non-directory parent")
    return path


def _existing_size(entry: _Entry, path: Path) -> int | None:
    if path.is_symlink() or path.resolve() != path:
        raise NativeMirrorError("native mirror path uses a symlink")
    if not path.exists():
        return None
    if not path.is_file():
        raise NativeMirrorError("native mirror destination is not a regular file")
    size = path.stat().st_size
    if not entry.accepts_size(size) or sha256_file(path) != entry.sha256:
        raise NativeMirrorError(f"existing native object differs; keep it: {entry.key}")
    return size


def _install_new(entry: _Entry, path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink() or path.resolve() != path:
        raise NativeMirrorError("native mirror path uses a symlink")
    # A verified body is installed create-only. Even a competing local creator
    # must not have its differing bytes replaced.
    with TemporaryDirectory(prefix=".native-mirror-", dir=path.parent) as temporary:
        staged = Path(temporary) / "body"
        write_bytes_atomic(staged, payload)
        try:
            path.hardlink_to(staged)
        except FileExistsError:
            if _existing_size(entry, path) is None:
                raise NativeMirrorError(
                    "native mirror destination disappeared during installation"
                ) from None
        fsync_directory(path.parent)


type _Target = tuple[_Entry, Path]


def _fetch_one(store: Boto3R2Store, target: _Target) -> tuple[bool, int]:
    entry, path = target
    present = _existing_size(entry, path)
    if present is not None:
        return False, present
    saved = store.get_verified_object(
        entry.key, sha256=entry.sha256, max_bytes=entry.bound, single_attempt=True
    )
    if saved is None:
        raise NativeMirrorError(f"fixed native object is missing: {entry.key}")
    payload, metadata = saved
    if not entry.accepts_size(len(payload)) or len(payload) != metadata.size:
        raise NativeMirrorError(f"fixed native object size differs: {entry.key}")
    _install_new(entry, path, payload)
    return True, len(payload)


def _count(totals: dict[str, int], fetched: bool, size: int) -> None:
    prefix = "fetched" if fetched else "reused"
    totals[f"{prefix}_objects"] += 1
    totals[f"{prefix}_bytes"] += size


def _fetch_missing(store: Boto3R2Store, targets: list[_Target], totals: dict[str, int]) -> None:
    stopped = Event()
    failure_lock = Lock()
    first_error: BaseException | None = None

    def admit() -> None:
        if stopped.is_set():
            raise NativeMirrorError("native mirror stopped after a failed object")

    def fetch(target: _Target) -> tuple[bool, int]:
        nonlocal first_error
        try:
            admit()
            return _fetch_one(store, target)
        except BaseException as error:
            with failure_lock:
                if first_error is None:
                    first_error = error
                    stopped.set()
            raise

    # The existing owner-specific one-attempt R2 scope checks admission just before
    # GET and stops on authorization/throttle rejection. Join all admitted workers.
    try:
        with store.fixed_get_worker_scope(admit) as parallel:
            width = _WORKERS if parallel else 1
            with ThreadPoolExecutor(max_workers=width) as pool:
                for fetched, size in pool.map(fetch, targets, buffersize=width):
                    _count(totals, fetched, size)
    except BaseException:
        if first_error is not None:
            raise first_error from None
        raise


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="baibai-jobs mirror-native-inputs")
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--plan-sha256", required=True)
    parser.add_argument("--mirror", type=Path, required=True)
    parser.add_argument("--bucket", required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    totals = {"fetched_objects": 0, "fetched_bytes": 0, "reused_objects": 0, "reused_bytes": 0}
    try:
        entries = _read_plan(args.plan, args.plan_sha256)
        root = args.mirror.resolve()
        if root.exists() and not root.is_dir():
            raise NativeMirrorError("native mirror root is not a directory")
        missing: list[_Target] = []
        # Verify the entire plan and all existing destinations before opening R2.
        for entry in entries:
            path = _destination(root, entry.key)
            size = _existing_size(entry, path)
            if size is None:
                missing.append((entry, path))
            else:
                _count(totals, False, size)
        if missing:
            with closing(Boto3R2Store(bucket=args.bucket)) as store:
                _fetch_missing(store, missing, totals)
    except (LakePublishError, R2OperationStopped, OSError, KeyError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    print(
        json.dumps(
            {
                "format": "native-mirror-result-v1",
                "plan_sha256": args.plan_sha256,
                "complete": True,
                "objects": totals["fetched_objects"] + totals["reused_objects"],
                "bytes": totals["fetched_bytes"] + totals["reused_bytes"],
                **totals,
            },
            sort_keys=True,
        )
    )
    return 0
