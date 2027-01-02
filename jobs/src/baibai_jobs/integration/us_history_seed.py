"""Build a local split-price archive from exact sealed historical SIP periods."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import closing
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from baibai_engine.storage.objects.r2 import LakePublishError, ObjectStore
from baibai_jobs.integration.us_history_full import _Manifest, _plan_digest, _ShardSeal
from baibai_jobs.integration.us_history_plan import USHistoryPlan
from baibai_jobs.integration.us_history_projection import ArchiveActivity, _activity
from baibai_jobs.integration.us_history_store import history_shard_key, read_history_shard

_DDL = """
CREATE TABLE archive_period (
    year INTEGER PRIMARY KEY,
    manifest_sha256 TEXT NOT NULL
) STRICT;
CREATE TABLE split_basis_start (
    symbol TEXT PRIMARY KEY,
    session TEXT NOT NULL
) STRICT, WITHOUT ROWID;
CREATE TABLE split_close (
    symbol TEXT NOT NULL,
    session TEXT NOT NULL,
    close TEXT NOT NULL,
    activity INTEGER NOT NULL CHECK (activity IN (0,1,2)),
    PRIMARY KEY (symbol, session)
) STRICT, WITHOUT ROWID;
"""


@dataclass(frozen=True, slots=True)
class SealedHistoryPeriod:
    plan: USHistoryPlan
    calendar_sha256: str
    manifest_bytes: bytes
    manifest_sha256: str


type _PriceRow = tuple[str, date, Decimal, ArchiveActivity]
type _PeriodRows = tuple[int, str, Iterable[_PriceRow]]


def verify_sealed_history_period(period: SealedHistoryPeriod) -> _Manifest:
    """Bind one frozen plan to its exact completed manifest before any shard read."""
    plan = period.plan
    digest = sha256(period.manifest_bytes).hexdigest()
    manifest = _Manifest.model_validate_json(period.manifest_bytes)
    roster_sha = plan.roster.digest
    digest_plan = _plan_digest(
        plan, roster_sha256=roster_sha, calendar_sha256=period.calendar_sha256
    )
    if (
        digest != period.manifest_sha256
        or manifest.payload() != period.manifest_bytes
        or plan.adjustment != "split"
        or (manifest.year, manifest.through) != (plan.year, plan.through)
        or manifest.roster_sha256 != roster_sha
        or manifest.calendar_sha256 != period.calendar_sha256
        or manifest.plan_sha256 != digest_plan
        or len(manifest.shards) != len(plan.batches)
    ):
        raise ValueError("history projection requires an exact sealed split period")
    return manifest


def _period_rows(store: ObjectStore, period: SealedHistoryPeriod) -> _PeriodRows:
    manifest = verify_sealed_history_period(period)
    plan = period.plan
    digest_plan = manifest.plan_sha256
    closes = {session.trading_date: session.close_at for session in plan.sessions}

    def rows() -> Iterator[_PriceRow]:
        for index, (batch, seal) in enumerate(zip(plan.batches, manifest.shards, strict=True)):
            # Do not accumulate decoded pages across shards or re-request the provider.
            saved = read_history_shard(
                store,
                history_shard_key(plan.year, index, through=plan.through),
                batch=batch,
                plan_sha256=digest_plan,
                through=plan.through,
                end_close_at=closes[batch.query.end] if plan.through is not None else None,
            )
            if saved is None or _ShardSeal.from_shard(saved) != seal:
                raise LakePublishError("SIP history shard does not match its sealed projection")
            for row in saved.observations:
                yield (
                    row.returned_symbol,
                    row.trade_date,
                    row.close,
                    _activity(row.volume, row.trade_count),
                )
            del saved  # Do not retain this decoded shard while opening the next one.

    return plan.year, period.manifest_sha256, rows()


def _write_projection(output: Path, periods: Iterable[_PeriodRows]) -> None:
    # A failed decode/duplicate never changes the previously admitted output.
    with TemporaryDirectory(prefix=".us-history-", dir=output.parent) as root:
        staged = Path(root) / "prices.sqlite"
        with closing(sqlite3.connect(staged)) as db, db:
            db.executescript(_DDL)
            for year, manifest_sha, rows in periods:
                db.execute("INSERT INTO archive_period VALUES (?,?)", (year, manifest_sha))
                db.executemany(
                    "INSERT INTO split_close VALUES (?,?,?,?)",
                    (
                        (symbol, day.isoformat(), str(price), int(state))
                        for symbol, day, price, state in rows
                    ),
                )
        staged.chmod(0o600)
        staged.replace(output)


def project_us_history(
    output: Path, *, store: ObjectStore, periods: Iterable[SealedHistoryPeriod]
) -> None:
    """One streaming scan of the retained archives builds a replaceable local derivative."""
    if not (scopes := tuple(periods)):
        raise ValueError("history projection requires at least one sealed period")
    _write_projection(output, (_period_rows(store, period) for period in scopes))
