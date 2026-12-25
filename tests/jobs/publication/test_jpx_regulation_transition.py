"""Only an explicit fixed predecessor can transition the disposable daily Market."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing, nullcontext
from datetime import UTC, date, datetime

import pytest
from tests.helpers.lake_policy import narrow_release_policy
from tests.helpers.lake_release import market_store
from tests.helpers.model_generation import publish_machine_generation
from tests.helpers.r2_store import MemoryR2Store
from tests.helpers.screening_sqlite import add_source_coverage

from baibai_engine.machine_analysis.observations.disclosures.snapshot_contracts import (
    JPX_REGULATION_FLAGS,
    JPX_REGULATION_FLAGS_V1,
)
from baibai_engine.storage.snapshots import writer
from baibai_engine.storage.snapshots.keys import current_release_pointer_key
from baibai_engine.storage.snapshots.models import canonical_lake_model_bytes
from baibai_engine.storage.snapshots.objects import LocalMirrorSource
from baibai_engine.storage.snapshots.release import (
    LakeReleasePointer,
    MachineMember,
    MachineMembers,
    create_release,
    machine_member_key,
)
from baibai_engine.storage.snapshots.sources import sha256_file
from baibai_engine.storage.sqlite.source_cache.lake_origin import (
    LakeStoreOrigin,
    read_lake_store_origin,
    write_lake_store_origin,
)
from baibai_engine.storage.sqlite.source_cache.schema import SQLITE_SCHEMA_VERSION, open_connection
from baibai_jobs.integration.workflow_inputs import (
    WorkflowInputError,
    validate_jpx_regulation_transition,
)
from baibai_jobs.publication import machine_pull, snapshot_write_cli
from baibai_jobs.publication.datasets import LAKE_DATASETS
from baibai_jobs.publication.lease import _save_handle, acquire
from baibai_jobs.publication.policy import release_policy_for_profile

AT = datetime(2026, 12, 25, tzinfo=UTC)
DAY = "2026-12-25"
KEY = JPX_REGULATION_FLAGS.name
OLD_ROW = (DAY, "整理銘柄", "1301", "整理銘柄", AT.isoformat())


def _fixture(tmp_path, monkeypatch, *, wrong_shape=False, wrong_runs=False):
    datasets = ("jquants.daily_bars", "jquants.market_calendar", "edinet.metrics", KEY)
    narrow_release_policy(monkeypatch, datasets=datasets)
    source = market_store(
        tmp_path / "source.sqlite", daily_bars=(("1301", DAY, 100, 1000),), short_sale_reports=()
    )
    catalog = {name: LAKE_DATASETS[name] for name in datasets}
    catalog[KEY] = JPX_REGULATION_FLAGS_V1
    with closing(sqlite3.connect(source)) as db, db:
        db.execute(
            "INSERT INTO edinet_metrics(asof_date,ticker,fcf_ttm) VALUES(?,'1301',7)", (DAY,)
        )
        db.execute("INSERT INTO jquants_market_calendar VALUES(?,'1')", (DAY,))
        add_source_coverage(
            db,
            source="jquants_market_calendar",
            coverage_key="complete-calendar",
            min_date=DAY,
            max_date=DAY,
            record_count=1,
        )
        old_names = {col.name for col in JPX_REGULATION_FLAGS_V1.columns}
        for column in JPX_REGULATION_FLAGS.columns:
            if column.name not in old_names:
                db.execute(f'ALTER TABLE jpx_regulation_flags DROP COLUMN "{column.name}"')
        db.execute("INSERT INTO jpx_regulation_flags VALUES(?,?,?,?,?)", OLD_ROW)
        db.execute("PRAGMA user_version=55")
    mirror = tmp_path / "mirror"
    with monkeypatch.context() as exporter:
        exporter.setattr(writer, "SQLITE_SCHEMA_VERSION", 55)
        with writer.sealed_sqlite_snapshot(sqlite_path=source, mirror_root=mirror) as sealed:
            manifests = {
                name: writer.export_dataset_snapshot(
                    dataset=dataset,
                    source_snapshot=sealed,
                    mirror_root=mirror,
                    producer_git_commit="a" * 40,
                    created_at=AT,
                )
                for name, dataset in catalog.items()
            }
    path, release = create_release(
        catalog=catalog,
        policy=release_policy_for_profile("production"),
        dataset_manifest_paths=[report.manifest_path for report in manifests.values()],
        mirror_root=mirror,
        created_at=AT,
        release_id="jpx-regulation-v1",
    )
    pointer = LakeReleasePointer(
        release_id=release.release_id,
        manifest_key=path.relative_to(mirror).as_posix(),
        manifest_sha256=sha256_file(path),
    )
    with closing(sqlite3.connect(source)) as db, db:
        write_lake_store_origin(db, LakeStoreOrigin(pointer.release_id, pointer.manifest_sha256))
        for table in (
            "edinet_metrics",
            "jquants_daily_bars",
            "jquants_market_calendar",
            "jpx_regulation_flags",
        ):
            db.execute(f"DELETE FROM {table}")
        if wrong_shape:
            db.execute("ALTER TABLE jpx_regulation_flags ADD COLUMN foreign_operand TEXT")
        coverage = db.execute("SELECT * FROM source_coverage").fetchall()
    runs_source = tmp_path / "source-runs.sqlite"
    publish_machine_generation(
        runs_source,
        release_id="wrong" if wrong_runs else pointer.release_id,
        release_sha256=pointer.manifest_sha256,
        as_of=date.fromisoformat(DAY),
    )
    store = MemoryR2Store()
    members = {}
    for role, file in (("market", source), ("runs", runs_source)):
        key = machine_member_key("a" * 32, role)
        body = file.read_bytes()
        store.store_object(key, body, content_type="application/vnd.sqlite3")
        members[role] = MachineMember(key=key, etag=store.values[key].etag, size=len(body))
    pointer = pointer.model_copy(
        update={"pointer_version": 2, "machine": MachineMembers(**members)}
    )
    store.store_object(current_release_pointer_key(), canonical_lake_model_bytes(pointer))
    handle, _ = acquire(store, "daily")
    handle_path = tmp_path / "lease.json"
    _save_handle(handle_path, handle)
    monkeypatch.setattr(machine_pull, "Boto3R2Store", lambda **_: store)
    monkeypatch.setattr(
        machine_pull, "open_lake_source", lambda **_: nullcontext(LocalMirrorSource(mirror))
    )
    monkeypatch.setattr(
        snapshot_write_cli, "prefetching_hydration_cache", lambda cache, **_: nullcontext(cache)
    )
    market, runs = tmp_path / "work/market.sqlite", tmp_path / "work/runs.sqlite"
    common = ["--market", str(market), "--mirror", str(mirror), "--bucket", "fake-stores"]
    daily = ["--lease-handle", str(handle_path)]
    return (
        store,
        pointer,
        market,
        runs,
        common,
        daily,
        source,
        runs_source,
        coverage,
        mirror,
        manifests,
    )


def test_transition_rehydrates_verified_old_row_with_no_invented_evidence(
    tmp_path, monkeypatch, capsys
):
    (
        store,
        pointer,
        market,
        runs,
        common,
        daily,
        source,
        runs_source,
        coverage,
        mirror,
        manifests,
    ) = _fixture(tmp_path, monkeypatch)
    before = dict(store.values)
    source_before, runs_before = source.read_bytes(), runs_source.read_bytes()
    pull = ["pull", "--mode", "daily", "--runs", str(runs), *common, *daily]
    monkeypatch.delenv("JPX_REGULATION_TRANSITION", raising=False)
    assert machine_pull.main(pull) == 1
    assert not market.exists()
    monkeypatch.setenv("JPX_REGULATION_TRANSITION", pointer.manifest_sha256)
    assert machine_pull.main(["pull", "--mode", "full", "--runs", str(runs), *common]) == 1
    assert machine_pull.main(["pull", "--mode", "portfolio", *common]) == 1
    capsys.readouterr()
    assert machine_pull.main(pull) == 0
    assert (
        json.loads(capsys.readouterr().out)["jpx_regulation_transition"]
        == "Market55/JPX-v1-to-Market56/JPX-v2"
    )
    assert runs.read_bytes() == runs_before
    with closing(open_connection(market)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == SQLITE_SCHEMA_VERSION == 56
        assert db.execute("SELECT * FROM jpx_regulation_flags").fetchall() == []
        assert db.execute("SELECT * FROM source_coverage").fetchall() == coverage
    old_origin = LakeStoreOrigin(pointer.release_id, pointer.manifest_sha256)
    assert read_lake_store_origin(market) == old_origin
    copied = market.read_bytes()
    monkeypatch.delenv("JPX_REGULATION_TRANSITION")
    assert machine_pull.main(["hydrate-daily", *common, *daily]) == 1
    assert market.read_bytes() == copied
    monkeypatch.setenv("JPX_REGULATION_TRANSITION", pointer.manifest_sha256)
    saved_pointer = store.values.pop(current_release_pointer_key())
    assert machine_pull.main(["hydrate-daily", *common, *daily]) == 1
    assert market.read_bytes() == copied
    store.values[current_release_pointer_key()] = saved_pointer
    assert machine_pull.main(["hydrate-daily", *common, *daily]) == 0
    with closing(open_connection(market)) as db:
        assert db.execute("SELECT * FROM jpx_regulation_flags").fetchall() == [
            (*OLD_ROW, None, None, None, None, None, None)
        ]
        assert db.execute("SELECT ticker,fcf_ttm FROM edinet_metrics").fetchall() == [("1301", 7)]
        assert db.execute("SELECT * FROM source_coverage").fetchall() == coverage
    assert store.values == before
    assert source.read_bytes() == source_before
    assert runs_source.read_bytes() == runs_before
    old = manifests[KEY].manifest
    with writer.sealed_sqlite_snapshot(sqlite_path=market, mirror_root=mirror) as sealed:
        new = writer.export_dataset_snapshot(
            dataset=JPX_REGULATION_FLAGS,
            source_snapshot=sealed,
            mirror_root=mirror,
            producer_git_commit="b" * 40,
            created_at=AT,
            previous=old,
        )
    assert new.manifest.contract_version == 2
    assert new.manifest.totals.rows == old.totals.rows == 1
    old_keys = {obj.key for part in old.partitions for obj in part.objects}
    new_keys = {obj.key for part in new.manifest.partitions for obj in part.objects}
    assert old_keys.isdisjoint(new_keys)
    assert all((mirror / key).is_file() for key in old_keys)


@pytest.mark.parametrize("case", ["wrong-pin", "wrong-shape", "wrong-runs"])
def test_transition_rejects_mismatched_predecessor_without_replacing_pair(
    tmp_path, monkeypatch, capsys, case
):
    store, pointer, market, runs, common, daily, *_ = _fixture(
        tmp_path, monkeypatch, wrong_shape=case == "wrong-shape", wrong_runs=case == "wrong-runs"
    )
    market.parent.mkdir()
    market.write_bytes(b"prior Market")
    runs.write_bytes(b"prior Runs")
    before = dict(store.values)
    monkeypatch.setenv(
        "JPX_REGULATION_TRANSITION", "a" * 64 if case == "wrong-pin" else pointer.manifest_sha256
    )
    assert machine_pull.main(["pull", "--mode", "daily", "--runs", str(runs), *common, *daily]) == 1
    assert market.read_bytes() == b"prior Market"
    assert runs.read_bytes() == b"prior Runs"
    assert store.values == before
    assert "machine pull stopped" in capsys.readouterr().err


@pytest.mark.parametrize("value", ["a" * 63, "A" * 64, "abc\n"])
def test_invalid_predecessor_pin_is_refused_before_credentials(value):
    with pytest.raises(WorkflowInputError, match="SHA-256"):
        validate_jpx_regulation_transition(value)
    with pytest.raises(WorkflowInputError, match="SHA-256"):
        validate_jpx_regulation_transition("a" * 64, edinet_acceptance="not both")
    validate_jpx_regulation_transition("a" * 64)
