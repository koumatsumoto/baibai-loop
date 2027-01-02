"""Publish disposable planning seeds without changing retained native receipts."""

import json
import random
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from tests.helpers.native_handoff import publish_fixture_input
from tests.helpers.r2_store import MemoryR2Store
from tests.jobs.acquisition.test_economic_planning_readers import (
    CASES,
    DAY,
    WHEN,
    _document,
    _plans,
    _seed,
)

import baibai_jobs.acquisition.source_inputs as inputs
from baibai_engine.data_collection.acquisition.policy import source_policy
from baibai_engine.data_collection.catalog import load_sources
from baibai_engine.data_collection.receipts.native_sources import store
from baibai_engine.data_collection.receipts.native_sources.documents import (
    read_document_metadata,
    store_document,
)
from baibai_engine.data_collection.receipts.native_sources.handoff import (
    export_pmi_input,
    export_receipts,
)
from baibai_engine.data_collection.receipts.native_sources.planning_inputs import (
    export_day_input,
    validate_planning_input,
)
from baibai_engine.data_collection.receipts.native_sources.records import store_snapshot
from baibai_engine.storage.objects.r2 import LakePublishError, R2Error
from baibai_jobs.acquisition.economic_staging import load_handoff, save_handoff


def _export(canonical, target, case):
    group, source, _, _ = case
    if group == "economic-spglobal_pmi":
        export_pmi_input(canonical, target, source_ids=[source])
    else:
        export_day_input(canonical, target, group=group)


def _rows(path, table, source):
    with closing(store.open_read_only_connection(path)) as connection:
        return connection.execute(
            f"SELECT * FROM {table} WHERE source_id=? ORDER BY 1,2,3", (source,)
        ).fetchall()


def _publish(remote, canonical, case, identity):
    return publish_fixture_input(
        remote,
        economic=canonical,
        identity=identity,
        asof=DAY,
        generations={"economic_etag": identity},
        group=case[0],
    )


def _manifest(remote, group, identity):
    return json.loads(
        remote.get_bytes(f"coordination/source-inputs/{group}-{identity}/handoff.json")
    )


@pytest.mark.parametrize("case", CASES)
def test_export_keeps_native_plans_metadata_and_originals(tmp_path, case):
    group, source, _, table = case
    canonical = tmp_path / "canonical.sqlite"
    first = _seed(canonical, source)
    owners = (
        [
            item.source_id
            for item in load_sources().values()
            if source_policy(item).acquisition_group == group.removeprefix("economic-")
        ]
        if group != "economic-spglobal_pmi"
        else [source]
    )
    with closing(store.open_connection(canonical)) as connection, connection:
        for revision in range(4):
            when = WHEN + timedelta(minutes=revision + 1)
            payload = random.Random(revision).randbytes(32_768)
            if group == "economic-spglobal_pmi":
                store_document(
                    connection,
                    replace(_document(source, first.replace(day=1), when), payload=payload),
                )
            else:
                for owner in owners:
                    store_snapshot(
                        connection,
                        source_id=owner,
                        observed_at=first + timedelta(days=8),
                        fetched_at=when,
                        records=[{"original": payload.hex()}],
                    )
        store_snapshot(
            connection,
            source_id="fred-us-unemployment-rate",
            observed_at=DAY,
            fetched_at=WHEN,
            records=[{"outside": "must not leak into this group"}],
        )
    before = canonical.read_bytes()
    target = tmp_path / "planning.sqlite"
    _export(canonical, target, case)
    validate_planning_input(target, group)
    assert _plans(target, source) == _plans(canonical, source)
    assert canonical.read_bytes() == before
    assert target.stat().st_size < len(before) / 2
    for metadata in ("economic_source_runs", *store.CONFIRMATION_TABLES):
        assert _rows(target, metadata, source) == _rows(canonical, metadata, source)
    with closing(store.open_read_only_connection(target)) as connection:
        assert (
            connection.execute("SELECT COUNT(*) FROM economic_source_documents").fetchone()[0] == 0
        )
        if group == "economic-spglobal_pmi":
            with closing(store.open_read_only_connection(canonical)) as original:
                assert list(read_document_metadata(connection, source)) == list(
                    read_document_metadata(original, source)
                )
        else:
            assert (
                connection.execute("SELECT COUNT(*) FROM economic_source_records").fetchone()[0]
                == 0
            )
            with closing(store.open_read_only_connection(canonical)) as original:
                expected = original.execute(
                    "SELECT DISTINCT observed_at FROM economic_source_records "
                    "WHERE source_id=? ORDER BY observed_at",
                    (source,),
                ).fetchall()
            assert (
                connection.execute(
                    f"SELECT observed_at FROM {table} ORDER BY observed_at"
                ).fetchall()
                == expected
            )
    assert b"must not leak" not in target.read_bytes()


