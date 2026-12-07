"""Unfiltered full-day J-Quants receipt persistence, independent of L2.

Financial summaries, daily bars, master snapshots, margin sources and short-sale
reports share this unfiltered explicit-date persistence boundary. Acquisition and
projection rules stay with each source. Interval calendars use another storage contract.
"""

from __future__ import annotations

import base64
import gzip
import json
import sqlite3
import zlib
from collections import deque
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from itertools import groupby
from pathlib import Path
from typing import Any, ClassVar, Literal, Protocol, Self

from baibai_engine.data_collection.providers.jquants.contracts import (
    JQuantsAcquisitionError,
    JQuantsPage,
    JQuantsRequest,
    RetainedRequest,
    complete_request,
    complete_request_with_records,
    page_envelope,
)
from baibai_engine.data_collection.providers.jquants.native_objects import (
    _digest,
    _json,
    _put,
    _read,
)
from baibai_engine.storage.objects.r2 import (
    LakePublishError,
    ObjectMetadataReader,
    ObjectStore,
    VerifiedObjectReader,
)


@dataclass(frozen=True, slots=True)
class FullDayContract:
    source: Literal[
        "financial_summaries",
        "daily_bars",
        "master",
        "margin_alerts",
        "short_sale_reports",
        "margin_interest",
    ]
    prefix: str
    format: str
    query_date_format: str = "%Y%m%d"
    query_date_key: Literal["date", "disc_date"] = "date"
    response_day_key: str | None = None

    @property
    def head_key(self) -> str:
        return self.prefix + "head.json"


def _day(request: JQuantsRequest, contract: FullDayContract) -> str:
    if request.source != contract.source or set(request.params) != {contract.query_date_key}:
        raise ValueError("full-day native L1 requires an unfiltered explicit source day")
    return date.fromisoformat(request.params[contract.query_date_key]).isoformat()


def _declares_other_day(value: object, requested: str) -> bool:
    # A daily-bar session can also be the exact ISO midnight read by its row adapter.
    # Missing or ambiguous dates are still row-level concerns.
    if not isinstance(value, str) or value == requested:
        return False
    day = value.removesuffix("T00:00:00")
    if len(day) != 10 or day == requested:
        return False
    try:
        return date.fromisoformat(day).isoformat() == day
    except ValueError:
        return False


def full_day_content_facts(request: JQuantsRequest, contract: FullDayContract) -> tuple[str, int]:
    """Check the declared scope and derive a digest and count from the same rows.

    Row reordering is conservatively a change. Page boundaries without extra
    envelope fields do not change content; non-pagination envelope fields remain.
    Exact page bytes, queries and timestamps are retained for changed requests.
    """
    rows: list[dict[str, Any]] = []
    extras = []
    for page in request.pages:
        payload = page_envelope(page)
        rows.extend(payload["data"])
        extra = {
            key: value for key, value in payload.items() if key not in {"data", "pagination_key"}
        }
        if extra:
            extras.append(extra)
    day = _day(request, contract)
    if (key := contract.response_day_key) is not None and any(
        _declares_other_day(row.get(key), day) for row in rows
    ):
        raise JQuantsAcquisitionError("J-Quants response declares a date outside the requested day")
    return _digest(_json([contract.format, day, rows, extras])), len(rows)


