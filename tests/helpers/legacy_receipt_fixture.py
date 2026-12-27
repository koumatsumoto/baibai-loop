"""Finite historical v58 fixtures for proving the one-time storage transition.

No current application reader or writer can select this schema. The fixture
only reconstructs old stored rows and immutable physical objects; it is not
an obsolete source import/publication pipeline.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing

from baibai_engine.data_collection.receipts.public_pages.receipts import (
    insert_response,
    validate_response,
)
from baibai_engine.storage.snapshots import transfer, writer
from baibai_engine.storage.sqlite.source_cache import schema
from baibai_jobs.publication import machine_pull, policy, snapshot_release, snapshot_write_cli
from baibai_jobs.publication.datasets import RECEIPT_STORAGE_LEGACY_DATASETS


def legacy_market_schema(monkeypatch, *, datasets=None) -> None:
    for module in (schema, writer, transfer, machine_pull):
        monkeypatch.setattr(
            module, "SQLITE_SCHEMA_VERSION", schema.RECEIPT_STORAGE_LEGACY_SCHEMA_VERSION
        )
    monkeypatch.setattr(schema, "_SCHEMA_SQL", schema._RECEIPT_STORAGE_LEGACY_SQL)
    monkeypatch.setattr(schema, "_REQUIRED_INDEX_NAMES", schema._RECEIPT_STORAGE_LEGACY_INDEX_NAMES)
    for module in (snapshot_write_cli, snapshot_release, machine_pull):
        monkeypatch.setattr(module, "LAKE_DATASETS", RECEIPT_STORAGE_LEGACY_DATASETS)
    old_policy = policy.RECEIPT_STORAGE_LEGACY_POLICY
    if datasets is not None:
        old_policy = old_policy.model_copy(
            update={
                "datasets": tuple(item for item in old_policy.datasets if item.dataset in datasets)
            }
        )
    monkeypatch.setattr(policy, "PRODUCTION_RELEASE_POLICY", old_policy)
    schema.transfer_schema_shape.cache_clear()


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