@pytest.mark.parametrize("case", CASES)
def test_new_publication_reuses_planning_blob_and_keeps_old_fixed_input(tmp_path, case):
    group, source, receipt_format, _ = case
    canonical = tmp_path / "canonical.sqlite"
    _seed(canonical, source)
    before = canonical.read_bytes()
    remote = MemoryR2Store()
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    export_receipts(
        canonical,
        legacy / "receipts.sqlite",
        source_ids=[source],
        since=datetime.min.replace(tzinfo=UTC),
    )
    (legacy / "result.json").write_text(
        json.dumps({"group": group, "canonical_generations": {"economic_etag": "legacy"}})
    )
    save_handoff(remote, group + "-legacy", legacy, namespace="source-inputs")
    original = {key: value.body for key, value in remote.values.items()}
    stage = _publish(remote, canonical, case, "one")
    assert stage == f"{group}-one"
    manifest = _manifest(remote, group, "one")
    puts = list(remote.put_keys)
    assert _publish(remote, canonical, case, "two") == stage
    assert remote.put_keys == puts
    assert _manifest(remote, group, "one") == manifest
    assert manifest["receipt_format"] == receipt_format
    assert "receipt_key" not in manifest
    target = tmp_path / "input.sqlite"
    report = inputs.load_input(remote, group, target, tmp_path / "read", expected_stage=stage)
    assert report["canonical_generations"] == {"economic_etag": "one"}
    assert _plans(target, source) == _plans(canonical, source)
    assert len([key for key in remote.values if key.endswith(".sqlite")]) == 2
    assert all(remote.values[key].body == body for key, body in original.items())
    load_handoff(
        remote,
        group + "-legacy",
        tmp_path / "fixed-old",
        namespace="source-inputs",
        input_group=group,
    )
    assert (tmp_path / "fixed-old/receipts.sqlite").read_bytes() == (
        legacy / "receipts.sqlite"
    ).read_bytes()
    assert canonical.read_bytes() == before
    assert all(key.startswith("coordination/source-inputs/") for key in remote.put_keys)


@pytest.mark.parametrize("missing", [False, True])
def test_retired_planning_blob_is_recreated_without_touching_originals(tmp_path, missing):
    case = CASES[1]
    group, source, _, _ = case
    canonical = tmp_path / "canonical.sqlite"
    _seed(canonical, source)
    before = canonical.read_bytes()
    remote = MemoryR2Store()
    _publish(remote, canonical, case, "one")
    key = _manifest(remote, group, "one")["planning_key"]
    if missing:
        del remote.values[key]
        assert _publish(remote, canonical, case, "two") == f"{group}-two"
        assert f"coordination/source-inputs/{group}-one/handoff.json" not in remote.values
    else:
        remote.values[key].metadata["sha256"] = "bad"
        with pytest.raises(LakePublishError, match="cleanup member changed"):
            _publish(remote, canonical, case, "two")
        assert key in remote.values
        assert key not in remote.delete_keys
    assert _manifest(remote, group, "two")["planning_key"] != key
    target = tmp_path / "loaded.sqlite"
    inputs.load_input(remote, group, target, tmp_path / "load")
    assert _plans(target, source) == _plans(canonical, source)
    assert canonical.read_bytes() == before