@dataclass(frozen=True, slots=True)
class FullDayAttempt:
    source: ClassVar[
        Literal[
            "financial_summaries",
            "daily_bars",
            "master",
            "margin_alerts",
            "short_sale_reports",
            "margin_interest",
        ]
    ]

    request_id: str
    day: date
    attempted_at: datetime | None
    pages: tuple[JQuantsPage, ...]
    failure: str | None = None

    def __post_init__(self) -> None:
        if not self.request_id:
            raise ValueError("attempt identity is required")
        if self.attempted_at is None:
            if not self.pages:
                raise ValueError("an attempt without pages requires its actual attempt time")
        elif self.attempted_at.utcoffset() is None:
            raise ValueError("attempt time must be timezone-aware")
        for page in self.pages:
            if page.source != self.source:
                raise ValueError("unexpected source in full-day attempt")

    @property
    def order_time(self) -> datetime:
        """Use real page receipt time; a migrated start time may be unknown."""
        if self.pages:
            return self.pages[-1].received_at
        if self.attempted_at is None:
            raise ValueError("attempt time is unavailable")
        return self.attempted_at

    def complete(self) -> JQuantsRequest:
        return complete_request(self.pages)

    def value(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "day": self.day.isoformat(),
            "attempted_at": self.attempted_at.isoformat() if self.attempted_at else None,
            "failure": self.failure,
            "pages": [
                {
                    "query": dict(page.query),
                    "received_at": page.received_at.isoformat(),
                    "body": base64.b64encode(page.body).decode(),
                }
                for page in self.pages
            ],
        }

    @classmethod
    def from_value(cls, value: dict[str, Any]) -> Self:
        return cls(
            value["request_id"],
            date.fromisoformat(value["day"]),
            datetime.fromisoformat(value["attempted_at"])
            if value["attempted_at"] is not None
            else None,
            tuple(
                JQuantsPage(
                    cls.source,
                    item["query"],
                    datetime.fromisoformat(item["received_at"]),
                    base64.b64decode(item["body"], validate=True),
                )
                for item in value["pages"]
            ),
            value["failure"],
        )


def require_visible_full_day_scopes(
    scopes: Iterable[Mapping[str, object]], evaluated_at: datetime
) -> None:
    """Require selected head metadata to be known by the cutoff, not the native rows it names."""
    if evaluated_at.utcoffset() is None:
        raise ValueError("evaluation time requires a timezone")
    for scope in scopes:
        for field in ("confirmed_at", "last_attempt_at", "changed_at"):
            value = scope.get(field)
            if value is None:
                continue
            if not isinstance(value, str):
                raise ValueError(f"J-Quants {field} must be a timestamp")
            stamp = datetime.fromisoformat(value)
            if stamp.utcoffset() is None:
                raise ValueError(f"J-Quants {field} requires a timezone")
            if stamp > evaluated_at:
                raise ValueError(
                    f"J-Quants {field}: confirmation state is later than the evaluation clock"
                )


@dataclass(frozen=True, slots=True)
class FixedFullDayL1:
    """Exact head bytes also fix confirmation and unresolved failure state."""

    contract: ClassVar[FullDayContract]
    attempt_type: ClassVar[type[FullDayAttempt]]

    payload: bytes
    etag: str

    @property
    def content_id(self) -> str:
        return _digest(self.payload)

    def value(self) -> dict[str, Any]:
        value = json.loads(self.payload)
        if not isinstance(value, dict):
            raise ValueError("full-day L1 head must be an object")
        if value["format"] != self.contract.format:
            raise ValueError("unsupported full-day L1 format")
        if value.get("pending") is not None:
            raise LakePublishError("legacy pending full-day L1 commit requires explicit recovery")
        return value

    def plan(
        self, *, start: date | None, end: date, revision_overlap_days: int
    ) -> tuple[date, ...]:
        if (start is not None and start > end) or revision_overlap_days < 0:
            raise ValueError("invalid full-day acquisition interval")
        value = self.value()
        scopes = value["scopes"]
        recent = end - timedelta(days=revision_overlap_days)
        if start is None:
            start = min(recent, min((date.fromisoformat(day) for day in scopes), default=recent))
        return tuple(
            day
            for offset in range((end - start).days + 1)
            if (day := start + timedelta(days=offset)) >= recent
            or not (scope := scopes.get(day.isoformat()))
            or not scope.get("adopted")
            or scope.get("failure")
            or scope.get("held")
        )

    def requests(self, store: ObjectStore, *, days: Sequence[date]) -> Iterator[RetainedRequest]:
        """Read current adopted originals and relevant failures from this fixed head."""
        value = self.value()
        return read_full_day_requests(
            store,
            scopes=value["scopes"],
            receipts=value["receipts"],
            days=days,
            contract=self.contract,
            attempt_type=self.attempt_type,
        )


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


def full_day_request_packs(
    scope: Mapping[str, Any], receipts: Mapping[str, Any]
) -> Iterator[tuple[str, str]]:
    """Content-addressed packs actually read for one day; held evidence has no body."""
    for field in ("adopted", "failure"):
        if identity := scope.get(field):
            yield identity, receipts[identity]["pack"]


type ReadFixedPack = Callable[[str], bytes]


