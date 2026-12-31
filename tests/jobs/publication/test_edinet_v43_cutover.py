"""Finite controls for the temporary one-use schema cutover.

The real old native v60/v8→v61/v9 integration is also rehearsed independently
with the pinned old checkout and a full original receipt window.
"""

import hashlib
import json
import runpy
import sqlite3
from contextlib import closing
from datetime import date
from pathlib import Path

import pytest
from tests.helpers.lake_release import market_store
from tests.helpers.model_generation import publish_machine_generation
from tests.helpers.r2_store import MemoryR2Store

from baibai_engine.storage.snapshots.keys import current_release_pointer_key, release_manifest_key
from baibai_engine.storage.snapshots.release import (
    LakeReleasePointer,
    MachineMember,
    MachineMembers,
)
from baibai_engine.storage.snapshots.sources import sha256_file
from baibai_engine.storage.sqlite.snapshot import validate_snapshot
from baibai_engine.storage.sqlite.source_cache.lake_origin import (
    LakeStoreOrigin,
    write_lake_store_origin,
)
from baibai_jobs.publication.snapshot_release import read_pointer_snapshot

SCRIPT = Path("jobs/scripts/edinet_v43_cutover.py")
CUTOVER = runpy.run_path(str(SCRIPT))
HEAD = current_release_pointer_key()


@pytest.fixture
def scratch(tmp_path):
    # Construct the old *physical* table shape for these narrow new-code
    # transaction controls. Actual old reader/policy proof runs separately.
    origin = LakeStoreOrigin("v42-incumbent", "a" * 64)
    market = market_store(tmp_path / "market.sqlite")
    with closing(sqlite3.connect(market)) as db, db:
        write_lake_store_origin(db, origin)
        db.execute("ALTER TABLE edinet_metrics DROP COLUMN reported_cash_currency_contrast")
        db.execute("PRAGMA user_version=60")
    runs = tmp_path / "runs.sqlite"
    publish_machine_generation(
        runs,
        release_id=origin.release_id,
        release_sha256=origin.release_manifest_sha256,
        as_of=date(2026, 8, 7),
    )
    store = MemoryR2Store()
    members = {}
    publication = "1" * 32
    for role, path in (("market", market), ("runs", runs)):
        key = f"machine/payloads/{publication}/{role}.sqlite"
        store.store_object(key, path.read_bytes())
        remote = store.head(key)
        assert remote is not None
        members[role] = MachineMember(key=key, etag=remote.etag, size=path.stat().st_size)
    pointer = LakeReleasePointer(
        pointer_version=2,
        release_id=origin.release_id,
        manifest_key=release_manifest_key(release_id=origin.release_id),
        manifest_sha256=origin.release_manifest_sha256,
        machine=MachineMembers(**members),
    )
    store.store_object(HEAD, pointer.model_dump_json().encode())
    current = read_pointer_snapshot(store)
    raw = json.dumps(
        {
            "as_of": "2026-08-07",
            "extractor_revision": CUTOVER["NEW_REVISION"],
            "list_sha256": "b" * 64,
            "archive_sha256": "c" * 64,
            "samples": [
                {
                    "ticker": "7203",
                    "source_doc_id": "S100TEST",
                    "source_document_revision": "d" * 64,
                    "archive_sha256": "e" * 64,
                    "metric_sha256": "f" * 64,
                }
            ],
        }
    )
    plan = "fixed plan"
    proof = {
        "status": "verified",
        "old_schema": 60,
        "new_revision": CUTOVER["NEW_REVISION"],
        "origin": {
            "release_id": origin.release_id,
            "release_manifest_sha256": origin.release_manifest_sha256,
        },
        "pointer_etag": current.precondition.etag,
        "pointer_sha256": hashlib.sha256(current.payload).hexdigest(),
        "market_sha256": sha256_file(market),
        "runs_sha256": sha256_file(runs),
        "plan_sha256": hashlib.sha256(plan.encode()).hexdigest(),
        "conditions_sha256": hashlib.sha256(raw.encode()).hexdigest(),
    }
    return store, dict(
        market=market, runs=runs, plan=plan, raw_conditions=raw, origin=origin, proof=proof
    )


def test_transform_preserves_pair_and_rolls_back_late(scratch):
    store, args = scratch
    market = args["market"]
    original = market.read_bytes()
    previous = read_pointer_snapshot(store)
    before_runs = args["runs"].read_bytes()
    calls = 0

    def fail_before_commit():
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("late lease failure")

    with pytest.raises(RuntimeError, match="late lease failure"):
        CUTOVER["transform"](store, **args, while_held=fail_before_commit)
    assert market.read_bytes() == original
    assert validate_snapshot(market, full_integrity=True) == 60
    result = CUTOVER["transform"](store, **args, while_held=lambda: None)
    assert result["preserved_tables"] == 36
    assert validate_snapshot(market, full_integrity=True) == 61
    assert args["runs"].read_bytes() == before_runs
    assert read_pointer_snapshot(store) == previous
    assert not store.put_keys
    assert not store.delete_keys


@pytest.mark.parametrize(
    "field", ["market_sha256", "runs_sha256", "pointer_sha256", "conditions_sha256", "plan_sha256"]
)
def test_transform_rejects_stale_proof_before_change(scratch, field):
    store, args = scratch
    before = args["market"].read_bytes()
    proof = {**args["proof"], field: "0" * 64}
    with pytest.raises(ValueError, match="no longer proves"):
        CUTOVER["transform"](store, **{**args, "proof": proof}, while_held=lambda: None)
    assert args["market"].read_bytes() == before
    assert not store.put_keys
    assert not store.delete_keys
