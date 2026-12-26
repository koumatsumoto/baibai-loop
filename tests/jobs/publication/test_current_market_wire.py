"""Current Market admits only the current derived EDINET contract."""

import json
import sqlite3
from collections import Counter
from contextlib import closing, nullcontext
from dataclasses import replace
from datetime import UTC, date, datetime

import pytest
from tests.helpers.lake_policy import narrow_release_policy
from tests.helpers.lake_release import market_store
from tests.helpers.model_generation import publish_machine_generation
from tests.helpers.r2_store import MemoryR2Store
from tests.helpers.screening_sqlite import add_source_coverage

from baibai_engine.storage.snapshots import writer
from baibai_engine.storage.snapshots.keys import current_release_pointer_key, dataset_manifest_key
from baibai_engine.storage.snapshots.models import canonical_lake_model_bytes
from baibai_engine.storage.snapshots.objects import LocalMirrorSource
from baibai_engine.storage.snapshots.reader import LakeReadError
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
from baibai_jobs.publication import machine_pull, snapshot_write_cli
from baibai_jobs.publication.datasets import LAKE_DATASETS
from baibai_jobs.publication.lease import _save_handle, acquire
from baibai_jobs.publication.machine_pull import pull_current_machine
from baibai_jobs.publication.policy import release_policy_for_profile
from baibai_jobs.publication.snapshot_cli import main as snapshot_cli
from baibai_jobs.publication.snapshot_write_cli import main

METRICS = "edinet.metrics"
PORTFOLIO = ("jquants.daily_bars", "jquants.market_calendar")
AT = datetime(2026, 1, 6, tzinfo=UTC)
DAY = "2026-01-05"


def _publish_fixture(tmp_path, monkeypatch, *, archived, archived_version=6):
    datasets = (*PORTFOLIO, METRICS)
    narrow_release_policy(monkeypatch, datasets=datasets)
    source = market_store(
        tmp_path / "source.sqlite", daily_bars=(("1301", DAY, 100, 1000),), short_sale_reports=()
    )
    current = LAKE_DATASETS[METRICS]
    # A synthetic obsolete wire is test-only; no production reader for it.
    previous_column_count = current.contract_version - archived_version
    metrics = replace(
        current, contract_version=archived_version, columns=current.columns[:-previous_column_count]
    )
    catalog = {name: LAKE_DATASETS[name] for name in datasets}
    version = SQLITE_SCHEMA_VERSION
    with closing(sqlite3.connect(source)) as connection, connection:
        connection.execute(
            "INSERT INTO edinet_metrics(asof_date,ticker,fcf_ttm) VALUES(?,'1301',7)", (DAY,)
        )
        connection.execute("INSERT INTO jquants_market_calendar VALUES(?,'1')", (DAY,))
        add_source_coverage(
            connection,
            source="jquants_market_calendar",
            coverage_key="complete-calendar",
            min_date=DAY,
            max_date=DAY,
            record_count=1,
        )
        if archived:
            catalog[METRICS] = metrics
            version -= previous_column_count
            connection.execute(f"PRAGMA user_version={version}")
            names = {column.name for column in metrics.columns}
            for column in current.columns:
                if column.name not in names:
                    connection.execute(f'ALTER TABLE edinet_metrics DROP COLUMN "{column.name}"')
    mirror = tmp_path / "mirror"
    with monkeypatch.context() as exporter:
        exporter.setattr(writer, "SQLITE_SCHEMA_VERSION", version)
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
        release_id="wire-fixture",
    )
    pointer = LakeReleasePointer(
        release_id=release.release_id,
        manifest_key=path.relative_to(mirror).as_posix(),
        manifest_sha256=sha256_file(path),
    )
    current_path = mirror / current_release_pointer_key()
    current_path.parent.mkdir(parents=True, exist_ok=True)
    current_path.write_bytes(canonical_lake_model_bytes(pointer))
    return mirror, pointer, manifests


def _target(path, pointer):
    with closing(open_connection(path)) as connection, connection:
        write_lake_store_origin(
            connection, LakeStoreOrigin(pointer.release_id, pointer.manifest_sha256)
        )
    return path


def _command(mode, mirror, target, *options):
    return main([mode, "--mirror", str(mirror), "--store", str(target), *options])


def _pinned(pointer):
    return ("--release", pointer.release_id, "--manifest-sha256", pointer.manifest_sha256)


def _metrics(path):
    with closing(sqlite3.connect(path)) as connection:
        return (
            connection.execute("PRAGMA user_version").fetchone()[0],
            connection.execute("SELECT ticker,fcf_ttm FROM edinet_metrics").fetchall(),
        )


