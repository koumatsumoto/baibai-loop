"""Acquisition-only metadata, separate from received originals."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import closing
from datetime import date
from itertools import zip_longest
from pathlib import Path

from baibai_engine.data_collection.receipts.native_sources import store
from baibai_engine.data_collection.receipts.native_sources.documents import (
    PMI_INPUT_COLUMNS,
    PMI_INPUT_TABLE,
)


def _day_tables(*source_ids: str) -> tuple[tuple[str, str], ...]:
    """Standard v1 table names for the source IDs explicitly registered below."""
    return tuple(
        (source_id, f"economic_{source_id.replace('-', '_')}_input_days")
        for source_id in source_ids
    )


_DAY_INPUTS = {
    "economic-boj": _day_tables(
        "boj-bank-lending-yoy",
        "boj-cai",
        "boj-cgpi",
        "boj-export-price",
        "boj-import-price",
        "boj-mblong",
        "boj-new-long-loan-rate",
        "boj-reri",
        "boj-tankan-lmfg",
        "boj-tankan-lnonmfg",
        "boj-tankan-sme-funding-position",
        "boj-tankan-sme-lending-attitude",
        "boj-timeseries-strdclucon",
    ),
    "economic-umich_sca": (("umich-sca-ics", "economic_umich_input_days"),),
    "economic-ecb_fx": (("ecb-fx", "economic_ecb_input_days"),),
    "economic-estat": _day_tables(
        "estat-cpi",
        "estat-cpi-core",
        "estat-cpi-core-yoy",
        "estat-cpi-services",
        "estat-dashboard-cti-household-real-2025",
        "estat-dashboard-housing-starts",
        "estat-dashboard-housing-starts-for-sale",
        "estat-dashboard-housing-starts-owner-occupied",
        "estat-dashboard-housing-starts-rental",
        "estat-dashboard-job-openings-ratio",
        "estat-dashboard-nominal-wage-index",
        "estat-dashboard-real-wage-index",
        "estat-dashboard-unemployment-sa",
        "estat-iip-ci",
        "estat-machinery-orders-core",
        "estat-watcher-current-di",
    ),
    "economic-jquants": _day_tables(
        "jquants-indices-topix",
        "jquants-options-n225",
        "jquants-trades-spec",
    ),
    "economic-mof_jgb": (("mof-jgbcm-all", "economic_mof_jgb_input_days"),),
    "economic-frb_h15": (("fed-h15", "economic_frb_h15_input_days"),),
    "economic-cftc": _day_tables(
        "cftc-cot-jpy",
        "cftc-cot-sp500",
        "cftc-cot-ust10y",
    ),
    "economic-nikkei_indexes": _day_tables(
        "nikkei-pbr",
        "nikkei-per",
    ),
    "economic-yahoo": _day_tables(
        "yahoo-2516t",
        "yahoo-acwx",
        "yahoo-eem",
        "yahoo-gc-f",
        "yahoo-hg-f",
        "yahoo-move",
        "yahoo-rut",
        "yahoo-si-f",
        "yahoo-sox",
        "yahoo-stoxx600",
    ),
}


def has_day_input(group: str) -> bool:
    return group in _DAY_INPUTS


def export_day_input(source: Path, output: Path, *, group: str) -> None:
    """Range acquisition needs covered days and runs, not previous values.

    Keep empty days and the exact confirmation metadata; they are not synthetic
    receipts. Only newly fetched originals leave this disposable input.
    """
    inputs = _DAY_INPUTS[group]
    if output.exists():
        raise FileExistsError(output)
    with closing(store.open_read_only_connection(source)) as received:
        store.validate_current_schema(received)
        with closing(store.initialize_database(output)) as target, target:
            for source_id, table in inputs:
                target.execute(f"CREATE TABLE {table}(observed_at TEXT NOT NULL PRIMARY KEY)")  # nosec B608
                target.executemany(
                    f"INSERT INTO {table} VALUES (?)",  # nosec B608
                    received.execute(
                        "SELECT DISTINCT observed_at FROM economic_source_records "
                        "WHERE source_id=? ORDER BY observed_at",
                        (source_id,),
                    ),
                )
                for metadata in ("economic_source_runs", *store.CONFIRMATION_TABLES):
                    rows = received.execute(
                        f"SELECT * FROM {metadata} WHERE source_id=?",  # nosec B608
                        (source_id,),
                    )
                    placeholders = ",".join("?" for _ in rows.description or ())
                    target.executemany(
                        f"INSERT INTO {metadata} VALUES ({placeholders})",  # nosec B608
                        rows,
                    )


def covered_input_days(
    connection: sqlite3.Connection, source_id: str, first: date, last: date
) -> Iterator[date]:
    """Fixed-seed days supplement this execution's real, possibly empty receipts."""
    for inputs in _DAY_INPUTS.values():
        for source, table in inputs:
            if source != source_id:
                continue
            if connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
            ).fetchone():
                for (day,) in connection.execute(
                    f"SELECT observed_at FROM {table} WHERE observed_at BETWEEN ? AND ?",  # nosec B608
                    (first.isoformat(), last.isoformat()),
                ):
                    yield date.fromisoformat(day)


