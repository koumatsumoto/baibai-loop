"""Finite historical v58 fixtures for historical immutable physical reader coverage.

No current application reader or writer can select this schema. The fixture
only reconstructs old stored rows and immutable physical objects; it is not
an obsolete source import/publication pipeline.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing

from baibai_engine.data_collection.receipts.public_pages.contract import (
    EQUITY_WEB_RECEIPT_HEADERS_DDL,
    EQUITY_WEB_SOURCE_RESPONSES_DDL,
)
from baibai_engine.data_collection.receipts.public_pages.receipts import (
    insert_response,
    validate_response,
)
from baibai_engine.storage.snapshots import writer
from baibai_engine.storage.sqlite.source_cache import schema
from baibai_jobs.publication import policy, snapshot_release
from baibai_jobs.publication.datasets import LAKE_DATASETS

LEGACY_CATALOG = {
    name: dataset for name, dataset in LAKE_DATASETS.items() if name != "equity_web.receipt_headers"
}


def legacy_market_schema(monkeypatch, *, datasets=None) -> None:
    # Only for finite historical Parquet fixture construction; no current
    # reader is altered to accept this obsolete full-body Market.
    legacy_sql = schema._SCHEMA_SQL.replace(
        EQUITY_WEB_RECEIPT_HEADERS_DDL, EQUITY_WEB_SOURCE_RESPONSES_DDL
    )
    monkeypatch.setattr(schema, "SQLITE_SCHEMA_VERSION", 58)
    monkeypatch.setattr(writer, "SQLITE_SCHEMA_VERSION", 58)
    monkeypatch.setattr(schema, "_SCHEMA_SQL", legacy_sql)
    monkeypatch.setattr(snapshot_release, "LAKE_DATASETS", LEGACY_CATALOG)
    old_policy = policy.PRODUCTION_RELEASE_POLICY.model_copy(
        update={
            "native_receipt_owner": False,
            "datasets": tuple(
                item
                for item in policy.PRODUCTION_RELEASE_POLICY.datasets
                if item.dataset in LEGACY_CATALOG and (datasets is None or item.dataset in datasets)
            ),
        }
    )
    monkeypatch.setattr(policy, "PRODUCTION_RELEASE_POLICY", old_policy)


def seed_legacy_responses(path, responses) -> int:
    """Seed finite original physical rows into a deliberately historical fixture."""
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=rw", uri=True)) as conn, conn:
        if conn.execute("PRAGMA user_version").fetchone() != (58,):
            raise ValueError("historical receipt fixture requires v58")
        conn.execute("PRAGMA foreign_keys=ON")
        for response in sorted(responses, key=lambda item: item.role == "iframe"):
            validate_response(response)
            insert_response(conn, response)
    return len(responses)
