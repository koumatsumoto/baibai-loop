"""Share immutable monthly full-day input metadata without copying source bodies."""

from __future__ import annotations

import base64
import hashlib
import json
import tempfile
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, JsonValue, model_validator

from baibai_engine.data_collection.providers.jquants.native_objects import read_local_fixed_bytes
from baibai_engine.machine_analysis.generation.contracts import Digest
from baibai_engine.primitives.json import canonical_json
from baibai_engine.storage.objects.r2 import (
    Boto3R2Store,
    LakePublishError,
    ObjectMetadataReader,
    ObjectStore,
    RemoteObject,
    VerifiedObjectReader,
    ordered_object_heads,
)


class EmptyFullDayInput(ValueError):
    """An initialized full-day selection has no retained dates."""


@dataclass(slots=True)
class _VerifiedReads:
    store: ObjectStore
    retained: set[str] = field(default_factory=set)
    bodies: dict[str, bytes] = field(default_factory=dict)
    size: int = 0

    def can_hold(self, key: str, size: int) -> bool:
        return (
            key not in self.bodies
            and len(self.bodies) < _MAX_KEYS
            and self.size + size <= _MAX_BYTES
        )

    def remember(self, key: str, body: bytes) -> None:
        if self.can_hold(key, len(body)):
            self.bodies[key] = body
            self.size += len(body)


_ACTIVE: ContextVar[_VerifiedReads | None] = ContextVar("fixed_full_day_reads", default=None)
_MAX_KEYS = 2048
_MAX_BYTES = 8 * 1024 * 1024


@contextmanager
def share_full_day_input_reads(store: ObjectStore) -> Iterator[None]:
    """Reuse only this pass's immutable confirmations, never a source head or pointer.

    A successful metadata check can satisfy another retain, but cannot substitute
    for the first verified body read. Cold readers always start without either.
    """
    token = _ACTIVE.set(_VerifiedReads(store))
    try:
        yield
    finally:
        _ACTIVE.reset(token)


def _active(store: ObjectStore) -> _VerifiedReads | None:
    cache = _ACTIVE.get()
    return cache if cache is not None and cache.store is store else None


@dataclass(frozen=True, slots=True)
class FullDayInputContract:
    prefix: str
    input_format: str
    selection_format: str
    month_format: str
    receipt_fields: tuple[str, ...] = ("adopted", "failure", "held")


