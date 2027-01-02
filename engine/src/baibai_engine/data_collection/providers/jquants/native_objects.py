"""Integrity-checked conditional object writes shared by native J-Quants stores."""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
from typing import Any

from baibai_engine.storage.objects.r2 import (
    LakeCASConflict,
    LakePublishError,
    ObjectMetadataReader,
    ObjectStore,
)


def _json(value: Any) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode()


def _digest(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def read_local_fixed_bytes(
    root: Path, key: str, digest: str, *, max_bytes: int = 64 * 1024**2
) -> bytes:
    """Read the exact content-addressed J-Quants object without transport metadata."""
    if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
        raise ValueError("invalid fixed native object digest")
    root = root.resolve()
    path = (root / key).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        raise LakePublishError("local fixed native object is unavailable")
    with path.open("rb") as stream:
        payload = stream.read(max_bytes + 1)
    if not 0 < len(payload) <= max_bytes or _digest(payload) != digest:
        raise LakePublishError("local fixed native object failed integrity")
    return payload


def _read(store: ObjectStore, key: str) -> tuple[bytes, str] | None:
    before = store.head(key)
    if before is None:
        return None
    payload = store.get_bytes(key)
    after = store.head(key)
    if (
        after is None
        or before.etag != after.etag
        or len(payload) != before.size
        or _digest(payload) != before.metadata.get("sha256")
    ):
        raise LakePublishError("native L1 object changed or failed integrity")
    return payload, before.etag


def _read_fixed_pack(store: ObjectStore, key: str) -> bytes | None:
    # Content-addressed packs need a coherent GET, not a mutable head's ETag fence.
    if isinstance(store, ObjectMetadataReader):
        response = store.get_bytes_with_metadata(key)
        if response is None:
            return None
        payload, remote = response
        if len(payload) != remote.size or _digest(payload) != remote.metadata.get("sha256"):
            raise LakePublishError("native L1 object failed integrity")
        return payload
    saved = _read(store, key)
    return None if saved is None else saved[0]


def _put(
    store: ObjectStore, key: str, payload: bytes, directory: Path, *, etag: str | None
) -> None:
    """Retry the identical conditional write, never a newly generated receipt."""
    digest = _digest(payload)
    path = directory / (digest + ".object")
    path.write_bytes(payload)
    for attempt in range(2):
        try:
            store.put_file(
                key,
                path,
                sha256=digest,
                content_md5=base64.b64encode(
                    hashlib.md5(payload, usedforsecurity=False).digest()
                ).decode(),
                content_type="application/octet-stream",
                if_match=etag,
                if_none_match=etag is None,
            )
        except LakePublishError:
            saved = _read(store, key)
            if saved is not None and saved[0] == payload:
                return
            if saved is not None and saved[1] != etag:
                raise LakeCASConflict("native L1 writer changed; retry from its head") from None
            if attempt:
                raise
        else:
            saved = _read(store, key)
            if saved is None or saved[0] != payload:
                raise LakePublishError("native L1 write outcome is unconfirmed")
            return