class IncompatiblePlanningInput(ValueError):
    """The retained planning data does not meet the current group contract."""


def validate_planning_input(path: Path, group: str) -> None:
    """Validate the existing v1 planning formats at their download boundary."""
    with closing(store.open_read_only_connection(path)) as connection:
        store.validate_current_schema(connection)
        if group == "economic-spglobal_pmi":
            info = connection.execute(f"PRAGMA table_info({PMI_INPUT_TABLE})").fetchall()  # nosec B608
            if tuple(row[1] for row in info) != PMI_INPUT_COLUMNS or tuple(
                row[1] for row in sorted(info, key=lambda row: row[5]) if row[5]
            ) != ("source_id", "request_key"):
                raise IncompatiblePlanningInput("invalid PMI acquisition input metadata table")
            if connection.execute("SELECT 1 FROM economic_source_documents LIMIT 1").fetchone():
                raise IncompatiblePlanningInput(
                    "PMI acquisition input must not contain document receipt bodies"
                )
            return
        inputs = _DAY_INPUTS[group]
        for _, table in inputs:
            info = connection.execute(f"PRAGMA table_info({table})").fetchall()  # nosec B608
            if len(info) != 1 or info[0][1] != "observed_at" or info[0][5] != 1:
                raise IncompatiblePlanningInput("invalid acquisition coverage table")
        for original in ("economic_source_records", "economic_source_documents"):
            if connection.execute(f"SELECT 1 FROM {original} LIMIT 1").fetchone():  # nosec B608
                raise IncompatiblePlanningInput(
                    "acquisition planning input must not contain original bodies"
                )
        sources = tuple(source for source, _ in inputs)
        placeholders = ",".join("?" for _ in sources)
        for metadata in ("economic_source_runs", *store.CONFIRMATION_TABLES):
            if connection.execute(
                f"SELECT 1 FROM {metadata} WHERE source_id NOT IN ({placeholders}) LIMIT 1",  # nosec B608
                sources,
            ).fetchone():
                raise IncompatiblePlanningInput(
                    "acquisition planning input contains another source"
                )


def same_scoped_input(previous: Path, current: Path, *, group: str) -> bool:
    """Compare verified disposable inputs without treating SQLite layout as data."""
    tables = (*store.RECEIPT_KEYS, *store.CONFIRMATION_TABLES)
    if group == "economic-spglobal_pmi":
        tables += (PMI_INPUT_TABLE,)
    else:
        tables += tuple(table for _, table in _DAY_INPUTS.get(group, ()))
    try:
        with (
            closing(store.open_read_only_connection(previous)) as old,
            closing(store.open_read_only_connection(current)) as new,
        ):
            schemas = []
            for connection in (old, new):
                store.validate_current_schema(connection)
                schema = tuple(
                    tuple(row)
                    for row in connection.execute(
                        "SELECT type, name, tbl_name, sql FROM sqlite_schema ORDER BY type, name"
                    )
                )
                if {row[1] for row in schema if row[0] == "table"} != set(tables):
                    return False
                schemas.append(schema)
            if schemas[0] != schemas[1]:
                return False
            for table in tables:
                # Names come only from the native/explicit planning contracts.
                # Order by primary-key column positions, not physical page or rowid order.
                primary_key = sorted(
                    (row[5], row[0] + 1)
                    for row in new.execute(f'PRAGMA table_info("{table}")')  # nosec B608
                    if row[5]
                )
                if not primary_key:
                    return False
                order = ",".join(str(position) for _, position in primary_key)
                query = f'SELECT * FROM "{table}" ORDER BY {order}'  # nosec B608
                for left, right in zip_longest(old.execute(query), new.execute(query)):
                    if (
                        left is None
                        or right is None
                        or any(
                            type(a) is not type(b) or a != b
                            for a, b in zip(left, right, strict=True)
                        )
                    ):
                        return False
            return True
    except (sqlite3.DatabaseError, store.EconomicSchemaError):
        # An unreadable or nonconforming input never establishes equivalence.
        return False
