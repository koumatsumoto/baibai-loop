"""One portfolio's bounded read of a verified, fixed Market release."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import datetime, timedelta
from pathlib import Path

from baibai_engine.machine_analysis.observations.prices.snapshot_contracts import (
    JQUANTS_DAILY_BARS,
    JQUANTS_MARKET_CALENDAR,
)
from baibai_engine.machine_analysis.observations.prices.storage_contracts import (
    JQUANTS_DAILY_BARS_DDL,
    JQUANTS_MARKET_CALENDAR_DDL,
)
from baibai_engine.portfolio.ledger.events import ExecutionEvent, PortfolioLedgerDocument
from baibai_engine.portfolio.policy import PORTFOLIO_POLICY
from baibai_engine.primitives.time import JST
from baibai_engine.storage.snapshots.duck import LakeSession
from baibai_engine.storage.snapshots.objects import LakeObjectCache
from baibai_engine.storage.snapshots.prefetch import prefetching_object_cache
from baibai_engine.storage.snapshots.reader import (
    FixedRelease,
    LakeReadError,
    accepted_dataset,
    iter_partition_rows,
    materialize_partitions,
    partition_period,
    selected_partitions,
)
from baibai_engine.storage.sqlite.source_cache.read import connect_read_only
from baibai_engine.storage.sqlite.source_cache.schema import SQLITE_SCHEMA_VERSION
from baibai_engine.storage.sqlite.source_cache.storage_contracts import SOURCE_COVERAGE_DDL


@contextmanager
def fixed_portfolio_market(
    *,
    document: PortfolioLedgerDocument | None,
    now: datetime,
    compact_market: Path,
    release: FixedRelease,
    session: LakeSession,
    cache: LakeObjectCache,
    bucket: str | None,
) -> Iterator[sqlite3.Connection | None]:
    """Project only the facts the caller's exact ledger and clock can use.

    The caller already verified the compact Market against the same fixed release.
    Never install this one-operation connection as Market or attach a store origin.
    Seven-day quote freshness bounds earlier quotes; every recorded trade is also
    included, so closed lots, open share actions and earlier fresh closes survive.
    """
    trades = tuple(
        event
        for event in (() if document is None else document.events)
        if isinstance(event, ExecutionEvent) and event.occurred_at <= now
    )
    if not trades:
        yield None
        return
    end = now.astimezone(JST).date()
    start = min(
        min(event.occurred_at.astimezone(JST).date() for event in trades),
        end - timedelta(days=PORTFOLIO_POLICY["valuation"]["market_price_max_age_days"]),
    )
    tickers = {event.ticker for event in trades}
    plans = []
    for contract in (JQUANTS_DAILY_BARS, JQUANTS_MARKET_CALENDAR):
        dataset = accepted_dataset(release, contract)
        layout = dataset.partition_by
        lo, hi = (
            ((start.year, start.month), (end.year, end.month))
            if layout == ("year", "month")
            else ((start.year,), (end.year,))
        )
        partitions = tuple(
            part
            for part in selected_partitions(release, dataset.name)
            if lo <= partition_period(part, layout) <= hi
        )
        plans.append((dataset, partitions))
    objects = tuple(obj for _, parts in plans for part in parts for obj in part.objects)
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.executescript(
            JQUANTS_DAILY_BARS_DDL + JQUANTS_MARKET_CALENDAR_DDL + SOURCE_COVERAGE_DDL
        )
        # The existing portfolio SQL expects today's table contract, not a persisted
        # partial Market. This connection has no path or LakeStoreOrigin.
        connection.execute(f"PRAGMA user_version={SQLITE_SCHEMA_VERSION}")
        with closing(connect_read_only(compact_market)) as metadata:
            connection.executemany(
                "INSERT INTO source_coverage VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
                metadata.execute(
                    "SELECT source, coverage_key, coverage_start, coverage_end, fetched_at_utc,"
                    "record_count, status, error FROM source_coverage "
                    "WHERE source IN ('jquants_daily_bars', 'jquants_market_calendar')"
                ),
            )
        lower, upper = start.isoformat(), end.isoformat()
        with prefetching_object_cache(cache, objects=objects, bucket=bucket) as prefetched:
            for dataset, partitions in plans:
                names = tuple(column.name for column in dataset.columns)
                statement = (
                    f"INSERT INTO {dataset.sqlite_table}({', '.join(names)}) "  # nosec B608
                    f"VALUES ({', '.join('?' for _ in names)})"
                )
                for partition in partitions:
                    paths = materialize_partitions(
                        prefetched, dataset=dataset, partitions=(partition,)
                    )
                    loaded = 0
                    for batch in iter_partition_rows(session, dataset=dataset, paths=paths):
                        loaded += len(batch)
                        selected = (
                            [
                                row
                                for row in batch
                                if row[0] in tickers and lower <= str(row[1]) <= upper
                            ]
                            if dataset == JQUANTS_DAILY_BARS
                            else [row for row in batch if lower <= str(row[0]) <= upper]
                        )
                        connection.executemany(statement, selected)
                    if loaded != sum(obj.rows for obj in partition.objects):
                        raise LakeReadError("portfolio partition row count differs from manifest")
        connection.commit()
        connection.execute("PRAGMA query_only=ON")
        connection.execute("BEGIN")
        yield connection