def test_failed_export_preserves_selected_input_and_can_resume(tmp_path, monkeypatch):
    case = CASES[1]
    group, source, _, _ = case
    canonical = tmp_path / "canonical.sqlite"
    remote = MemoryR2Store()
    _seed(canonical, source)
    _publish(remote, canonical, case, "old")
    previous = remote.values[inputs.input_key(group)].body

    def fail_export(*_args, **_kwargs):
        raise ValueError("unavailable planning source")

    with monkeypatch.context() as patch:
        patch.setattr(inputs, "export_day_input", fail_export)
        with pytest.raises(ValueError, match="unavailable planning source"):
            _publish(remote, canonical, case, "failed")
    assert remote.values[inputs.input_key(group)].body == previous
    assert _publish(remote, canonical, case, "resumed") == f"{group}-old"
    assert remote.values[inputs.input_key(group)].body == previous
    target = tmp_path / "loaded.sqlite"
    inputs.load_input(remote, group, target, tmp_path / "read")
    assert _plans(target, source) == _plans(canonical, source)


@pytest.mark.parametrize("point", ["blob", "manifest", "pointer"])
def test_interrupted_group_publication_keeps_previous_pointer_and_can_resume(
    tmp_path, monkeypatch, point
):
    case = CASES[2]
    group, source, _, _ = case
    canonical = tmp_path / "canonical.sqlite"
    _seed(canonical, source)
    remote = MemoryR2Store()
    _publish(remote, canonical, case, "old")
    previous = remote.values[inputs.input_key(group)].body
    with closing(store.open_connection(canonical)) as connection, connection:
        store_snapshot(connection, source_id=source, observed_at=DAY, fetched_at=WHEN, records=[])
    actual = remote.put_file

    def fail(key, *args, **kwargs):
        selected = (
            key.endswith(".sqlite")
            if point == "blob"
            else key.endswith("/handoff.json")
            if point == "manifest"
            else key == inputs.input_key(group)
        )
        if selected:
            raise R2Error("interrupted publication")
        return actual(key, *args, **kwargs)

    monkeypatch.setattr(remote, "put_file", fail)
    with pytest.raises(R2Error, match="interrupted"):
        _publish(remote, canonical, case, "failed")
    assert remote.values[inputs.input_key(group)].body == previous
    monkeypatch.setattr(remote, "put_file", actual)
    assert _publish(remote, canonical, case, "resumed") == f"{group}-resumed"
    target = tmp_path / "loaded.sqlite"
    inputs.load_input(remote, group, target, tmp_path / "read")
    assert _plans(target, source) == _plans(canonical, source)


@pytest.mark.parametrize("case", CASES)
def test_generation_mismatch_is_not_reinterpreted_as_current_input(tmp_path, case):
    group, source, _, _ = case
    canonical = tmp_path / "canonical.sqlite"
    _seed(canonical, source)
    remote = MemoryR2Store()
    _publish(remote, canonical, case, "one")
    pointer = json.loads(remote.values[inputs.input_key(group)].body)
    pointer["canonical_generations"] = {"economic_etag": "wrong"}
    remote.store_object(inputs.input_key(group), json.dumps(pointer).encode())
    with pytest.raises(LakePublishError, match="generation binding"):
        inputs.load_input(remote, group, tmp_path / "wrong.sqlite", tmp_path / "read")
    assert not (tmp_path / "wrong.sqlite").exists()


@pytest.mark.parametrize("case", CASES)
def test_export_requires_current_canonical_and_fresh_destination(tmp_path, case):
    canonical = tmp_path / "canonical.sqlite"
    target = tmp_path / "planning.sqlite"
    with pytest.raises(sqlite3.OperationalError):
        _export(canonical, target, case)
    assert not canonical.exists()
    assert not target.exists()
    _seed(canonical, case[1])
    _export(canonical, target, case)
    before = target.read_bytes()
    with pytest.raises(FileExistsError):
        _export(canonical, target, case)
    assert target.read_bytes() == before
    with closing(store.open_connection(canonical)) as connection, connection:
        connection.execute("PRAGMA user_version=12")
    with pytest.raises(store.EconomicSchemaError, match="expected 13"):
        _export(canonical, tmp_path / "invalid.sqlite", case)


