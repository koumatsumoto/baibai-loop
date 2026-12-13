"""Compact local read model of sealed split SIP archives, not listing history."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Iterator, Sequence
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from enum import IntEnum
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from baibai_engine.data_collection.providers.alpaca import BarsCapture
from baibai_engine.machine_analysis.observations.prices.price_observation import PriceCalendar
from baibai_engine.machine_analysis.observations.prices.us_sip_coverage import (
    AlpacaSIPDailyBatch,
    inspect_alpaca_sip_daily_batch,
)
from baibai_engine.storage.objects.r2 import LakePublishError, ObjectStore
from baibai_jobs.integration.us_history_full import _Manifest, _plan_digest, _ShardSeal
from baibai_jobs.integration.us_history_plan import USHistoryPlan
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


class ArchiveActivity(IntEnum):
    ZERO_VOLUME_OTHER = 0
    NO_TRADE = 1
    POSITIVE_VOLUME = 2


@dataclass(frozen=True, slots=True)
class ArchiveMark:
    session: date
    close: Decimal
    activity: ArchiveActivity


@dataclass(frozen=True, slots=True)
class SealedHistoryPeriod:
    plan: USHistoryPlan
    calendar_sha256: str
    manifest_bytes: bytes
    manifest_sha256: str


type _PriceRow = tuple[str, date, Decimal, ArchiveActivity]
type _PeriodRows = tuple[int, str, Iterable[_PriceRow]]
type _MarkValues = tuple[Decimal, ArchiveActivity]


def _activity(volume: Decimal, trade_count: int | None) -> ArchiveActivity:
    if volume > 0:
        return ArchiveActivity.POSITIVE_VOLUME
    return ArchiveActivity.NO_TRADE if trade_count == 0 else ArchiveActivity.ZERO_VOLUME_OTHER


def _period_rows(store: ObjectStore, period: SealedHistoryPeriod) -> _PeriodRows:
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

    return plan.year, digest, rows()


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


def _basis_floor(db: sqlite3.Connection, symbol: str) -> str:
    row = db.execute("SELECT session FROM split_basis_start WHERE symbol = ?", (symbol,)).fetchone()
    return str(row[0]) if row else ""


def split_basis_aligned(common: Sequence[bool]) -> bool:
    """Compare positive-volume closes in session order, before replacing or reading history."""
    # A split can reprice the entire prefix. An isolated later correction cannot
    # invalidate it when the earliest and at least one other close still agree.
    if not common or not common[0]:
        return False
    changed = common.count(False)
    return changed == 0 or (changed == 1 and len(common) >= 3)


def _replace_settled(
    db: sqlite3.Connection, symbol: str, *, start: str, end: str, observed: dict[str, _MarkValues]
) -> None:
    # A wider later query may not reactivate rows from an earlier split basis.
    floor = _basis_floor(db, symbol)
    effective_start = max(floor, start)
    observed = {day: value for day, value in observed.items() if day >= effective_start}
    if not observed:
        return  # No settled evidence to replace a short history entirely within this window.
    saved = {
        day: (Decimal(close), ArchiveActivity(activity))
        for day, close, activity in db.execute(
            "SELECT session,close,activity FROM split_close "
            "WHERE symbol = ? AND session >= ? AND session < ?",
            (symbol, effective_start, end),
        )
    }
    traded = ArchiveActivity.POSITIVE_VOLUME
    common = [
        saved[day][0] == close
        for day, (close, activity) in sorted(observed.items())
        if activity is traded and day in saved and saved[day][1] is traded
    ]
    needs_basis = bool(common) and not split_basis_aligned(common)
    if (
        not common
        and db.execute(
            "SELECT 1 FROM split_close WHERE symbol = ? AND session >= ? AND session < ? LIMIT 1",
            (symbol, floor, effective_start),
        ).fetchone()
    ):
        if not any(activity is traded for _, activity in observed.values()):
            return  # No verified new trade with which to start a fresh window.
        needs_basis = True
    if needs_basis:
        # Keep the earlier marks. Only their eligibility for the current model changes.
        db.execute(
            "INSERT INTO split_basis_start VALUES (?,?) ON CONFLICT(symbol) DO UPDATE "
            "SET session=excluded.session WHERE excluded.session > split_basis_start.session",
            (symbol, effective_start),
        )
    db.executemany(
        "DELETE FROM split_close WHERE symbol = ? AND session = ?",
        ((symbol, day) for day in saved.keys() - observed.keys()),
    )
    db.executemany(
        "INSERT OR REPLACE INTO split_close VALUES (?,?,?,?)",
        (
            (symbol, day, str(values[0]), int(values[1]))
            for day, values in observed.items()
            if saved.get(day) != values
        ),
    )


def advance_current_history(
    output: Path, *, captures: Iterable[BarsCapture], calendar: PriceCalendar, cutoff_at: datetime
) -> bool:
    """Refresh a private staged copy from verified current source receipts; skip its latest day.

    The caller owns verification of the source bound and publication of this derivative.
    Missing seeds or equivalent input do not produce a new archive.
    """
    if not output.is_file():
        return False
    end = calendar.as_of
    days = calendar.trading_dates
    invalid = "current archive roll requires complete settled SIP split captures"
    if (
        cutoff_at.utcoffset() is None
        or not days
        or end != days[-1]
        or end != calendar.expected_price_date
    ):
        raise ValueError(invalid)
    by_day = {day: index for index, day in enumerate(days)}
    seen: set[str] = set()
    with closing(sqlite3.connect(f"{output.resolve().as_uri()}?mode=rw", uri=True)) as db, db:
        for capture in captures:
            query = capture.query
            if (
                query.adjustment != "split"
                or query.feed != "sip"
                or query.symbol_asof != "-"
                or query.start not in by_day
                or query.end != end
                or seen.intersection(query.symbols)
                or any(page.response.received_at > cutoff_at for page in capture.pages)
            ):
                raise ValueError(invalid)
            batch = AlpacaSIPDailyBatch(query, days[by_day[query.start] :])
            coverage = inspect_alpaca_sip_daily_batch(batch, capture)
            if coverage.failure is not None:
                raise ValueError(invalid)
            seen.update(query.symbols)
            observed: dict[str, dict[str, _MarkValues]] = {symbol: {} for symbol in query.symbols}
            for row in coverage.observations:
                if row.trade_date < end:
                    observed[row.returned_symbol][row.trade_date.isoformat()] = (
                        row.close,
                        _activity(row.volume, row.trade_count),
                    )
            lo, hi = query.start.isoformat(), end.isoformat()
            for symbol, marks in observed.items():
                _replace_settled(db, symbol, start=lo, end=hi, observed=marks)
        return bool(db.total_changes)


def read_archive_marks(
    connection: sqlite3.Connection, symbol: str, start: date, end: date
) -> tuple[ArchiveMark, ...]:
    """Select only one current literal ticker's actual marks in the requested window."""
    return tuple(
        ArchiveMark(date.fromisoformat(day), Decimal(close), ArchiveActivity(activity))
        for day, close, activity in connection.execute(
            "SELECT session,close,activity FROM split_close "
            "WHERE symbol = ? AND session BETWEEN ? AND ? ORDER BY session",
            (symbol, max(_basis_floor(connection, symbol), start.isoformat()), end.isoformat()),
        )
    )