def _verified_pack(
    store: ObjectStore, contract: FullDayContract, digest: str, *, max_bytes: int | None = None
) -> bytes:
    key = contract.prefix + "packs/" + digest + ".json.gz"
    if max_bytes is not None and isinstance(store, VerifiedObjectReader):
        payload = store.get_verified_bytes(key, sha256=digest, max_bytes=max_bytes)
    else:
        payload = _read_fixed_pack(store, key)
    if payload is None or (max_bytes is not None and len(payload) > max_bytes):
        raise LakePublishError("fixed full-day L1 pack is unavailable")
    if _digest(payload) != digest:
        raise LakePublishError("fixed full-day L1 pack is unavailable")
    return payload


@contextmanager
def prefetch_fixed_packs(
    store: ObjectStore,
    contract: FullDayContract,
    *,
    digests: Sequence[str],
    width: int,
    max_bytes: int,
) -> Iterator[ReadFixedPack]:
    """Overlap verified GETs with decoding, in fixed order and within this execution."""
    # A pack that straddles two consecutive batches needs only one verified body.
    order = (digest for digest, _ in groupby(digests))
    pending: deque[tuple[str, Future[bytes]]] = deque()
    last: tuple[str, bytes] | None = None
    pool = ThreadPoolExecutor(max_workers=width)
    try:

        def read(digest: str) -> bytes:
            nonlocal last
            if last is not None and digest == last[0]:
                return last[1]
            # Refill only after the caller has successfully consumed the previous pack.
            # A refused/corrupt pack cannot schedule work beyond its existing lookahead.
            while len(pending) < width and (next_digest := next(order, None)) is not None:
                future = pool.submit(
                    _verified_pack, store, contract, next_digest, max_bytes=max_bytes
                )
                pending.append((next_digest, future))
            if not pending or pending[0][0] != digest:
                raise ValueError("fixed full-day pack read order differs from plan")
            _, future = pending.popleft()
            payload = future.result()
            last = digest, payload
            return payload

        yield read
        if pending or next(order, None) is not None:
            raise ValueError("fixed full-day pack read plan was not consumed")
    finally:
        pool.shutdown(wait=True, cancel_futures=True)


type VerifiedDayRows = Callable[[str, JQuantsRequest, list[dict[str, Any]]], None]


def read_full_day_requests(
    store: ObjectStore,
    *,
    scopes: dict[str, Any],
    receipts: dict[str, Any],
    days: Sequence[date],
    contract: FullDayContract,
    attempt_type: type[FullDayAttempt],
    consume: VerifiedDayRows | None = None,
    read_pack: ReadFixedPack | None = None,
    accept: Callable[[FullDayAttempt], bool] | None = None,
) -> Iterator[RetainedRequest]:
    """Read digest-verified packs using an explicitly fixed head or saved input selection."""
    by_pack: dict[str, set[str]] = {}
    for day in days:
        for identity, digest in full_day_request_packs(scopes.get(day.isoformat(), {}), receipts):
            by_pack.setdefault(digest, set()).add(identity)
    for digest, identities in by_pack.items():
        payload = (
            read_pack(digest) if read_pack is not None else _verified_pack(store, contract, digest)
        )
        values = json.loads(gzip.decompress(payload))
        found: set[str] = set()
        for raw in values:
            identity = raw["request_id"]
            if identity not in identities:
                continue
            if _digest(_json(raw)) != receipts[identity]["fingerprint"]:
                raise LakePublishError("full-day receipt differs from its fixed head")
            found.add(identity)
            item = attempt_type.from_value(raw)
            records = None
            scope = scopes.get(item.day.isoformat(), {})
            try:
                # Never buffer every decoded page across a large or disputed request.
                if (
                    consume is not None
                    and scope.get("adopted") == identity
                    and not (scope.get("failure") or scope.get("held"))
                    and sum(len(page.body) for page in item.pages) <= 4 * 1024**2
                ):
                    request, records = complete_request_with_records(item.pages)
                else:
                    request = complete_request(item.pages)
            except JQuantsAcquisitionError:
                request = None
            # A complete cursor chain does not make a recorded failed attempt selectable.
            if scope.get("failure") == identity or (accept is not None and not accept(item)):
                request = None
            if records is not None and request is not None and consume is not None:
                consume(identity, request, records)
                del records
            yield RetainedRequest(
                identity,
                request,
                None if request else item.failure or "incomplete request",
                {contract.query_date_key: item.day.isoformat()},
                max((page.received_at for page in item.pages), default=item.order_time),
            )
        if found != identities:
            raise LakePublishError("full-day pack lacks a fixed receipt")
    for day in days:
        scope = scopes.get(day.isoformat(), {})
        if identity := scope.get("held"):
            yield RetainedRequest(
                identity,
                None,
                "ambiguous receipt order",
                {contract.query_date_key: day.isoformat()},
                datetime.fromisoformat(scope["last_attempt_at"]),
            )