@pytest.mark.parametrize(
    "case",
    [CASES[0], CASES[-1], ("economic-fred_csv", "", None, None)],
    ids=["pmi-metadata", "day-coverage", "empty-fred"],
)
def test_equivalent_native_input_different_sqlite_wire_reuses_fixed_stage(
    tmp_path, case, monkeypatch
):
    group, source, receipt_format, _ = case
    canonical = tmp_path / "canonical.sqlite"
    if source:
        _seed(canonical, source)
    else:
        with closing(store.initialize_database(canonical)):
            pass
    remote = MemoryR2Store()
    # A valid SQLite layout written by another environment need not have our bytes.
    export_name = (
        "export_pmi_input"
        if group == "economic-spglobal_pmi"
        else "export_day_input"
        if receipt_format
        else "export_economic_receipts"
    )
    native_export = getattr(inputs, export_name)

    def different_wire(source_path, target, **kwargs):
        native_export(source_path, target, **kwargs)
        with closing(sqlite3.connect(target)) as connection:
            connection.execute("PRAGMA page_size=8192")
            connection.execute("VACUUM")

    with monkeypatch.context() as patch:
        patch.setattr(inputs, export_name, different_wire)
        first = _publish(remote, canonical, case, "first")
    previous_pointer = remote.values[inputs.input_key(group)]
    old_manifest = _manifest(remote, group, "first")
    old_key = old_manifest["planning_key" if receipt_format else "receipt_key"]
    fresh = tmp_path / "fresh.sqlite"
    if receipt_format:
        _export(canonical, fresh, case)
    else:
        export_receipts(canonical, fresh, source_ids=[], since=datetime.min.replace(tzinfo=UTC))
    assert fresh.read_bytes() != remote.values[old_key].body
    remote.put_keys.clear()
    remote.get_keys.clear()
    assert _publish(remote, canonical, case, "second") == first
    assert remote.values[inputs.input_key(group)] == previous_pointer
    assert not remote.put_keys
    assert not remote.delete_keys
    assert remote.get_keys.count(old_key) == 1
    chosen = tmp_path / "chosen.sqlite"
    selected = inputs.load_input(remote, group, chosen, tmp_path / "chosen", expected_stage=first)
    assert selected["canonical_generations"] == {"economic_etag": "first"}
    assert chosen.read_bytes() == remote.values[old_key].body

    if source:
        # A real change to a source run is not a physical-layout-only mismatch.
        with closing(store.open_connection(canonical)) as connection, connection:
            store.record_source_run(
                connection,
                source_id=source,
                start=DAY,
                end=DAY,
                started_at=WHEN,
                status="ok",
                record_count=1,
            )
        assert _publish(remote, canonical, case, "changed") == f"{group}-changed"
        assert old_key in remote.delete_keys
    else:
        # A manifest with extra fields is not the previously valid wire contract.
        old_manifest["unexpected"] = True
        remote.store_object(
            f"coordination/source-inputs/{first}/handoff.json",
            json.dumps(old_manifest).encode(),
        )
        assert _publish(remote, canonical, case, "changed") == f"{group}-changed"


def test_scoped_input_equivalence_rejects_types_and_unexpected_tables(tmp_path):
    from baibai_engine.data_collection.receipts.native_sources.planning_inputs import (
        same_scoped_input,
    )

    paths = [tmp_path / name for name in ("one.sqlite", "two.sqlite")]
    for path in paths:
        with closing(store.initialize_database(path)) as connection, connection:
            store_snapshot(
                connection,
                source_id="test",
                observed_at=DAY,
                fetched_at=WHEN,
                records=[{"original": "a"}],
            )
    assert same_scoped_input(*paths, group="economic-fred_csv")
    with closing(sqlite3.connect(paths[1])) as connection, connection:
        connection.execute("UPDATE economic_source_records SET payload=CAST(payload AS TEXT)")
    assert not same_scoped_input(*paths, group="economic-fred_csv")
    with closing(sqlite3.connect(paths[1])) as connection, connection:
        connection.execute("UPDATE economic_source_records SET payload=CAST(payload AS BLOB)")
        connection.execute("CREATE TABLE unexpected (value TEXT)")
    assert not same_scoped_input(*paths, group="economic-fred_csv")