@pytest.mark.parametrize("archived", [True, False], ids=["archived", "current"])
@pytest.mark.parametrize(
    ("mode", "transfer", "checks"),
    [
        ("hydrate", False, 3),
        ("hydrate-for-daily", False, 3),
        ("dehydrate", False, 2),
        ("dehydrate", True, 2),
    ],
)
def test_implicit_market_requires_current_wire_before_mutation(
    tmp_path, monkeypatch, capsys, archived, mode, transfer, checks
):
    mirror, pointer, manifests = _publish_fixture(tmp_path, monkeypatch, archived=archived)
    working = _target(tmp_path / "market.sqlite", pointer)
    if mode == "dehydrate":
        if archived:
            with closing(open_connection(working)) as connection, connection:
                connection.execute(
                    "INSERT INTO edinet_metrics(asof_date,ticker,fcf_ttm) VALUES(?,'1301',7)",
                    (DAY,),
                )
        else:
            assert _command("hydrate", mirror, working, *_pinned(pointer)) == 0
        # Stripping published SQLite rows requires the manifest, not a DuckDB session.
        monkeypatch.setenv("BAIBAI_LAKE_QUERY_PROFILE", "unavailable")
    target = working
    options = ()
    if transfer:
        target = tmp_path / "incoming.sqlite"
        target.write_bytes(b"previous transfer")
        options = ("--source", str(working))
    before, source_before = target.read_bytes(), working.read_bytes()
    capsys.readouterr()
    read = LocalMirrorSource.read_bytes
    reads = Counter()

    def traced(source, key):
        reads[key] += 1
        return read(source, key)

    monkeypatch.setattr(LocalMirrorSource, "read_bytes", traced)
    result = _command(mode, mirror, target, *options)
    output = capsys.readouterr()
    keys = {
        current_release_pointer_key(),
        pointer.manifest_key,
        *(
            dataset_manifest_key(dataset=name, build_id=report.manifest.build_id)
            for name, report in manifests.items()
        ),
    }
    if archived:
        assert result == 1
        assert output.out == ""
        assert "this reader accepts only v7" in output.err
        assert target.read_bytes() == before
        assert working.read_bytes() == source_before
        assert reads == dict.fromkeys(keys, 1)
    else:
        assert result == 0
        assert json.loads(output.out)["release_id"] == pointer.release_id
        assert _metrics(target) == (
            SQLITE_SCHEMA_VERSION,
            [] if mode == "dehydrate" else [("1301", 7)],
        )
        assert read_lake_store_origin(target) == LakeStoreOrigin(
            pointer.release_id, pointer.manifest_sha256
        )
        assert reads == dict.fromkeys(keys, checks)
        if transfer:
            assert working.read_bytes() == source_before


def test_explicit_pin_cannot_restore_obsolete_derived_edinet_wire(tmp_path, monkeypatch, capsys):
    mirror, pointer, manifests = _publish_fixture(tmp_path, monkeypatch, archived=True)
    (mirror / current_release_pointer_key()).write_bytes(b"intentionally unreadable current")
    target = _target(tmp_path / "local-copy.sqlite", pointer)
    pin = _pinned(pointer)
    obj = manifests[METRICS].manifest.partitions[0].objects[0]
    before = target.read_bytes()
    assert _command("hydrate", mirror, target, *pin) == 1
    assert "this reader accepts only v7" in capsys.readouterr().err
    assert target.read_bytes() == before
    assert _command("dehydrate", mirror, target, *pin) == 1
    assert "this reader accepts only v7" in capsys.readouterr().err
    assert target.read_bytes() == before
    assert sha256_file(mirror / obj.key) == obj.sha256
    assert sha256_file(mirror / pointer.manifest_key) == pointer.manifest_sha256


def test_portfolio_current_does_not_need_edinet_objects(tmp_path, monkeypatch, capsys):
    mirror, pointer, manifests = _publish_fixture(tmp_path, monkeypatch, archived=False)
    target = _target(tmp_path / "portfolio.sqlite", pointer)
    obj = manifests[METRICS].manifest.partitions[0].objects[0]
    (mirror / obj.key).unlink()
    capsys.readouterr()
    assert _command("hydrate-portfolio", mirror, target) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["rows"] == dict.fromkeys(PORTFOLIO, 1)
    assert report["release_manifest_sha256"] == pointer.manifest_sha256
    assert _metrics(target) == (SQLITE_SCHEMA_VERSION, [])