class FullDayObjectStore(ObjectStore, Protocol):
    def iter_objects(self, prefix: str) -> Iterator[tuple[str, int]]: ...


def verify_migrated_full_day_receipts(
    connection: sqlite3.Connection,
    request_ids: Sequence[str],
    fingerprints: Mapping[str, str],
    *,
    attempt_type: type[FullDayAttempt],
    query_date_key: Literal["date", "disc_date"] = "date",
) -> set[str]:
    """Skip a legacy request only when the finite cutover retained these exact pages."""
    source = attempt_type.source
    migrated = set()
    for identity in request_ids:
        rows = connection.execute(
            "SELECT page_index,source,query_json,received_at_utc,body_gzip "
            "FROM jquants_source_pages WHERE request_id=? ORDER BY page_index",
            (identity,),
        ).fetchall()
        if not any(row[1] == source for row in rows):
            continue
        if any(index != row[0] or row[1] != source for index, row in enumerate(rows)):
            raise ValueError(f"legacy {source} has missing pages or mixed source identity")
        try:
            pages = tuple(
                JQuantsPage(
                    source,
                    json.loads(query),
                    datetime.fromisoformat(received),
                    gzip.decompress(body),
                )
                for _index, _source, query, received, body in rows
            )
        except (OSError, EOFError, zlib.error) as error:
            raise ValueError(f"legacy {source} page cannot be decoded") from error
        query = dict(pages[0].query)
        if set(query) != {query_date_key}:
            raise ValueError(f"legacy {source} does not have an unfiltered explicit date")
        attempt = attempt_type(identity, date.fromisoformat(query[query_date_key]), None, pages)
        if fingerprints.get(identity) != _digest(_json(attempt.value())):
            raise ValueError(f"legacy {source} is absent from or differs from the native cutover")
        migrated.add(identity)
    return migrated


