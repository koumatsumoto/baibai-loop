"""Locate declared and read complete JPX bundles from an explicitly fixed Lake release."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta
from typing import cast

import duckdb

from baibai_engine.data_collection.providers.jpx.contract import JPX_SOURCE_BUNDLES_DDL
from baibai_engine.data_collection.providers.jpx.receipts import (
    JPXBundleError,
    JPXSourceBundle,
    _decode_manifest,
    read_complete_bundle,
)
from baibai_engine.data_collection.providers.jpx.snapshot_contracts import (
    JPX_SOURCE_BUNDLES,
    JPX_SOURCE_RESPONSES,
)
from baibai_engine.primitives.dates import add_months_clamped
from baibai_engine.storage.snapshots.contracts import LakeDataset
from baibai_engine.storage.snapshots.duck import LakeSession, lake_session
from baibai_engine.storage.snapshots.models import PartitionManifest
from baibai_engine.storage.snapshots.objects import LakeObjectCache
from baibai_engine.storage.snapshots.reader import (
    FixedRelease,
    LakeReadError,
    accepted_dataset,
    materialize_partitions,
    partition_period,
    selected_partitions,
)


def _bundle_rows(
    session: LakeSession,
    cache: LakeObjectCache,
    dataset: LakeDataset,
    partitions: tuple[PartitionManifest, ...],
    bundle_id: str,
) -> list[tuple[object, ...]]:
    paths = materialize_partitions(cache, dataset=dataset, partitions=partitions)
    if not paths:
        return []
    try:
        return session.connection.execute(
            "SELECT * FROM read_parquet($files, union_by_name=false, hive_partitioning=false) "
            "WHERE bundle_id=$bundle",
            {"files": [str(path) for path in paths], "bundle": bundle_id},
        ).fetchall()
    except duckdb.Error as error:
        raise LakeReadError("retained JPX bundle rows could not be read") from error


def _completed_header_time(header: tuple[object, ...], started_on: date) -> datetime:
    if header[6] is None:
        raise JPXBundleError("JPX bundle is incomplete")
    started = datetime.fromisoformat(str(header[3]))
    completed = datetime.fromisoformat(str(header[6]))
    if (
        started.utcoffset() != timedelta(0)
        or completed.utcoffset() != timedelta(0)
        or started.date() != started_on
        or completed < started
    ):
        raise JPXBundleError("invalid JPX bundle receipt clocks")
    return completed


def locate_fixed_financial_bundles(
    release: FixedRelease,
    cache: LakeObjectCache,
    *,
    resource_name: str,
    started_from: date,
    started_through: date,
    known_at: datetime,
) -> tuple[dict[str, str], ...]:
    """Find declared members of complete financial headers, never inspect response bodies."""
    if not resource_name.startswith("pdf:"):
        raise ValueError("one declared financial PDF resource name is required")
    if known_at.utcoffset() is None or started_from > started_through:
        raise ValueError("locating JPX headers requires a receipt cutoff and ordered UTC days")

    months = []
    first, last = started_from.replace(day=1), started_through.replace(day=1)
    month = first
    while True:
        months.append((month.year, month.month))
        if month == last:
            break
        month = add_months_clamped(month, 1)

    headers = accepted_dataset(release, JPX_SOURCE_BUNDLES)
    # Missing manifest months are not proof that the resource was absent.
    partitions = selected_partitions(release, headers.name, periods=months)
    paths = materialize_partitions(cache, dataset=headers, partitions=partitions)
    if not paths:
        return ()
    with lake_session() as session:
        try:
            rows = session.connection.execute(
                "SELECT * FROM read_parquet($files, union_by_name=false, hive_partitioning=false) "
                "WHERE collection_name='financial_statements' AND completed_at_utc IS NOT NULL "
                "AND started_on BETWEEN $first AND $last ORDER BY started_at_utc,bundle_id",
                {
                    "files": [str(path) for path in paths],
                    "first": started_from.isoformat(),
                    "last": started_through.isoformat(),
                },
            ).fetchall()
        except duckdb.Error as error:
            raise LakeReadError("retained JPX bundle headers could not be read") from error

    locations = []
    for header in rows:
        started_on = date.fromisoformat(str(header[4]))
        completed = _completed_header_time(header, started_on)
        if completed > known_at:
            continue
        expected = _decode_manifest(cast(str | None, header[5]))
        if expected is None:
            raise JPXBundleError("complete JPX header has no declared resources")
        if (url := dict(expected).get(resource_name)) is not None:
            locations.append(
                {
                    "bundle_id": str(header[0]),
                    "bundle_started_on": started_on.isoformat(),
                    "completed_at_utc": completed.isoformat(),
                    "declared_url": url,
                }
            )
    return tuple(locations)


def read_fixed_complete_bundle(
    release: FixedRelease,
    cache: LakeObjectCache,
    *,
    bundle_id: str,
    started_on: date,
    known_at: datetime,
) -> JPXSourceBundle:
    """Load only the named header month and its recorded response months.

    Use the native receipt owner for the exact member, body and clock validation.
    The SQLite staging of these few rows is in memory, never a new Market copy.
    """
    headers = accepted_dataset(release, JPX_SOURCE_BUNDLES)
    responses = accepted_dataset(release, JPX_SOURCE_RESPONSES)
    first = (started_on.year, started_on.month)
    with lake_session() as session:
        header_rows = _bundle_rows(
            session,
            cache,
            headers,
            selected_partitions(release, headers.name, periods=(first,)),
            bundle_id,
        )
        if len(header_rows) != 1 or header_rows[0][4] != started_on.isoformat():
            raise JPXBundleError("JPX bundle is not uniquely retained on the named UTC start day")
        header = header_rows[0]
        completed = _completed_header_time(header, started_on)
        if completed > known_at:
            raise JPXBundleError("JPX bundle completed after the research cutoff")
        last = (completed.year, completed.month)
        response_parts = tuple(
            part
            for part in release.dataset_manifest(responses.name).partitions
            if first <= partition_period(part, responses.partition_by) <= last
        )
        response_rows = _bundle_rows(session, cache, responses, response_parts, bundle_id)
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.executescript(JPX_SOURCE_BUNDLES_DDL)
        connection.execute("INSERT INTO jpx_source_bundles VALUES (?, ?, ?, ?, ?, ?, ?)", header)
        connection.executemany(
            "INSERT INTO jpx_source_responses VALUES (?, ?, ?, ?, ?, ?, ?)", response_rows
        )
        return read_complete_bundle(connection, bundle_id)