@pytest.mark.parametrize("portfolio_only", [False, True])
def test_current_machine_pull_never_upgrades_an_archived_wire(
    tmp_path, monkeypatch, portfolio_only
):
    mirror, pointer, _ = _publish_fixture(tmp_path, monkeypatch, archived=True)
    market = tmp_path / "source.sqlite"
    with closing(sqlite3.connect(market)) as db, db:
        write_lake_store_origin(db, LakeStoreOrigin(pointer.release_id, pointer.manifest_sha256))
    runs = tmp_path / "runs.sqlite"
    publish_machine_generation(
        runs,
        release_id=pointer.release_id,
        release_sha256=pointer.manifest_sha256,
        as_of=date.fromisoformat(DAY),
    )
    store = MemoryR2Store()
    members = {}
    for role, path in (("market", market), ("runs", runs)):
        key = machine_member_key("a" * 32, role)
        body = path.read_bytes()
        store.store_object(key, body, content_type="application/vnd.sqlite3")
        members[role] = MachineMember(key=key, etag=store.values[key].etag, size=len(body))
    pointer = pointer.model_copy(
        update={"pointer_version": 2, "machine": MachineMembers(**members)}
    )
    store.store_object(current_release_pointer_key(), canonical_lake_model_bytes(pointer))
    before = dict(store.values)
    work = tmp_path / "incoming"
    with (
        pytest.raises(LakeReadError, match="this reader accepts only v7"),
        pull_current_machine(
            store, LocalMirrorSource(mirror), directory=work, portfolio_only=portfolio_only
        ),
    ):
        pytest.fail("an obsolete Machine pair was exposed as current")
    assert list(work.iterdir()) == []
    assert store.values == before


@pytest.mark.parametrize("command", ["resolve", "hydrate"])
@pytest.mark.parametrize(
    ("options", "error"),
    [
        (["--release", "named"], "--release requires --manifest-sha256"),
        (["--manifest-sha256", "a" * 64], "--manifest-sha256 is valid only with --release"),
    ],
)
def test_incomplete_release_pin_is_not_treated_as_current(
    tmp_path, capsys, command, options, error
):
    mirror = tmp_path / "mirror"
    working = tmp_path / "market.sqlite"
    args = [command, "--mirror", str(mirror), *options]
    if command == "hydrate":
        args += ["--store", str(working)]
    assert snapshot_cli(args) == 1
    output = capsys.readouterr()
    assert output.out == ""
    assert error in output.err
    assert not working.exists()


def _v35_conditions(asof=DAY):
    return json.dumps(
        {
            "as_of": asof,
            "extractor_revision": "edinet-metrics-v35-reported-cash-tax-and-interest-evidence",
            "list_sha256": "a" * 64,
            "archive_sha256": "b" * 64,
            "samples": [
                {
                    "ticker": "1301",
                    "source_doc_id": "S100CASE",
                    "source_document_revision": "c" * 64,
                    "archive_sha256": "d" * 64,
                    "metric_sha256": "e" * 64,
                }
            ],
        }
    )


def _v35_transition_machine(
    tmp_path, monkeypatch, *, bad_schema=False, wrong_runs=False, archived_version=6, current=False
):
    mirror, pointer, _ = _publish_fixture(
        tmp_path, monkeypatch, archived=not current, archived_version=archived_version
    )
    market = tmp_path / "source.sqlite"
    with closing(sqlite3.connect(market)) as db, db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == (
            SQLITE_SCHEMA_VERSION if current else SQLITE_SCHEMA_VERSION - (7 - archived_version)
        )
        write_lake_store_origin(db, LakeStoreOrigin(pointer.release_id, pointer.manifest_sha256))
        # The actual Machine transfer keeps origin and source coverage, not Lake rows.
        db.execute("DELETE FROM edinet_metrics")
        db.execute("DELETE FROM jquants_daily_bars")
        db.execute("DELETE FROM jquants_market_calendar")
        if bad_schema:
            db.execute("ALTER TABLE edinet_metrics ADD COLUMN foreign_operand TEXT")
        coverage = db.execute("SELECT * FROM source_coverage").fetchall()
    runs = tmp_path / "source-runs.sqlite"
    publish_machine_generation(
        runs,
        release_id="incorrect-release" if wrong_runs else pointer.release_id,
        release_sha256=pointer.manifest_sha256,
        as_of=date.fromisoformat(DAY),
    )
    store = MemoryR2Store()
    members = {}
    for role, path in (("market", market), ("runs", runs)):
        key = machine_member_key("a" * 32, role)
        body = path.read_bytes()
        store.store_object(key, body, content_type="application/vnd.sqlite3")
        members[role] = MachineMember(key=key, etag=store.values[key].etag, size=len(body))
    pointer = pointer.model_copy(
        update={"pointer_version": 2, "machine": MachineMembers(**members)}
    )
    store.store_object(current_release_pointer_key(), canonical_lake_model_bytes(pointer))
    handle_path = tmp_path / "lease.json"
    handle, _ = acquire(store, "daily")
    _save_handle(handle_path, handle)
    monkeypatch.setattr(machine_pull, "Boto3R2Store", lambda **_: store)
    monkeypatch.setattr(
        machine_pull, "open_lake_source", lambda **_: nullcontext(LocalMirrorSource(mirror))
    )
    monkeypatch.setattr(
        snapshot_write_cli, "prefetching_hydration_cache", lambda cache, **_: nullcontext(cache)
    )
    working = tmp_path / "working/market.sqlite"
    working_runs = tmp_path / "working/runs.sqlite"
    common = ["--market", str(working), "--mirror", str(mirror), "--bucket", "fake-stores"]
    daily = ["--lease-handle", str(handle_path)]
    return store, pointer, market, runs, coverage, working, working_runs, common, daily