class _Selection(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    format: str
    start: date
    end: date
    months: dict[str, Digest]

    @model_validator(mode="after")
    def bounded_months(self) -> _Selection:
        if self.start > self.end:
            raise ValueError("invalid fixed full-day selection interval")
        for month in self.months:
            first = date.fromisoformat(month + "-01")
            if first.strftime("%Y-%m") != month or not (
                self.start.strftime("%Y-%m") <= month <= self.end.strftime("%Y-%m")
            ):
                raise ValueError("full-day month is outside its selection")
        return self


def _key(kind: str, digest: str, contract: FullDayInputContract) -> str:
    # Validate saved locators before composing a key; never accept caller paths.
    if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
        raise ValueError("invalid fixed full-day object digest")
    return contract.prefix + kind + "/" + digest + ".json"


def _read(
    store: ObjectStore | Path, key: str, digest: str, *, after_put: bool = False
) -> dict[str, Any]:
    payload: bytes | None
    if isinstance(store, Path):
        payload = read_local_fixed_bytes(store, key, digest)
    else:
        cache = _active(store)
        payload = cache.bodies.get(key) if cache is not None and not after_put else None
        if payload is None:
            if isinstance(store, ObjectMetadataReader):
                response = store.get_bytes_with_metadata(key)
                if response is None:
                    raise LakePublishError("fixed full-day input object is unavailable")
                payload = response[0]
            else:
                if store.head(key) is None:
                    raise LakePublishError("fixed full-day input object is unavailable")
                payload = store.get_bytes(key)
            if hashlib.sha256(payload).hexdigest() != digest:
                raise LakePublishError("fixed full-day input object failed integrity")
            if cache is not None:
                cache.remember(key, payload)
    value = json.loads(payload)
    if not isinstance(value, dict):
        raise ValueError("fixed full-day input object must be an object")
    return value


@dataclass(frozen=True, slots=True)
class _RetentionObject:
    key: str
    digest: str
    payload: bytes


def _prepare_object(
    kind: str, value: dict[str, Any], contract: FullDayInputContract
) -> _RetentionObject:
    payload = canonical_json(value).encode()
    digest = hashlib.sha256(payload).hexdigest()
    return _RetentionObject(_key(kind, digest, contract), digest, payload)


def _retain(
    store: ObjectStore,
    item: _RetentionObject,
    directory: Path,
    *,
    immediate_full_replay: bool,
    checked_head: tuple[RemoteObject | None] | None = None,
) -> str:
    key, digest, payload = item.key, item.digest, item.payload
    cache = _active(store)
    if cache is not None and key in cache.retained:
        return digest
    # Only callers which will read every selected block immediately opt in.
    # Without room to carry its checked body the GET would be paid for twice.
    if (
        immediate_full_replay
        and cache is not None
        and cache.can_hold(key, len(payload))
        and isinstance(store, VerifiedObjectReader)
    ):
        # This verifies the expected SHA in both the headers and the bounded body.
        body = store.get_verified_bytes(key, sha256=digest, max_bytes=len(payload))
        if body is not None:
            cache.remember(key, body)
        present = body is not None
    else:
        meta = store.head(key) if checked_head is None else checked_head[0]
        if meta is not None and (
            meta.size != len(payload) or meta.metadata.get("sha256") != digest
        ):
            raise LakePublishError("fixed full-day input object identity conflicts")
        present = meta is not None
    if not present:
        _write(store, key, digest, payload, directory)
    if cache is not None and len(cache.retained) < _MAX_KEYS:
        cache.retained.add(key)
    return digest


def _write(store: ObjectStore, key: str, digest: str, payload: bytes, directory: Path) -> None:
    path = directory / (digest + ".json")
    path.write_bytes(payload)
    try:
        store.put_file(
            key,
            path,
            sha256=digest,
            content_md5=base64.b64encode(
                hashlib.md5(payload, usedforsecurity=False).digest()
            ).decode(),
            content_type="application/json",
            if_none_match=True,
        )
    except LakePublishError:
        # A concurrent identical write or a lost acknowledgement is successful
        # only after the exact immutable bytes are confirmed. Never mint a new ID.
        if store.head(key) is None:
            raise
    _read(store, key, digest, after_put=True)


def retain_full_day_input(
    store: ObjectStore,
    selected: dict[str, Any],
    *,
    contract: FullDayInputContract,
    immediate_full_replay: bool = False,
    replay_selection_sha256: str | None = None,
) -> dict[str, JsonValue]:
    """月別metadataを共有し、日々の全履歴複写を避ける。

    保存判断の再計算に使うためruns cacheとは別寿命で保持し、自動失効させない。
    """
    scopes, receipts = selected["scopes"], selected["receipts"]
    days = sorted(scopes)
    if not days:
        raise ValueError("full-day input selection requires its date interval")
    months: dict[str, dict[str, Any]] = {}
    for day in days:
        if not (scope := scopes[day]):
            continue  # The root's closed interval fixes missing days explicitly.
        month = day[:7]
        block = months.setdefault(
            month,
            {"format": contract.month_format, "month": month, "scopes": {}, "receipts": {}},
        )
        block["scopes"][day] = scope
        for name in contract.receipt_fields:
            if identity := scope.get(name):
                block["receipts"][identity] = receipts[identity]

    # Keep monthly serialization incremental. A matching prior selection will
    # be fully read to prove reuse or to rebuild; an overlapping but changed
    # selection need not replay all its months.
    def root_value(identities: dict[str, str]) -> dict[str, Any]:
        return _Selection(
            format=contract.selection_format, start=days[0], end=days[-1], months=identities
        ).model_dump(mode="json")

    if replay_selection_sha256 is not None and not immediate_full_replay:
        planned = root_value(
            {
                month: hashlib.sha256(canonical_json(block).encode()).hexdigest()
                for month, block in months.items()
            }
        )
        immediate_full_replay = (
            hashlib.sha256(canonical_json(planned).encode()).hexdigest() == replay_selection_sha256
        )
    with tempfile.TemporaryDirectory(prefix=".full-day-input-") as temporary:
        directory = Path(temporary)
        prepared = (
            (month, _prepare_object("months", block, contract)) for month, block in months.items()
        )
        if _active(store) is None and isinstance(store, Boto3R2Store) and store.allows_read_ahead:
            # With no shared-body replay, only the ordinary HEAD path is needed.
            # The bounded queue carries the same prepared bytes; PUT/readback and
            # the root remain ordered on the caller after each verified month.
            with ordered_object_heads(store, prepared, key=lambda item: item[1].key) as heads:
                identities = {
                    month: _retain(
                        store,
                        item,
                        directory,
                        immediate_full_replay=immediate_full_replay,
                        checked_head=(meta,),
                    )
                    for (month, item), meta in heads
                }
        else:
            identities = {
                month: _retain(store, item, directory, immediate_full_replay=immediate_full_replay)
                for month, item in prepared
            }
        digest = _retain(
            store,
            _prepare_object("selections", root_value(identities), contract),
            directory,
            immediate_full_replay=immediate_full_replay,
        )
    return {
        "format": contract.input_format,
        "head_sha256": selected["head_sha256"],
        "as_of": selected["as_of"],
        "selection_sha256": digest,
        "summary": selected["summary"],
    }


def _bounded_input(
    scopes: dict[str, Any],
    receipts: dict[str, Any],
    days: Sequence[date],
    contract: FullDayInputContract,
) -> dict[str, Any]:
    selected = {day.isoformat(): scopes[day.isoformat()] for day in days}
    wanted = {
        identity
        for scope in selected.values()
        for field in contract.receipt_fields
        if (identity := scope.get(field))
    }
    return {"scopes": selected, "receipts": {identity: receipts[identity] for identity in wanted}}


def read_full_day_input(
    store: ObjectStore | Path,
    descriptor: dict[str, JsonValue],
    *,
    days: Sequence[date] | None,
    contract: FullDayInputContract,
) -> dict[str, Any]:
    """Resolve a compact fixed selection without reading latest heads or Runs.

    Read only requested months, or the entire compact interval when days is
    None. Receipt statuses still come from the original packs.
    """
    if descriptor.get("format") != contract.input_format:
        raise ValueError("unsupported fixed full-day input format")
    digest = descriptor.get("selection_sha256")
    if not isinstance(digest, str):
        raise ValueError("fixed full-day input requires its selection digest")
    root = _Selection.model_validate(_read(store, _key("selections", digest, contract), digest))
    if root.format != contract.selection_format:
        raise ValueError("unsupported fixed selection format")
    if days is None:
        days = tuple(
            root.start + timedelta(days=i) for i in range((root.end - root.start).days + 1)
        )
    elif any(not root.start <= day <= root.end for day in days):
        raise ValueError("requested interval is outside the saved full-day selection")
    scopes: dict[str, Any] = {day.isoformat(): {} for day in days}
    receipts: dict[str, Any] = {}
    for month in sorted({day.strftime("%Y-%m") for day in days} & root.months.keys()):
        digest = root.months[month]
        block = _read(store, _key("months", digest, contract), digest)
        if block.get("format") != contract.month_format or block.get("month") != month:
            raise ValueError("fixed full-day month differs from its selection")
        for day, scope in block["scopes"].items():
            if day[:7] != month or not root.start <= date.fromisoformat(day) <= root.end:
                raise ValueError("fixed full-day day is outside its selection")
            if day in scopes:
                scopes[day] = scope
        receipts.update(block["receipts"])
    return _bounded_input(scopes, receipts, days, contract)
