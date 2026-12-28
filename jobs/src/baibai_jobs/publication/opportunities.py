"""Publish one market and retain its actually verified editions for research."""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from collections.abc import Iterable
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Annotated, Literal, Protocol, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from baibai_engine.opportunities.model import ReviewedOpportunity
from baibai_engine.opportunities.public_view import OpportunityView
from baibai_engine.opportunities.store import accept_revision, read_current
from baibai_engine.primitives.json import encode_json, unique_json_object
from baibai_engine.storage.filesystem import write_private_bytes_new
from baibai_engine.storage.objects.json import SavedObject, put_private, read_private
from baibai_engine.storage.objects.r2 import (
    Boto3R2Store,
    CheckedObjectMetadataReader,
    LakeCASConflict,
    LakePublishError,
    ObjectStore,
    R2Error,
    R2OperationStopped,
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


Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


def _digest(value: object) -> str:
    return sha256(encode_json(value).encode()).hexdigest()


def _clock(value: str) -> datetime:
    result = datetime.fromisoformat(value)
    if result.utcoffset() is None:
        raise ValueError("verified edition requires an actual timezone-aware clock")
    return result


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class VerificationReceipt(_Record):
    """The exact successful authenticated verifier receipt, not the publisher's clock."""

    market: Market
    count: Annotated[int, Field(strict=True, ge=0)]
    generation: Digest
    body_sha256: Digest
    collection_published_at: str
    verified_at: str
    expected_ids_sha256: Digest
    status: Literal["empty"] | None = Field(default=None, exclude_if=lambda value: value is None)
    assessment_id: Digest | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def _scope(self) -> Self:
        if (
            _clock(self.verified_at) < _clock(self.collection_published_at)
            or (self.count == 0) != (self.status == "empty" and self.assessment_id is None)
            or (self.count > 0 and (self.status is not None or self.assessment_id is None))
        ):
            raise ValueError("invalid verified opportunity receipt")
        return self


class EditionMember(_Record):
    assessment_id: Digest
    reviewed_row_sha256: Digest
    origin_body_sha256: Digest


def _row_digest(row: ReviewedOpportunity) -> str:
    return _digest(row.model_dump(mode="json"))


class VerifiedEdition(_Record):
    """Full delivered membership; only the changed signed envelopes occupy this object."""

    schema_version: Literal[1] = 1
    source_sha256: Digest
    receipt: VerificationReceipt
    previous_body_sha256: Digest | None
    members: tuple[EditionMember, ...]
    new_envelopes: tuple[ReviewedOpportunity, ...]

    @model_validator(mode="after")
    def _membership(self) -> Self:
        receipt = self.receipt
        ids = tuple(member.assessment_id for member in self.members)
        own = {
            member.assessment_id: member.reviewed_row_sha256
            for member in self.members
            if member.origin_body_sha256 == receipt.body_sha256
        }
        rows = tuple(row.assessment_id for row in self.new_envelopes)
        if (
            len(set(ids)) != len(ids)
            or len(ids) != receipt.count
            or _digest(sorted(ids)) != receipt.expected_ids_sha256
            or (receipt.assessment_id is not None and receipt.assessment_id not in ids)
            or self.previous_body_sha256 == receipt.body_sha256
            or (self.previous_body_sha256 is None and len(own) != len(ids))
            or tuple(own) != rows
            or any(
                row.assessment.market != receipt.market
                or row.assessment.current_value_per_share is None
                or row.review.reviewed_at > _clock(receipt.collection_published_at)
                or own[row.assessment_id] != _row_digest(row)
                for row in self.new_envelopes
            )
        ):
            raise ValueError("verified edition membership differs from its receipt or signed rows")
        return self


@dataclass(frozen=True)
class BoundEdition:
    source_sha256: str
    receipt: VerificationReceipt
    rows: tuple[ReviewedOpportunity, ...]


def bind_verified_edition(
    *,
    market: Market,
    source_payload: bytes,
    source_sha256: str,
    expected_ids_payload: bytes,
    verification_payload: bytes,
) -> BoundEdition:
    """Reproduce the authenticated wire body from the exact staged signed source."""
    if sha256(source_payload).hexdigest() != source_sha256:
        raise ValueError("verified opportunity source SHA differs")
    rows = _records(SavedObject(source_payload, ""), market)
    # The stage owner emitted these canonical signed envelopes; do not normalize a
    # different source into a plausible replacement for its pinned bytes.
    canonical_source = encode_json(
        {
            "schema_version": 1,
            "market": market,
            "records": [r.model_dump(mode="json") for r in rows],
        }
    ).encode()
    if source_payload != canonical_source:
        raise ValueError("verified opportunity source is not the exact staged form")
    expected = json.loads(expected_ids_payload)
    if not isinstance(expected, list) or any(not isinstance(item, str) for item in expected):
        raise ValueError("invalid expected opportunity IDs")
    receipt_value = json.loads(verification_payload, object_pairs_hook=unique_json_object)
    receipt = VerificationReceipt.model_validate(receipt_value)
    if receipt.model_dump(mode="json") != receipt_value or receipt.market != market:
        raise ValueError("invalid authenticated verification receipt")
    view = _project(rows, market, published_at=_clock(receipt.collection_published_at))
    valued = tuple(row for row in rows if row.assessment.current_value_per_share is not None)
    ids = tuple(row.assessment_id for row in valued)
    if (
        len(set(ids)) != len(ids)
        or sorted(expected) != sorted(ids)
        or receipt.count != len(ids)
        or receipt.expected_ids_sha256 != _digest(sorted(ids))
        or (receipt.assessment_id is not None and receipt.assessment_id not in ids)
        or receipt.generation != view.generation
        or receipt.body_sha256 != _digest(view.model_dump(mode="json"))
    ):
        raise ValueError(
            "verified opportunity receipt differs from the pinned source and membership"
        )
    return BoundEdition(source_sha256, receipt, valued)


def witness_key(market: Market, body_sha256: str) -> str:
    if (
        market not in ("JP", "US")
        or len(body_sha256) != 64
        or any(char not in "0123456789abcdef" for char in body_sha256)
    ):
        raise ValueError("invalid verified opportunity edition identity")
    return f"opportunities/verified-editions/{market.lower()}/{body_sha256}.json"


def _read_payload(store: ObjectStore, key: str) -> bytes | None:
    if isinstance(store, Boto3R2Store):
        # This is create-only, not a mutable pointer. One bounded response proves
        # the stored body's integrity metadata without a second HEAD.
        result = store.get_checked_object(key, max_bytes=_MAX_BYTES, single_attempt=True)
        return result[0] if result is not None else None
    saved = read_private(store, key, max_bytes=_MAX_BYTES)
    return saved.payload if saved is not None else None


def read_verified_edition(
    store: ObjectStore, market: Market, body_sha256: str
) -> VerifiedEdition | None:
    payload = _read_payload(store, witness_key(market, body_sha256))
    if payload is None:
        return None
    edition = VerifiedEdition.model_validate(
        json.loads(payload, object_pairs_hook=unique_json_object)
    )
    if (
        edition.receipt.market != market
        or edition.receipt.body_sha256 != body_sha256
        or _edition_bytes(edition) != payload
    ):
        raise LakePublishError("verified opportunity edition identity differs")
    return edition


def _edition_bytes(edition: VerifiedEdition) -> bytes:
    return encode_json(edition.model_dump(mode="json")).encode()


def read_verified_assessments(
    store: ObjectStore,
    edition: VerifiedEdition,
    assessment_ids: frozenset[str] | None = None,
) -> tuple[ReviewedOpportunity, ...]:
    """Read each needed origin once, in the actual edition's member order."""
    if assessment_ids is not None and assessment_ids - {
        member.assessment_id for member in edition.members
    }:
        raise ValueError("assessment is not a member of this verified edition")
    origins = {
        edition.receipt.body_sha256: {row.assessment_id: row for row in edition.new_envelopes}
    }
    rows = []
    for member in edition.members:
        if assessment_ids is not None and member.assessment_id not in assessment_ids:
            continue
        origin_id = member.origin_body_sha256
        if origin_id not in origins:
            origin = read_verified_edition(store, edition.receipt.market, origin_id)
            if origin is None or _clock(origin.receipt.verified_at) > _clock(
                edition.receipt.verified_at
            ):
                raise LakePublishError(
                    "verified assessment origin is absent or later than the edition"
                )
            origins[origin_id] = {row.assessment_id: row for row in origin.new_envelopes}
        row = origins[origin_id].get(member.assessment_id)
        if row is None or _row_digest(row) != member.reviewed_row_sha256:
            raise LakePublishError("exact verified assessment envelope is absent")
        rows.append(row)
    result = tuple(rows)
    if assessment_ids is None:
        # The full delivered cohort can reproduce the same current projection
        # without requiring another serving read or reconstructing hidden rows.
        keys = tuple(_instrument(row) for row in result)
        view = _project(
            result,
            edition.receipt.market,
            published_at=_clock(edition.receipt.collection_published_at),
        )
        if (
            keys != tuple(sorted(set(keys)))
            or view.generation != edition.receipt.generation
            or _digest(view.model_dump(mode="json")) != edition.receipt.body_sha256
        ):
            raise LakePublishError("verified opportunity cohort differs from its observed body")
    return result


def record_verified_edition(
    bound: BoundEdition, *, private: ObjectStore, previous_body_sha256: str | None
) -> VerifiedEdition:
    """Commit one private witness after verification; current source/serving are untouched."""
    receipt = bound.receipt
    hashes = {row.assessment_id: _row_digest(row) for row in bound.rows}
    existing = read_verified_edition(private, receipt.market, receipt.body_sha256)
    if existing is not None:
        # An unchanged edition may be checked again with a different target ID or
        # observation clock. Retain the original receipt, not the later check.
        if (
            existing.source_sha256 != bound.source_sha256
            or existing.receipt.generation != receipt.generation
            or existing.receipt.collection_published_at != receipt.collection_published_at
            or existing.receipt.expected_ids_sha256 != receipt.expected_ids_sha256
            or tuple(
                (member.assessment_id, member.reviewed_row_sha256) for member in existing.members
            )
            != tuple(hashes.items())
        ):
            raise LakePublishError("verified opportunity edition conflicts with saved witness")
        return existing

    previous: VerifiedEdition | None = None
    if previous_body_sha256 is not None:
        if previous_body_sha256 == receipt.body_sha256:
            raise ValueError("verified opportunity predecessor cannot be the absent edition itself")
        previous = read_verified_edition(private, receipt.market, previous_body_sha256)
        if previous is None or _clock(previous.receipt.verified_at) > _clock(receipt.verified_at):
            raise ValueError("verified opportunity predecessor is unavailable or later")
    old = {member.assessment_id: member for member in previous.members} if previous else {}
    members, changed = [], []
    for row in bound.rows:
        digest = hashes[row.assessment_id]
        prior = old.get(row.assessment_id)
        if prior is not None and prior.reviewed_row_sha256 == digest:
            members.append(prior)
        else:
            members.append(
                EditionMember(
                    assessment_id=row.assessment_id,
                    reviewed_row_sha256=digest,
                    origin_body_sha256=receipt.body_sha256,
                )
            )
            changed.append(row)
    result = VerifiedEdition(
        source_sha256=bound.source_sha256,
        receipt=receipt,
        previous_body_sha256=previous_body_sha256,
        members=tuple(members),
        new_envelopes=tuple(changed),
    )
    key, payload = witness_key(receipt.market, receipt.body_sha256), _edition_bytes(result)
    if isinstance(private, Boto3R2Store):
        put_private(
            private,
            key,
            payload,
            previous_etag=None,
            max_bytes=_MAX_BYTES,
            single_attempt=True,
            verify_by_readback=True,
        )
    else:
        try:
            put_private(private, key, payload, previous_etag=None, max_bytes=_MAX_BYTES)
        except LakePublishError as error:
            if isinstance(error, R2Error) and error.http_status in (403, 429):
                raise
            if _read_payload(private, key) != payload:
                raise
        else:
            if _read_payload(private, key) != payload:
                raise LakePublishError("verified opportunity witness readback differs")
    return result


def _read_file(path: Path) -> bytes:
    with path.open("rb") as stream:
        payload = stream.read(_MAX_BYTES + 1)
    if not 0 < len(payload) <= _MAX_BYTES:
        raise ValueError("invalid private verified opportunity input size")
    return payload


def _record_verification_main(args: argparse.Namespace) -> int:
    try:
        bound = bind_verified_edition(
            market=args.market,
            source_payload=_read_file(args.source_file),
            source_sha256=args.source_sha256,
            expected_ids_payload=_read_file(args.expected_ids_file),
            verification_payload=_read_file(args.verification_receipt),
        )
        if _clock(bound.receipt.verified_at) > datetime.now(UTC):
            raise ValueError("verified opportunity observation is in the future")
        if args.previous_body_sha256 is not None:
            witness_key(args.market, args.previous_body_sha256)
        # This operation must not continue after an explicit rejection or resubmit
        # an uncertain create. The original local receipt is the resume input.
        store = Boto3R2Store(
            bucket=os.environ.get("R2_STORES_BUCKET") or "baibai-stores",
            env={**os.environ, "R2_STOP_ON_REJECTION": "1"},
            verify_put_with_head=False,
        )
        try:
            edition = record_verified_edition(
                bound, private=store, previous_body_sha256=args.previous_body_sha256
            )
        finally:
            store.close()
        receipt = edition.receipt
        print(
            encode_json(
                {
                    "market": receipt.market,
                    "witness_key": witness_key(receipt.market, receipt.body_sha256),
                    "witness_sha256": sha256(_edition_bytes(edition)).hexdigest(),
                    "generation": receipt.generation,
                    "body_sha256": receipt.body_sha256,
                    "verified_at": receipt.verified_at,
                    "count": receipt.count,
                    "new_envelopes": len(edition.new_envelopes),
                }
            )
        )
    except (OSError, RuntimeError, ValueError, R2OperationStopped) as error:
        print(f"opportunity verification witness failed: {type(error).__name__}", file=sys.stderr)
        return 1
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="baibai-jobs publish-opportunities",
        description=__doc__,
    )
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--store", type=Path, help="local reviewed opportunity database (preview)")
    source.add_argument("--source-sha256", help="pin the exact reviewed private source")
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
    verification = parser.add_argument_group("verified edition research witness")
    verification.add_argument(
        "--record-verification",
        action="store_true",
        help="retain the successful authenticated edition, without publishing again",
    )
    verification.add_argument("--source-file", type=Path, help="exact staged private source copy")
    verification.add_argument("--expected-ids-file", type=Path, help="independent expected IDs")
    verification.add_argument(
        "--verification-receipt", type=Path, help="successful verifier stdout"
    )
    previous = verification.add_mutually_exclusive_group()
    previous.add_argument(
        "--baseline", action="store_true", help="first real verified edition only"
    )
    previous.add_argument("--previous-body-sha256", help="last retained same-market verification")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    witness_files = (args.source_file, args.expected_ids_file, args.verification_receipt)
    if args.record_verification:
        if (
            args.store is not None
            or args.stage_reviewed
            or args.staged_source_out is not None
            or args.allow_new_share_class
        ):
            parser.error("--record-verification is separate from staging and publication")
        if any(path is None for path in witness_files) or not (
            args.baseline or args.previous_body_sha256
        ):
            parser.error(
                "--record-verification requires --source-sha256, --source-file, "
                "--expected-ids-file, --verification-receipt and "
                "--baseline or --previous-body-sha256"
            )
        return _record_verification_main(args)
    if (
        any(path is not None for path in witness_files)
        or args.baseline
        or args.previous_body_sha256 is not None
    ):
        parser.error("verification witness options require --record-verification")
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