def test_explicit_v35_daily_preflight_and_hydrate_preserve_prior_pair_and_coverage(
    tmp_path, monkeypatch, capsys
):
    store, pointer, source, original_runs, coverage, working, runs, common, daily = (
        _v35_transition_machine(tmp_path, monkeypatch)
    )
    before = dict(store.values)
    market_before, runs_before = source.read_bytes(), original_runs.read_bytes()
    pull = ["pull", "--mode", "daily", "--runs", str(runs), *common, *daily]
    monkeypatch.delenv("EDINET_METRICS_ACCEPTANCE", raising=False)
    assert machine_pull.main(pull) == 1
    assert not working.exists()
    assert not runs.exists()
    monkeypatch.setenv("EDINET_METRICS_ACCEPTANCE", _v35_conditions())
    # Full and portfolio pulls are not a schema transition, even with the env present.
    assert machine_pull.main(["pull", "--mode", "full", "--runs", str(runs), *common]) == 1
    assert machine_pull.main(["pull", "--mode", "portfolio", *common]) == 1
    assert not working.exists()
    assert not runs.exists()
    capsys.readouterr()
    assert machine_pull.main(pull) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["edinet_schema_transition"] == "v57/v6-to-v58/v7-working-copy"
    assert result["model_as_of"] == DAY
    assert result["release_manifest_sha256"] == pointer.manifest_sha256
    assert runs.read_bytes() == runs_before
    with closing(open_connection(working)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 58
        assert db.execute("SELECT reported_cash_flow_evidence FROM edinet_metrics").fetchall() == []
        assert db.execute("SELECT * FROM source_coverage").fetchall() == coverage
    assert read_lake_store_origin(working) == LakeStoreOrigin(
        pointer.release_id, pointer.manifest_sha256
    )
    copied = working.read_bytes()
    monkeypatch.delenv("EDINET_METRICS_ACCEPTANCE")
    assert machine_pull.main(["hydrate-daily", *common, *daily]) == 1
    assert working.read_bytes() == copied
    monkeypatch.setenv("EDINET_METRICS_ACCEPTANCE", _v35_conditions())
    # The transition is tied to the same current pair, not any old origin with a new schema.
    current_key = current_release_pointer_key()
    saved_pointer = store.values.pop(current_key)
    assert machine_pull.main(["hydrate-daily", *common, *daily]) == 1
    assert working.read_bytes() == copied
    store.values[current_key] = saved_pointer
    capsys.readouterr()
    assert machine_pull.main(["hydrate-daily", *common, *daily]) == 0
    assert json.loads(capsys.readouterr().out)["release_manifest_sha256"] == pointer.manifest_sha256
    with closing(open_connection(working)) as db:
        assert db.execute(
            "SELECT ticker,fcf_ttm,reported_cash_flow_evidence FROM edinet_metrics"
        ).fetchall() == [("1301", 7, None)]
        assert db.execute("SELECT * FROM source_coverage").fetchall() == coverage
    assert store.values == before
    assert source.read_bytes() == market_before
    assert original_runs.read_bytes() == runs_before


@pytest.mark.parametrize("case", ["bad_schema", "wrong_runs", "old_date", "invalid_acceptance"])
def test_failed_explicit_v35_preflight_does_not_replace_working_or_remote_pair(
    tmp_path, monkeypatch, capsys, case
):
    store, _, _, _, _, working, runs, common, daily = _v35_transition_machine(
        tmp_path,
        monkeypatch,
        bad_schema=case == "bad_schema",
        wrong_runs=case == "wrong_runs",
    )
    before = dict(store.values)
    working.parent.mkdir()
    working.write_bytes(b"previous Market")
    runs.write_bytes(b"previous Runs")
    raw = _v35_conditions("2026-01-04" if case == "old_date" else DAY)
    if case == "invalid_acceptance":
        raw = raw.replace(
            "v35-reported-cash-tax-and-interest-evidence",
            "v34-mixed-debt-and-construction-advances",
        )
    monkeypatch.setenv("EDINET_METRICS_ACCEPTANCE", raw)
    assert machine_pull.main(["pull", "--mode", "daily", "--runs", str(runs), *common, *daily]) == 1
    error_type = {
        "bad_schema": "SQLiteSchemaError",
        "wrong_runs": "LakePublishError",
        "old_date": "ValueError",
        "invalid_acceptance": "ValueError",
    }[case]
    assert f"machine pull stopped: {error_type}" in capsys.readouterr().err
    assert working.read_bytes() == b"previous Market"
    assert runs.read_bytes() == b"previous Runs"
    assert store.values == before


def test_v35_never_opens_v5_with_the_temporary_catalog(tmp_path, monkeypatch, capsys):
    store, _, _, _, _, working, runs, common, daily = _v35_transition_machine(
        tmp_path, monkeypatch, archived_version=5
    )
    before = dict(store.values)
    monkeypatch.setenv("EDINET_METRICS_ACCEPTANCE", _v35_conditions())
    assert machine_pull.main(["pull", "--mode", "daily", "--runs", str(runs), *common, *daily]) == 1
    assert "LakeReadError" in capsys.readouterr().err
    assert not working.exists()
    assert not runs.exists()
    assert store.values == before


def test_v35_explicit_acceptance_of_current_pair_does_not_apply_the_migration(
    tmp_path, monkeypatch, capsys
):
    store, _, _, _, _, working, runs, common, daily = _v35_transition_machine(
        tmp_path, monkeypatch, current=True
    )
    before = dict(store.values)
    monkeypatch.setenv("EDINET_METRICS_ACCEPTANCE", _v35_conditions())
    assert machine_pull.main(["pull", "--mode", "daily", "--runs", str(runs), *common, *daily]) == 0
    output = json.loads(capsys.readouterr().out)
    assert "edinet_schema_transition" not in output
    assert _metrics(working)[0] == 58
    assert store.values == before


def test_v35_global_catalog_never_accepts_predecessor(tmp_path, monkeypatch, capsys):
    mirror, pointer, _ = _publish_fixture(tmp_path, monkeypatch, archived=True)
    target = _target(tmp_path / "untouched.sqlite", pointer)
    original = target.read_bytes()
    monkeypatch.setenv("EDINET_METRICS_ACCEPTANCE", _v35_conditions())
    # An environment variable alone cannot enable regular snapshot hydration.
    assert _command("hydrate", mirror, target, *_pinned(pointer)) == 1
    assert "this reader accepts only v7" in capsys.readouterr().err
    assert target.read_bytes() == original
    current = LAKE_DATASETS[METRICS]
    assert not current.legacy_read_contracts
    private = machine_pull._transition_catalog(date.fromisoformat(DAY))
    assert set(private) == set(LAKE_DATASETS)
    assert all(private[name] == LAKE_DATASETS[name] for name in private if name != METRICS)
    assert private[METRICS].read_contract(6).columns == current.columns[:-1]
    with pytest.raises(ValueError, match="this reader accepts only v7"):
        current.read_contract(6)


def test_v35_stops_if_current_pair_moves_between_download_and_working_copy(
    tmp_path, monkeypatch, capsys
):
    store, pointer, _, _, _, working, runs, common, daily = _v35_transition_machine(
        tmp_path, monkeypatch
    )
    assert pointer.machine is not None
    download = store.download_file

    def moved(key, path, **kwargs):
        download(key, path, **kwargs)
        if key == pointer.machine.runs.key:
            store.values.pop(current_release_pointer_key())

    monkeypatch.setattr(store, "download_file", moved)
    monkeypatch.setenv("EDINET_METRICS_ACCEPTANCE", _v35_conditions())
    working.parent.mkdir()
    working.write_bytes(b"previous Market")
    runs.write_bytes(b"previous Runs")
    before = dict(store.values)
    before.pop(current_release_pointer_key())
    assert machine_pull.main(["pull", "--mode", "daily", "--runs", str(runs), *common, *daily]) == 1
    assert "LakePublishError" in capsys.readouterr().err
    assert working.read_bytes() == b"previous Market"
    assert runs.read_bytes() == b"previous Runs"
    assert store.values == before
