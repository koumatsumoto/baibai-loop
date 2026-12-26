"""Publish one market's reviewed valuations. The serving object is a derivative, never a ledger."""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from collections.abc import Iterable
from contextlib import ExitStack
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Literal, Protocol

from baibai_engine.opportunities.model import ReviewedOpportunity
from baibai_engine.opportunities.public_view import OpportunityView
from baibai_engine.opportunities.store import accept_revision, read_current
from baibai_engine.primitives.json import encode_json
from baibai_engine.storage.filesystem import write_private_bytes_new
from baibai_engine.storage.objects.json import SavedObject, put_private, read_private
from baibai_engine.storage.objects.r2 import (
    Boto3R2Store,
    CheckedObjectMetadataReader,
    LakeCASConflict,
    LakePublishError,
    ObjectStore,
)

type Market = Literal["JP", "US"]

_SOURCE_SHA256 = re.compile(r"[a-f0-9]{64}")

# Bound both the generated object and the checked read before it is replaced.
_MAX_BYTES = 64 * 1024 * 1024
_MISSING_CURRENT_VALUE = "a new or revised opportunity requires current_value_per_share"


class _MissingCurrentValue(ValueError):
    """An unvalued finding cannot be newly staged for publication."""


class _ShareClassRegistrationError(ValueError):
    """A new class of an already recorded ticker needs explicit confirmation."""


class ServingStore(ObjectStore, CheckedObjectMetadataReader, Protocol): ...


def _version(content: dict[str, object]) -> str:
    return sha256(encode_json(content).encode()).hexdigest()


def project_current(path: Path, market: Market, *, published_at: datetime) -> OpportunityView:
    """Only reviewed public views enter the projection. A missing source is not empty."""
    return _project(read_current(path, market), market, published_at=published_at)


def _require_reviewed_by(records: Iterable[ReviewedOpportunity], instant: datetime) -> None:
    if instant.utcoffset() is None:
        raise ValueError("publication time must be timezone-aware")
    cutoff = instant.astimezone(UTC)
    if any(row.review.reviewed_at.astimezone(UTC) > cutoff for row in records):
        raise ValueError("publication precedes the completed review")


def _project(
    records: tuple[ReviewedOpportunity, ...], market: Market, *, published_at: datetime
) -> OpportunityView:
    if market not in ("JP", "US"):
        raise ValueError("a supported market is required")
    _require_reviewed_by(records, published_at)
    items = [
        record.public_view()
        for record in records
        if record.assessment.current_value_per_share is not None
    ]
    status: Literal["ready", "empty"] = "ready" if items else "empty"
    generation = _version(
        {
            "schema_version": 1,
            "market": market,
            "status": status,
            "items": [item.model_dump(mode="json") for item in items],
        }
    )
    return OpportunityView(
        schema_version=1,
        market=market,
        status=status,
        items=items,
        generation=generation,
        published_at=published_at.astimezone(UTC),
    )


def _serving_key(market: Market) -> str:
    return f"opportunities/{market.lower()}.json"


def _source_key(market: Market) -> str:
    return f"opportunities/current/{market.lower()}.json"


def _serving_version(before: SavedObject | None, market: Market) -> str:
    if before is None:
        return "absent"
    stored = json.loads(before.payload)
    if (
        not isinstance(stored, dict)
        or stored.get("schema_version") != 1
        or stored.get("market") != market
    ):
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
    view: OpportunityView, serving: ServingStore, before: SavedObject | None, actual: str
) -> str:
    generation = view.generation
    if actual != generation:
        _write(
            serving,
            _serving_key(view.market),
            encode_json(view.model_dump(mode="json")).encode(),
            before,
        )
    return generation


def _instrument(row: ReviewedOpportunity) -> tuple[str, str]:
    return row.assessment.ticker, row.assessment.share_class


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
    keys = [_instrument(record) for record in records]
    if any(r.assessment.market != market for r in records) or keys != sorted(set(keys)):
        raise LakePublishError("invalid reviewed source membership")
    return records


