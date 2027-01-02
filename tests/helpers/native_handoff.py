"""経済原受領の有限handoffを作る合成fixture。実storeを参照しない。"""

import json
import tempfile
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from baibai_engine.data_collection.acquisition.policy import (
    explicit_recovery_ranges,
    recovery_ranges,
)
from baibai_engine.data_collection.receipts.native_sources import store as native_store
from baibai_engine.data_collection.receipts.native_sources.handoff import (
    accept_rechecks,
    export_receipts,
)
from baibai_jobs.acquisition import source_inputs
from baibai_jobs.acquisition.economic_staging import save_fred_handoff, save_handoff
from baibai_jobs.integration.native_source_merge import merge_stores, verify_stores
from tests.helpers.r2_store import MemoryR2Store


def stage(
    store, directory, stage_id, group="boj", *, started_at="2026-10-24T07:43:00+00:00", value=None
):
    directory.mkdir()
    from datetime import date, datetime

    from baibai_engine.data_collection.receipts.native_sources.records import store_snapshot

    with closing(native_store.initialize_database(directory / "receipts.sqlite")) as conn, conn:
        if value is not None:
            store_snapshot(
                conn,
                source_id="fred-payems",
                observed_at=date(2026, 10, 24),
                fetched_at=datetime.fromisoformat(started_at),
                records=[{"value": value}],
            )
    (directory / "result.json").write_text(
        json.dumps(
            {
                "group": group,
                "asof": "2026-10-24",
                "started_at": started_at,
                "sources": [{"source_id": "fred-payems", "status": "ok"}]
                if value is not None
                else [],
            }
        )
    )
    save_test_handoff(store, stage_id, directory, group)


def save_test_handoff(store, stage_id, directory, group):
    if group == "fred_csv":
        # Some reader fixtures deliberately prepare invalid provider scope.
        save_fred_handoff(store, stage_id, directory, validate_packet=lambda _: None)
        return stage_id
    return save_handoff(store, stage_id, directory)


def integrate_economic(store, work, database, asof):
    from baibai_jobs.integration.economic_sources import integrate
    from baibai_jobs.publication.lease import _save_handle, acquire, release

    store.store_object("indicators.sqlite", database.read_bytes())
    handle, _ = acquire(store, "daily")
    work.mkdir(parents=True, exist_ok=True)
    lease = work / "lease.json"
    _save_handle(lease, handle)
    output = work / "output.sqlite"
    try:
        report = integrate(store, work, database=output, asof=asof, lease_handle=lease)
        output.replace(database)
        return report
    finally:
        release(store, handle)


def receipt_state(path):
    with closing(native_store.open_read_only_connection(path)) as connection:
        return {
            table: sorted(tuple(row) for row in connection.execute(f"SELECT * FROM {table}"))
            for table in (*native_store.RECEIPT_KEYS, *native_store.CONFIRMATION_TABLES)
        }


def recovery_plans(path, sources, day):
    with closing(native_store.open_read_only_connection(path)) as connection:
        return {
            item.source_id: (
                recovery_ranges(connection, item, day),
                explicit_recovery_ranges(connection, item, day),
            )
            for item in sources
        }


def accept_and_merge(raw, canonical, accepted):
    result = accept_rechecks(raw, canonical, accepted)
    merge_stores(accepted, canonical)
    verify_stores(accepted, canonical)
    return result


def publish_fixture_input(store, *, economic, identity, asof, generations, group):
    """Publish a real scoped seed in a synthetic store, without exercising the lease."""
    with tempfile.TemporaryDirectory(prefix="fixture-input-", dir=economic.parent) as readback:
        return source_inputs.publish_input(
            source_inputs.GuardedInputStore(store, lambda: None),
            economic=economic,
            identity=identity,
            asof=asof,
            generations=generations,
            group=group,
            economic_readback=Path(readback),
        )


def prepare_acquisition_input(directory, canonical, mode, *, group, sources, day):
    """実発行する省容量入力と、同じ原本から直接作る比較用の全行入力を区別する。"""
    database = directory / "input.sqlite"
    before = canonical.read_bytes()
    if mode == "full":
        export_receipts(
            canonical,
            database,
            source_ids=[item.source_id for item in sources],
            since=datetime.min.replace(tzinfo=UTC),
        )
    else:
        assert mode == "planning"
        remote = MemoryR2Store()
        generations = {"economic_etag": "fixed-seed"}
        stage = publish_fixture_input(
            remote,
            economic=canonical,
            identity="fixed",
            asof=day,
            generations=generations,
            group=group,
        )
        assert stage == f"{group}-fixed"
        report = source_inputs.load_input(remote, group, database, directory / "loaded")
        assert report["canonical_generations"] == generations
        current, original = receipt_state(database), receipt_state(canonical)
        assert not current["economic_source_records"]
        assert not current["economic_source_documents"]
        for table in ("economic_source_runs", *native_store.CONFIRMATION_TABLES):
            assert current[table] == original[table]
    assert canonical.read_bytes() == before
    assert recovery_plans(database, sources, day) == recovery_plans(canonical, sources, day)
    return database
