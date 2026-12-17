"""Conditional small JSON objects, without interpreting source or workflow state."""

from __future__ import annotations

import base64
import hashlib
import tempfile
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from baibai_engine.storage.objects.r2 import (
    Boto3R2Store,
    CheckedObjectMetadataReader,
    LakePublishError,
    ObjectStore,
    VerifiedObjectMetadataReader,
)

MAX_PRIVATE_OBJECT_BYTES = 2_000_000


@dataclass(frozen=True)
class SavedObject:
    payload: bytes
    etag: str


def read_private(
    store: ObjectStore, key: str, *, max_bytes: int = MAX_PRIVATE_OBJECT_BYTES
) -> SavedObject | None:
    # GET metadata belongs to that body; a final HEAD still detects a later version.
    if isinstance(store, CheckedObjectMetadataReader):
        response = store.get_checked_object(key, max_bytes=max_bytes)
        if response is None:
            return None
        payload, before = response
    else:
        previous = store.head(key)
        if previous is None:
            return None
        before = previous
        if not before.etag or not 0 < before.size <= max_bytes:
            raise LakePublishError("invalid private JSON object")
        payload = store.get_bytes(key)
    after = store.head(key)
    if (
        after is None
        or not before.etag
        or not 0 < before.size <= max_bytes
        or after.etag != before.etag
        or after.size != before.size
        or after.metadata.get("sha256") != before.metadata.get("sha256")
        or len(payload) != before.size
        or before.metadata.get("sha256") != hashlib.sha256(payload).hexdigest()
    ):
        raise LakePublishError("private JSON object changed or failed integrity")
    return SavedObject(payload, before.etag)


def read_write_once_private(store: ObjectStore, key: str) -> SavedObject | None:
    """Read a create-only JSON object, checking the body and metadata from one response."""
    if isinstance(store, CheckedObjectMetadataReader):
        response = store.get_checked_object(key, max_bytes=MAX_PRIVATE_OBJECT_BYTES)
        return None if response is None else SavedObject(response[0], response[1].etag)
    return read_private(store, key)


def read_fixed_private(
    store: ObjectStore, key: str, *, sha256: str, single_attempt: bool = False
) -> SavedObject | None:
    """Read content-addressed JSON; mutable markers must use read_private instead."""
    if isinstance(store, VerifiedObjectMetadataReader):
        response = (
            store.get_verified_object(
                key, sha256=sha256, max_bytes=MAX_PRIVATE_OBJECT_BYTES, single_attempt=True
            )
            if single_attempt and isinstance(store, Boto3R2Store)
            else store.get_verified_object(key, sha256=sha256, max_bytes=MAX_PRIVATE_OBJECT_BYTES)
        )
        saved = SavedObject(response[0], response[1].etag) if response is not None else None
    else:
        saved = read_private(store, key)
    if saved is not None and hashlib.sha256(saved.payload).hexdigest() != sha256:
        raise LakePublishError("fixed private JSON failed integrity")
    return saved


def put_private(
    store: ObjectStore,
    key: str,
    payload: bytes,
    *,
    previous_etag: str | None,
    max_bytes: int = MAX_PRIVATE_OBJECT_BYTES,
    single_attempt: bool = False,
    verify_by_readback: bool = False,
) -> SavedObject:
    """For create-only Boto3 writes, one exact GET may prove both metadata and bytes."""
    if verify_by_readback and (not isinstance(store, Boto3R2Store) or previous_etag is not None):
        raise ValueError("exact write readback requires a create-only Boto3 object")
    if not 0 < len(payload) <= max_bytes:
        raise ValueError("invalid private JSON payload size")
    digest = hashlib.sha256(payload).hexdigest()
    write_failure: LakePublishError | None = None
    result = None
    with tempfile.TemporaryDirectory(prefix="baibai-private-json-") as temporary:
        path = Path(temporary) / "payload.json"
        path.write_bytes(payload)
        path.chmod(0o600)
        put = store.put_file
        if isinstance(store, Boto3R2Store):
            if verify_by_readback:
                put = partial(
                    store.put_file, single_attempt=single_attempt, defer_head_to_readback=True
                )
            elif single_attempt:
                put = partial(store.put_file, single_attempt=True)
        try:
            result = put(
                key,
                path,
                sha256=digest,
                content_md5=base64.b64encode(
                    hashlib.md5(payload, usedforsecurity=False).digest()
                ).decode(),
                content_type="application/json",
                if_match=previous_etag,
                if_none_match=previous_etag is None,
            )
        except LakePublishError as error:
            if not verify_by_readback:
                raise
            write_failure = error
    if verify_by_readback:
        assert isinstance(store, Boto3R2Store)
        # A lost acknowledgment or identical conditional winner can be resolved only
        # by the same bounded GET. A failure of this GET is not a reason to retry it.
        received = store.get_verified_object(
            key, sha256=digest, max_bytes=max_bytes, single_attempt=single_attempt
        )
        if received is None or received[0] != payload:
            if write_failure is not None:
                raise write_failure
            raise LakePublishError("private JSON write readback mismatch")
        return SavedObject(received[0], received[1].etag)
    if (
        result is None
        or not result.etag
        or result.size != len(payload)
        or result.metadata.get("sha256") != digest
    ):
        raise LakePublishError("private JSON write receipt mismatch")
    return SavedObject(payload, result.etag)
