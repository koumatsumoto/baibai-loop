"""Publish one market's reviewed valuations. The serving object is a derivative, never a ledger."""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from contextlib import ExitStack
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal, Protocol, TypedDict

from baibai_engine.opportunities.model import ReviewedOpportunity
from baibai_engine.opportunities.store import read_current, save_reviewed
from baibai_engine.primitives.json import encode_json
from baibai_engine.storage.objects.json import SavedObject, put_private, read_private
from baibai_engine.storage.objects.r2 import (
    Boto3R2Store,
    CheckedObjectMetadataReader,
    LakeCASConflict,
    LakePublishError,
    ObjectStore,
)

type Market = Literal["JP", "US"]

# Bound both the generated object and the checked read before it is replaced.
_MAX_BYTES = 64 * 1024 * 1024


class ServingStore(ObjectStore, CheckedObjectMetadataReader, Protocol): ...


class MarketView(TypedDict):
    schema_version: Literal[1]
    market: Market
    status: Literal["ready", "empty"]
    items: list[dict[str, object]]
    generation: str
    published_at: str


def _version(content: dict[str, object]) -> str:
    return sha256(encode_json(content).encode()).hexdigest()


def project_current(path: Path, market: Market, *, published_at: datetime) -> MarketView:
    """Only reviewed public views enter the projection. A missing source is not empty."""
    return _project(read_current(path, market), market, published_at=published_at)


def _project(
    records: tuple[ReviewedOpportunity, ...], market: Market, *, published_at: datetime
) -> MarketView:
    if market not in ("JP", "US") or published_at.utcoffset() is None:
        raise ValueError("a supported market and an aware publication time are required")
    items = [record.public_view() for record in records]
    status: Literal["ready", "empty"] = "ready" if items else "empty"
    generation = _version({"schema_version": 1, "market": market, "status": status, "items": items})
    return {
        "schema_version": 1,
        "market": market,
        "status": status,
        "items": items,
        "generation": generation,
        "published_at": published_at.astimezone(UTC).isoformat(),
    }


def publish_current(
    path: Path,
    market: Market,
    *,
    serving: ServingStore,
    expected_version: str,
    published_at: datetime,
) -> str:
    """CAS a local projection into a supplied store (used for isolated integration tests)."""
    view = project_current(path, market, published_at=published_at)
    key = _serving_key(market)
    before = read_private(serving, key, max_bytes=_MAX_BYTES)
    actual = _serving_version(before, market)
    if expected_version != actual and actual != view["generation"]:
        raise LakeCASConflict("opportunity serving generation changed")
    return _publish_view(view, serving, before, actual)


def _serving_key(market: Market) -> str:
    return f"opportunities/{market.lower()}.json"


def _source_key(market: Market) -> str:
    return f"opportunities/current/{market.lower()}.json"


def _serving_version(before: SavedObject | None, market: Market) -> str:
    if before is None:
        return "absent"
    stored = json.loads(before.payload)
    if not isinstance(stored, dict) or stored.get("market") != market:
        raise LakePublishError("invalid opportunity serving object")
    generation, stamp = stored.pop("generation", None), stored.pop("published_at", None)
    if (
        not isinstance(stamp, str)
        or datetime.fromisoformat(stamp).utcoffset() is None
        or generation != _version(stored)
    ):
        raise LakePublishError("invalid opportunity serving generation")
    return str(generation)


def _write(store: ServingStore, key: str, payload: bytes, before: SavedObject | None) -> None:
    put_private(
        store, key, payload, previous_etag=before.etag if before else None, max_bytes=_MAX_BYTES
    )
    after = read_private(store, key, max_bytes=_MAX_BYTES)
    if after is None or after.payload != payload:
        raise LakePublishError("opportunity publication readback differs")


def _publish_view(
    view: MarketView, serving: ServingStore, before: SavedObject | None, actual: str
) -> str:
    generation = view["generation"]
    if actual != generation:
        _write(serving, _serving_key(view["market"]), encode_json(view).encode(), before)
    return generation