def stage_reviewed(
    path: Path,
    market: Market,
    *,
    private: ServingStore,
    now: datetime,
    staged_source_out: Path | None = None,
    allow_new_share_classes: frozenset[tuple[str, str]] = frozenset(),
) -> str:
    """Merge reviewed changes, never replace a market with a partial or empty local database."""
    if staged_source_out is not None and os.path.lexists(staged_source_out):
        raise FileExistsError("staged source export already exists")
    incoming = read_current(path, market)
    if not incoming:
        raise ValueError("no reviewed findings for this market")
    if allow_new_share_classes - {_instrument(row) for row in incoming}:
        raise _ShareClassRegistrationError("allowed share class does not match an incoming finding")
    key = _source_key(market)
    before = read_private(private, key, max_bytes=_MAX_BYTES)
    current = {_instrument(r): r for r in _records(before, market)} if before else {}
    prior_classes: dict[str, set[str]] = {}
    for ticker, share_class in current:
        prior_classes.setdefault(ticker, set()).add(share_class)
    for row in incoming:
        instrument = _instrument(row)
        ticker, share_class = instrument
        known_classes = prior_classes.get(ticker)
        if (
            known_classes
            and share_class not in known_classes
            and instrument not in allow_new_share_classes
        ):
            raise _ShareClassRegistrationError(
                f"{ticker}: existing share class(es) {', '.join(sorted(known_classes))}; "
                f"incoming {share_class}. Revise the existing class, or register a distinct "
                "security "
                "with --allow-new-share-class TICKER SHARE_CLASS."
            )
        previous = current.get(instrument)
        if previous is None or accept_revision(previous, row):
            if row.assessment.current_value_per_share is None:
                raise _MissingCurrentValue(_MISSING_CURRENT_VALUE)
            row.assessment.require_new_reviewed_inputs()
            current[instrument] = row
    _require_reviewed_by(current.values(), now)
    records = [current[k].model_dump(mode="json") for k in sorted(current)]
    payload = encode_json({"schema_version": 1, "market": market, "records": records}).encode()
    if before is None or before.payload != payload:
        _write(private, key, payload, before)
    if staged_source_out is not None:
        write_private_bytes_new(staged_source_out, payload)
    return sha256(payload).hexdigest()


def publish_staged(
    market: Market, digest: str, *, private: ServingStore, serving: ServingStore, now: datetime
) -> str:
    """The release is pinned to exactly one reviewed source; never retry a conflicting write."""
    if _SOURCE_SHA256.fullmatch(digest) is None:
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
    parser.add_argument(
        "--staged-source-out",
        type=Path,
        help="write the verified private source to a new local file (stage only)",
    )
    parser.add_argument(
        "--allow-new-share-class",
        nargs=2,
        action="append",
        default=[],
        metavar=("TICKER", "SHARE_CLASS"),
        help="confirm a distinct security for an already recorded ticker (stage only)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.stage_reviewed and args.store is None:
        parser.error("--stage-reviewed requires --store")
    if args.staged_source_out is not None and not args.stage_reviewed:
        parser.error("--staged-source-out requires --stage-reviewed")
    if args.allow_new_share_class and not args.stage_reviewed:
        parser.error("--allow-new-share-class requires --stage-reviewed")
    if args.source_sha256 is not None and _SOURCE_SHA256.fullmatch(args.source_sha256) is None:
        print(
            "opportunity publication failed: "
            "--source-sha256 requires 64 lowercase hexadecimal characters",
            file=sys.stderr,
        )
        return 1
    try:
        now = datetime.now(UTC)
        if args.store is not None and not args.stage_reviewed:
            try:
                view = project_current(args.store, args.market, published_at=now)
            except (OSError, sqlite3.Error) as exc:
                print(
                    "opportunity publication failed: could not read the local preview database "
                    f"specified by --store ({type(exc).__name__})",
                    file=sys.stderr,
                )
                return 1
            print(encode_json(view.model_dump(mode="json")))
            return 0
        with ExitStack() as stack:
            private = Boto3R2Store(bucket=os.environ.get("R2_STORES_BUCKET") or "baibai-stores")
            stack.callback(private.close)
            if args.stage_reviewed:
                result = stage_reviewed(
                    args.store,
                    args.market,
                    private=private,
                    now=now,
                    staged_source_out=args.staged_source_out,
                    allow_new_share_classes=frozenset(
                        (ticker, share_class) for ticker, share_class in args.allow_new_share_class
                    ),
                )
            else:
                serving = Boto3R2Store(
                    bucket=os.environ.get("R2_SERVING_BUCKET") or "baibai-serving"
                )
                stack.callback(serving.close)
                result = publish_staged(
                    args.market, args.source_sha256, private=private, serving=serving, now=now
                )
            print(result)
    except _ShareClassRegistrationError as exc:
        print(f"opportunity publication failed: {exc}", file=sys.stderr)
        return 1
    except _MissingCurrentValue:
        print(f"opportunity publication failed: {_MISSING_CURRENT_VALUE}", file=sys.stderr)
        return 1
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
        print(f"opportunity publication failed: {type(exc).__name__}", file=sys.stderr)
        return 1
    return 0