class FullDayL1[Attempt: FullDayAttempt, Fixed: FixedFullDayL1]:
    def __init__(
        self,
        store: FullDayObjectStore,
        directory: Path,
        *,
        contract: FullDayContract,
        attempt_type: type[Attempt],
        fixed_type: type[Fixed],
        max_pack_bytes: Callable[[], int],
    ) -> None:
        self.store, self.directory = store, directory
        self.contract, self.attempt_type, self.fixed_type = contract, attempt_type, fixed_type
        self.max_pack_bytes = max_pack_bytes
        directory.mkdir(parents=True, exist_ok=True)

    def initialize(self) -> Fixed:
        """Explicit empty initialization, never an implicit missing-head fallback."""
        if next(self.store.iter_objects(self.contract.prefix), None) is not None:
            raise ValueError("full-day L1 prefix is not empty; restore its head instead")
        _put(
            self.store,
            self.contract.head_key,
            _json({"format": self.contract.format, "scopes": {}, "receipts": {}, "pending": None}),
            self.directory,
            etag=None,
        )
        return self.fixed()

    def fixed(self) -> Fixed:
        saved = _read(self.store, self.contract.head_key)
        if saved is None:
            raise LakePublishError("full-day L1 is not initialized; explicit cutover is required")
        fixed = self.fixed_type(*saved)
        fixed.value()
        return fixed

    def resume(self) -> Fixed:
        """Confirm the last durable head; never require an earlier runner's local files."""
        return self.fixed()

    def commit(self, attempts: Sequence[Attempt]) -> dict[str, list[str]]:
        fixed = self.resume()
        value = fixed.value()
        report: dict[str, list[str]] = {
            key: [] for key in ("changed", "equal", "failed", "held", "retried")
        }
        packed: list[dict[str, Any]] = []
        adopted_attempts: dict[str, Attempt] = {}
        for item in attempts:
            raw = item.value()
            identity, day = item.request_id, item.day.isoformat()
            fingerprint = _digest(_json(raw))
            scope = value["scopes"].get(day, {})
            prior = value["receipts"].get(identity)
            if prior is None and scope.get("confirmation_id") == identity:
                prior = {"fingerprint": scope["confirmation_fingerprint"]}
            if prior is not None:
                if prior["fingerprint"] != fingerprint:
                    raise ValueError("full-day request identity conflicts")
                report["retried"].append(identity)
                continue
            try:
                request = item.complete()
                if _day(request, self.contract) != day:
                    raise ValueError("full-day request differs from its attempted day")
                content_id, raw_count = full_day_content_facts(request, self.contract)
            except JQuantsAcquisitionError:
                request = None
                content_id, raw_count = None, 0
            stamp = item.order_time
            previous_at = scope.get("last_attempt_at")
            held = previous_at is not None and stamp <= datetime.fromisoformat(previous_at)
            equal = request is not None and content_id == scope.get("content_id")
            if equal and not held:
                equal = self._reuse_adopted(
                    item, scope, value["receipts"], adopted_attempts.get(scope["adopted"])
                )
            if held:
                kind = "held"
            elif request is None:
                kind = "failed"
            elif equal:
                kind = "equal"
            else:
                kind = "changed"
            report[kind].append(identity)
            # Keep compact identities even for older equal confirmations, so
            # replaying a saved acquisition directory never stores equal bodies.
            value["receipts"][identity] = {"fingerprint": fingerprint}
            if kind != "equal":
                packed.append(raw)
                value["receipts"][identity]["pack"] = ""
            if held:
                if stamp == datetime.fromisoformat(previous_at):
                    value["scopes"][day] = {**scope, "held": identity}
                continue
            scope = {**scope, "last_attempt_at": stamp.isoformat()}
            if request is None:
                scope["failure"] = identity
            else:
                scope.update(
                    {
                        "adopted": scope["adopted"] if equal else identity,
                        "content_id": content_id,
                        "confirmed_at": stamp.isoformat(),
                        "confirmation_id": identity,
                        "confirmation_fingerprint": fingerprint,
                        "failure": None,
                        "held": None,
                    }
                )
                if self.contract.source == "margin_interest":
                    # Raw envelope count is needed for weekly/daily empty fulfillment.
                    # Existing source head formats and their empty rules stay unchanged.
                    scope["record_count"] = raw_count
                if not equal:
                    adopted_attempts[identity] = item
                    scope["changed_at"] = stamp.isoformat()
            value["scopes"][day] = scope
        packs = self._packs(packed, value)
        if value == fixed.value():
            return report
        # Accepted state is the single head CAS. Every referenced immutable pack
        # must already be durable. Failure before the CAS leaves only unreferenced
        # packs, never a public head requiring a lost runner's work directory.
        for digest in packs:
            path = self.directory / (digest + ".object")
            _put(
                self.store,
                self.contract.prefix + "packs/" + digest + ".json.gz",
                path.read_bytes(),
                self.directory,
                etag=None,
            )
        _put(self.store, self.contract.head_key, _json(value), self.directory, etag=fixed.etag)
        return report

    def _reuse_adopted(
        self,
        item: Attempt,
        scope: dict[str, Any],
        receipts: dict[str, Any],
        pending: Attempt | None,
    ) -> bool:
        return True

    def _packs(self, rows: list[dict[str, Any]], head: dict[str, Any]) -> list[str]:
        packs: list[str] = []
        batch: list[dict[str, Any]] = []
        size = 2

        def flush() -> None:
            if not batch:
                return
            body = gzip.compress(_json(batch), mtime=0)
            digest = _digest(body)
            (self.directory / (digest + ".object")).write_bytes(body)
            packs.append(digest)
            for row in batch:
                head["receipts"][row["request_id"]]["pack"] = digest

        for row in rows:
            count = len(_json(row)) + 1
            if count + 2 > self.max_pack_bytes():
                raise ValueError(
                    "single full-day request exceeds pack limit; retained work needs review"
                )
            if size + count > self.max_pack_bytes():
                flush()
                batch, size = [], 2
            batch.append(row)
            size += count
        flush()
        return packs
