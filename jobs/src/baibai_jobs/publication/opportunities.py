"""Publish one market's reviewed valuations. The serving object is a derivative, never a ledger."""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from base64 import b64encode
from contextlib import closing
from datetime import UTC, datetime
from hashlib import md5, sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal, Protocol, TypedDict

from baibai_engine.opportunities.store import read_current
from baibai_engine.primitives.json import encode_json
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
    if market not in ("JP", "US") or published_at.utcoffset() is None:
        raise ValueError("a supported market and an aware publication time are required")
    items = [record.public_view() for record in read_current(path, market)]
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
    """CAS once against the operator's original base. Never refresh it after a conflict."""
    if expected_version != "absent" and not re.fullmatch(r"[0-9a-f]{64}", expected_version):
        raise ValueError("expected version must be absent or a generation digest")
    view = project_current(path, market, published_at=published_at)
    key = f"opportunities/{market.lower()}.json"
    desired = encode_json(view).encode()
    if len(desired) > _MAX_BYTES:
        raise LakePublishError("opportunity publication exceeds the serving object size limit")
    before = serving.get_checked_object(key, max_bytes=_MAX_BYTES)
    generation = view["generation"]
    if before is not None:
        raw, _ = before
        stored = json.loads(raw)
        # Do not overwrite the original publication time on a same-content retry.
        if not isinstance(stored, dict) or stored.get("market") != market:
            raise LakePublishError("invalid opportunity serving object")
        stored_generation = stored.pop("generation", None)
        stamp = stored.pop("published_at", None)
        if (
            not isinstance(stamp, str)
            or datetime.fromisoformat(stamp).utcoffset() is None
            or stored_generation != _version(stored)
        ):
            raise LakePublishError("invalid opportunity serving generation")
        if stored_generation == generation:
            return generation
    else:
        stored_generation = "absent"
    if expected_version != stored_generation:
        raise LakeCASConflict("opportunity serving generation changed")
    with TemporaryDirectory() as stage:
        file = Path(stage) / "current.json"
        file.write_bytes(desired)
        serving.put_file(
            key,
            file,
            sha256=sha256(desired).hexdigest(),
            content_md5=b64encode(md5(desired, usedforsecurity=False).digest()).decode(),
            content_type="application/json",
            if_match=before[1].etag if before is not None else None,
            if_none_match=before is None,
        )
    after = serving.get_checked_object(key, max_bytes=_MAX_BYTES)
    if after is None or after[0] != desired:
        raise LakePublishError("opportunity publication readback differs")
    return generation


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="baibai-jobs publish-opportunities", description=__doc__)
    parser.add_argument("--store", type=Path, required=True, help="reviewed opportunity database")
    parser.add_argument("--market", choices=("JP", "US"), required=True)
    parser.add_argument(
        "--expected-version",
        help="publish only against this serving generation (first: absent); "
        "without this option, print the prospective private view without contacting R2",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        now = datetime.now(UTC)
        if args.expected_version is None:
            print(encode_json(project_current(args.store, args.market, published_at=now)))
        else:
            with closing(
                Boto3R2Store(bucket=os.environ.get("R2_SERVING_BUCKET") or "baibai-serving")
            ) as store:
                print(
                    publish_current(
                        args.store,
                        args.market,
                        serving=store,
                        expected_version=args.expected_version,
                        published_at=now,
                    )
                )
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
        print(f"opportunity publication failed: {type(exc).__name__}", file=sys.stderr)
        return 1
    return 0