def _records(saved: SavedObject, market: Market) -> tuple[ReviewedOpportunity, ...]:
    obj = json.loads(saved.payload)
    if (
        not isinstance(obj, dict)
        or obj.get("schema_version") != 1
        or obj.get("market") != market
        or not isinstance(rows := obj.get("records"), list)
        or not rows
    ):
        raise LakePublishError("invalid reviewed opportunity source")
    records = tuple(ReviewedOpportunity.model_validate(row) for row in rows)
    keys = [(record.assessment.ticker, record.assessment.share_class) for record in records]
    if any(r.assessment.market != market for r in records) or keys != sorted(set(keys)):
        raise LakePublishError("invalid reviewed source membership")
    return records


def stage_reviewed(path: Path, market: Market, *, private: ServingStore) -> str:
    """Merge reviewed changes, never replace a market with a partial or empty local database."""
    incoming = read_current(path, market)
    if not incoming:
        raise ValueError("no reviewed findings for this market")
    key = _source_key(market)
    before = read_private(private, key, max_bytes=_MAX_BYTES)
    # Use the Engine's normal same-digest, same-revision and stale-revision decisions.
    with TemporaryDirectory() as stage:
        db = Path(stage) / "reviewed.sqlite"
        if before:
            for row in _records(before, market):
                save_reviewed(db, row)
        for row in incoming:
            save_reviewed(db, row)
        records = [r.model_dump(mode="json") for r in read_current(db, market)]
    payload = encode_json({"schema_version": 1, "market": market, "records": records}).encode()
    if before is None or before.payload != payload:
        _write(private, key, payload, before)
    return sha256(payload).hexdigest()


def publish_staged(
    market: Market, digest: str, *, private: ServingStore, serving: ServingStore, now: datetime
) -> str:
    """The release is pinned to exactly one reviewed source; never retry a conflicting write."""
    if not re.fullmatch(r"[a-f0-9]{64}", digest):
        raise ValueError("source SHA-256 is required")
    # Pin the target before the source; an old run cannot restore a superseded release.
    before = read_private(serving, _serving_key(market), max_bytes=_MAX_BYTES)
    previous = _serving_version(before, market)
    saved = read_private(private, _source_key(market), max_bytes=_MAX_BYTES)
    if saved is None or sha256(saved.payload).hexdigest() != digest:
        raise LakeCASConflict("requested reviewed source is absent or no longer current")
    view = _project(_records(saved, market), market, published_at=now)
    return _publish_view(view, serving, before, previous)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="baibai-jobs publish-opportunities", description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--store", type=Path, help="local reviewed opportunity database (preview)")
    source.add_argument("--source-sha256", help="publish this exact private source, no local file")
    parser.add_argument("--market", choices=("JP", "US"), required=True)
    parser.add_argument(
        "--stage-reviewed", action="store_true", help="stage local reviewed changes"
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.stage_reviewed and args.store is None:
        parser.error("--stage-reviewed requires --store")
    try:
        now = datetime.now(UTC)
        if args.store is not None and not args.stage_reviewed:
            print(encode_json(project_current(args.store, args.market, published_at=now)))
            return 0
        with ExitStack() as stack:
            private = Boto3R2Store(bucket=os.environ.get("R2_STORES_BUCKET") or "baibai-stores")
            stack.callback(private.close)
            if args.stage_reviewed:
                result = stage_reviewed(args.store, args.market, private=private)
            else:
                serving = Boto3R2Store(
                    bucket=os.environ.get("R2_SERVING_BUCKET") or "baibai-serving"
                )
                stack.callback(serving.close)
                result = publish_staged(
                    args.market, args.source_sha256, private=private, serving=serving, now=now
                )
            print(result)
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
        print(f"opportunity publication failed: {type(exc).__name__}", file=sys.stderr)
        return 1
    return 0
