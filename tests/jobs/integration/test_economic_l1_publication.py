import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from botocore.exceptions import ReadTimeoutError
from tests.helpers.native_handoff import save_test_handoff
from tests.helpers.r2_store import VerifiedMemoryR2Store
from tests.helpers.tradingview_market import capture

from baibai_engine.data_collection.acquisition.policy import acquisition_groups
from baibai_engine.data_collection.providers.tradingview.market_models import MARKET_GROUP
from baibai_engine.data_collection.receipts.native_sources.confirmations import (
    confirm_source_response,
)
from baibai_engine.data_collection.receipts.native_sources.records import read_snapshots
from baibai_engine.data_collection.receipts.native_sources.store import initialize_database
from baibai_engine.storage.objects.r2 import (
    LakeCASConflict,
    LakePublishError,
    R2Error,
    R2OperationStopped,
    R2PinnedObjectMismatch,
)
from baibai_jobs.acquisition.economic_staging import FRED_HANDOFF_NAMESPACE, save_handoff
from baibai_jobs.acquisition.market_context import prepare as prepare_market_captures
from baibai_jobs.acquisition.market_context import read_exact as read_market_capture
from baibai_jobs.acquisition.receipts import available_handoffs
from baibai_jobs.acquisition.source_inputs import input_key, load_input
from baibai_jobs.integration.economic_sources import FredSelectionError, integrate
from baibai_jobs.publication.lease import LeaseError, _save_handle, acquire, release

DAY = date(2020, 1, 1)
AT = datetime(2026, 11, 1, tzinfo=UTC)
SOURCE = "fred-payems"


def test_fixed_economic_integration_does_not_import_live_acquisition_or_cli(tmp_path):
    receipt = tmp_path / "receipts.sqlite"
    with closing(initialize_database(receipt)) as conn, conn:
        confirm_source_response(
            conn, source_id=SOURCE, fetched_at=AT, records_by_day={DAY: [{"value": "A"}]}
        )
    report = tmp_path / "result.json"
    report.write_text(json.dumps({"group": "fred_csv", "sources": [{"source_id": SOURCE}]}))
    before = (receipt.read_bytes(), report.read_bytes())
    market_capture = capture(receipt_id="cold-market")
    original = tmp_path / "market.json"
    original.write_text(market_capture.model_dump_json(by_alias=True))
    market = tmp_path / "market"
    prepare_market_captures([original], market)
    market_files = (market / "receipts.sqlite", market / "result.json")
    market_before = tuple(path.read_bytes() for path in market_files)
    code = """
import sys
from pathlib import Path
from tools.diagnostics import inspect_economic_confirmation_gaps
from baibai_jobs.integration.economic_sources import integrate
from baibai_jobs.integration.native_source_merge import merge_stores, verify_stores
from baibai_engine.data_collection.receipts.native_sources.handoff import validate_handoff
from baibai_engine.data_collection.providers.tradingview.market_receipts import validate_market_handoff
packet = Path(sys.argv[1])
market = Path(sys.argv[3])
for standalone in (False, True):
    validate_handoff(packet, "fred_csv", sys.argv[2], standalone=standalone)
assert validate_market_handoff(market)["group"] == "tradingview_market"
for name in (
    "baibai_jobs.integration.economic_handoff",
    "baibai_jobs.acquisition.market_context",
    "baibai_engine.machine_analysis.observations.prices.tradingview_market",
    "baibai_jobs.observability.discord",
    "baibai_engine.cli",
    "baibai_engine.data_collection.acquisition.refresh",
):
    assert not any(m == name or m.startswith(name + ".") for m in sys.modules), name
"""
    subprocess.run([sys.executable, "-c", code, str(tmp_path), SOURCE, str(market)], check=True)
    assert (receipt.read_bytes(), report.read_bytes()) == before
    assert tuple(path.read_bytes() for path in market_files) == market_before


@pytest.fixture
def setup(tmp_path):
    store = VerifiedMemoryR2Store()
    path = tmp_path / "initial.sqlite"
    with closing(initialize_database(path)):
        pass
    store.store_object("indicators.sqlite", path.read_bytes())
    handle, _ = acquire(store, "daily")
    lease = tmp_path / "lease.json"
    _save_handle(lease, handle)
    return store, lease, handle


def stage(tmp_path, store, value="A", clock=AT, name="one", *, source=SOURCE, group="fred_csv"):
    directory = tmp_path / name
    directory.mkdir()
    with closing(initialize_database(directory / "receipts.sqlite")) as conn, conn:
        confirm_source_response(
            conn, source_id=source, fetched_at=clock, records_by_day={DAY: [{"value": value}]}
        )
    (directory / "result.json").write_text(
        json.dumps(
            {
                "group": group,
                "sources": [{"source_id": source, "status": "ok"}],
                "started_at": clock.isoformat(),
                "asof": DAY.isoformat(),
            }
        )
    )
    save_test_handoff(store, group + "-" + name, directory, group)


def run(tmp_path, setup, name="run", *, asof=DAY, fred_handoff=None, log_publication=False):
    store, lease, _ = setup
    return integrate(
        store,
        tmp_path / name,
        database=tmp_path / f"{name}.sqlite",
        asof=asof,
        lease_handle=lease,
        fred_handoff=fred_handoff,
        log_publication=log_publication,
    )


def _fred_selection(store, name):
    stage_id = f"fred_csv-{name}"
    manifest = f"coordination/{FRED_HANDOFF_NAMESPACE}/{stage_id}/handoff.json"
    return stage_id, hashlib.sha256(store.values[manifest].body).hexdigest()


def test_exact_fred_selection_reuses_owner_and_leaves_other_pending(tmp_path, setup, monkeypatch):
    store, lease, handle = setup
    stage(tmp_path, store, name="first")
    selected = _fred_selection(store, "first")
    # Identical owner and exact fixed source, only the other pending receipts differ.
    single = VerifiedMemoryR2Store()
    single.values = store.values.copy()
    expected = run(tmp_path, (single, lease, handle), "normal")
    stage(tmp_path, store, name="next", clock=AT + timedelta(hours=1), value="B")
    stage(tmp_path, store, name="mof", group="mof_jgb", source="mof-jgbcm-all")
    pending = {
        key: value
        for key, value in store.values.items()
        if "/fred_csv-next/" in key or "/mof_jgb-mof/" in key
    }
    lists = []
    iterate = store.iter_objects

    def list_objects(prefix):
        lists.append(prefix)
        yield from iterate(prefix)

    monkeypatch.setattr(store, "iter_objects", list_objects)
    heads, gets = len(store.head_keys), len(store.get_keys)
    actual = run(tmp_path, setup, "selected", fred_handoff=selected)
    assert f"coordination/{FRED_HANDOFF_NAMESPACE}/" in lists
    assert not any(prefix.startswith("coordination/economic-sources/") for prefix in lists)
    assert set(pending) & set(store.head_keys[heads:] + store.get_keys[gets:]) == {
        f"coordination/{FRED_HANDOFF_NAMESPACE}/fred_csv-next/handoff.json"
    }
    assert actual == expected
    assert (tmp_path / "selected.sqlite").read_bytes() == (tmp_path / "normal.sqlite").read_bytes()
    assert all(store.values[key] == value for key, value in pending.items())
    assert not any(
        key.endswith("/integrated.json") and ("/fred_csv-next/" in key or "/mof_jgb-mof/" in key)
        for key in store.values
    )
    assert {row["stage_id"] for row in available_handoffs(store, market=False)} == {
        "fred_csv-next",
        "mof_jgb-mof",
    }
    # A valid later receipt is selectable once its predecessor has a verified terminal.
    later = run(tmp_path, setup, "later", fred_handoff=_fred_selection(store, "next"))
    assert later["l1_sealed"]
    assert not later["handoffs"][0]["failed"]
    assert [entry["stage_id"] for entry in available_handoffs(store, market=False)] == [
        "mof_jgb-mof"
    ]


@pytest.mark.parametrize("reason", ["earlier", "wrong_sha", "missing", "unknown"])
def test_exact_fred_selection_never_bypasses_earlier_or_unknown_receipt(tmp_path, setup, reason):
    store, _, _ = setup
    stage(tmp_path, store, name="first")
    selected = _fred_selection(store, "first")
    if reason == "earlier":
        # Same start time is ordered by the immutable stage ID, not operator choice.
        stage(tmp_path, store, name="aaa")
    elif reason == "wrong_sha":
        selected = (selected[0], "0" * 64)
    elif reason == "missing":
        selected = ("fred_csv-missing", selected[1])
    else:
        # The corrupt declared source sorts AFTER the valid entry, but the live
        # FRED inbox still contains an unresolved receipt of unknown order.
        stage(tmp_path, store, name="unknown", clock=AT + timedelta(hours=1))
        manifest = f"coordination/{FRED_HANDOFF_NAMESPACE}/fred_csv-unknown/handoff.json"
        payload = json.loads(store.values[manifest].body)
        payload["result"]["group"] = "zzz"
        store.store_object(manifest, json.dumps(payload).encode())
    before = store.values.copy()
    gets = len(store.get_keys)
    with pytest.raises(FredSelectionError):
        run(tmp_path, setup, fred_handoff=selected)
    assert store.values == before
    assert "indicators.sqlite" not in store.get_keys[gets:]
    assert not (tmp_path / "run.sqlite").exists()


@pytest.mark.parametrize("reason", ["terminal", "late", "disputed"])
def test_exact_fred_selection_preserves_terminal_watermark(tmp_path, setup, reason):
    store, _, _ = setup
    stage(tmp_path, store, name="first", clock=AT + timedelta(hours=1))
    selected = _fred_selection(store, "first")
    run(tmp_path, setup, "sealed")
    if reason != "terminal":
        stage(tmp_path, store, name="older", clock=AT, value="B")
        selected = _fred_selection(store, "older")
    if reason == "disputed":
        marker = f"coordination/{FRED_HANDOFF_NAMESPACE}/fred_csv-first/integrated.json"
        payload = json.loads(store.values[marker].body)
        payload["manifest_sha256"] = "0" * 64
        store.store_object(marker, json.dumps(payload).encode())
    before = store.values.copy()
    gets = len(store.get_keys)
    with pytest.raises(FredSelectionError):
        run(tmp_path, setup, fred_handoff=selected)
    assert store.values == before
    assert "indicators.sqlite" not in store.get_keys[gets:]


@pytest.mark.parametrize("selection", [("other-group", "a" * 64), ("fred_csv-good", "bad-digest")])
def test_invalid_fred_selection_stops_before_lease_or_remote_read(tmp_path, setup, selection):
    store, _, _ = setup
    before = (list(store.get_keys), list(store.head_keys), list(store.put_keys))
    with pytest.raises(ValueError, match=r"FRED inbox requires|sha256 must contain"):
        run(tmp_path, setup, fred_handoff=selection)
    assert (store.get_keys, store.head_keys, store.put_keys) == before


def test_exact_fred_cli_requires_pair_and_uses_documented_mode(
    tmp_path, setup, monkeypatch, capsys
):
    from baibai_jobs.integration import economic_sources

    store, lease, _ = setup
    stage(tmp_path, store)
    stage_id, digest = _fred_selection(store, "one")
    args = [
        "--directory",
        str(tmp_path / "cli"),
        "--db",
        str(tmp_path / "cli.sqlite"),
        "--asof",
        DAY.isoformat(),
        "--lease-handle",
        str(lease),
        "--fred-handoff",
        stage_id,
    ]
    monkeypatch.setattr(economic_sources, "Boto3R2Store", lambda **_: store)
    before = len(store.get_keys)
    with pytest.raises(SystemExit) as raised:
        economic_sources.main(args)
    assert raised.value.code == 2
    assert len(store.get_keys) == before
    capsys.readouterr()
    assert economic_sources.main([*args, digest]) == 0
    report = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert report["l1_sealed"]
    assert len(report["handoffs"]) == 1


@pytest.mark.parametrize(
    ("group", "retained_source", "new_sources"),
    [
        (
            "economic-estat",
            None,
            ("estat-dashboard-housing-starts",),
        ),
        (
            "economic-estat",
            "estat-dashboard-housing-starts",
            (
                "estat-dashboard-housing-starts-owner-occupied",
                "estat-dashboard-housing-starts-rental",
                "estat-dashboard-housing-starts-for-sale",
            ),
        ),
        (
            "economic-estat",
            "estat-dashboard-housing-starts",
            ("estat-dashboard-cti-household-real-2025",),
        ),
        (
            "economic-boj",
            "boj-tankan-lmfg",
            (
                "boj-tankan-sme-funding-position",
                "boj-tankan-sme-lending-attitude",
            ),
        ),
    ],
)
def test_expanded_day_plan_is_issued_from_unchanged_economic_canonical(
    tmp_path, setup, monkeypatch, group, retained_source, new_sources
):
    from baibai_engine.data_collection.receipts.native_sources import planning_inputs

    store, _, _ = setup
    tables = planning_inputs._DAY_INPUTS[group]
    old_tables = tuple(item for item in tables if item[0] not in new_sources)
    assert len(old_tables) + len(new_sources) == len(tables)
    if retained_source is not None:
        stage(
            tmp_path,
            store,
            name="retained",
            source=retained_source,
            group=group.removeprefix("economic-"),
        )
    old_path = tmp_path / "prior.sqlite"
    # The previous release had no coverage tables for the new sources.
    with monkeypatch.context() as old:
        old.setitem(planning_inputs._DAY_INPUTS, group, old_tables)
        initial = run(tmp_path, setup, "before-expansion")
        load_input(store, group, old_path, tmp_path / "prior")
    assert group in initial["inputs_updated"]
    canonical = store.values["indicators.sqlite"]
    with pytest.raises(ValueError, match="invalid acquisition coverage table"):
        load_input(store, group, tmp_path / "obsolete.sqlite", tmp_path / "obsolete")

    # Use the same normal publication owner, not a new input writer or an old-plan fallback.
    after = run(tmp_path, setup, "expanded")
    assert after["l1_sealed"]
    assert after["canonical_generations"] == initial["canonical_generations"]
    assert store.values["indicators.sqlite"] == canonical
    assert after["inputs_updated"] == [group]
    assert group not in after["inputs_reused"]
    path = tmp_path / "current.sqlite"
    load_input(store, group, path, tmp_path / "current")
    with closing(sqlite3.connect(path)) as conn, closing(sqlite3.connect(old_path)) as prior:
        table_map = dict(tables)
        for source_id in new_sources:
            assert conn.execute(f"SELECT COUNT(*) FROM {table_map[source_id]}").fetchone() == (0,)
        for _, table in old_tables:
            query = f"SELECT observed_at FROM {table} ORDER BY observed_at"
            assert conn.execute(query).fetchall() == prior.execute(query).fetchall()
        for metadata in ("economic_source_runs", *planning_inputs.store.CONFIRMATION_TABLES):
            query = f"SELECT * FROM {metadata} ORDER BY rowid"
            assert conn.execute(query).fetchall() == prior.execute(query).fetchall()
        if retained_source is not None:
            assert conn.execute(
                f"SELECT observed_at FROM {table_map[retained_source]}"
            ).fetchall() == [(DAY.isoformat(),)]
    unchanged = run(tmp_path, setup, "again")
    assert unchanged["inputs_updated"] == []
    assert group in unchanged["inputs_reused"]


def test_l1_and_every_input_publish_without_market_runs_lake_or_models(tmp_path, setup):
    store, _, _ = setup
    stage(tmp_path, store)
    report = run(tmp_path, setup)
    assert report["l1_published"]
    assert report["l1_sealed"]
    assert report["inputs_updated"] == ["economic-" + group for group in acquisition_groups()]
    assert not available_handoffs(store, market=False)
    result = load_input(store, "economic-fred_csv", tmp_path / "input.sqlite", tmp_path / "read")
    assert result["canonical_generations"] == {
        "economic_etag": store.head("indicators.sqlite").etag
    }
    with closing(sqlite3.connect(tmp_path / "input.sqlite")) as conn:
        assert conn.execute("SELECT count(*) FROM economic_source_records").fetchone()[0] == 0
    with closing(sqlite3.connect(tmp_path / "run.sqlite")) as conn:
        assert next(read_snapshots(conn, DAY, DAY, source_id=SOURCE)).records == ({"value": "A"},)
    assert not any(
        key.startswith("lake/") or key in {"market.sqlite", "runs.sqlite", "machine-manifest.json"}
        for key in store.get_keys + store.head_keys + store.put_keys
    )
    # Later independent groups must not revert an already-sealed source.
    later = AT + timedelta(hours=1)
    stage(tmp_path, store, source="fred-vixcls", name="next-fred", value="B", clock=later)
    stage(
        tmp_path,
        store,
        group="mof_jgb",
        source="mof-jgbcm-all",
        name="next-mof",
        value="C",
        clock=later,
    )
    second = run(tmp_path, setup, "next")
    assert second["l1_sealed"]
    assert not any(row["failed"] for row in second["handoffs"])
    with closing(sqlite3.connect(tmp_path / "next.sqlite")) as conn:
        assert conn.execute("SELECT count(*) FROM economic_source_records").fetchone()[0] == 3
        for source, expected in ((SOURCE, "A"), ("fred-vixcls", "B"), ("mof-jgbcm-all", "C")):
            assert next(read_snapshots(conn, DAY, DAY, source_id=source)).records == (
                {"value": expected},
            )


@pytest.mark.parametrize("restore", [False, True])
def test_l1_initial_read_cannot_accept_another_same_size_generation(
    tmp_path, setup, monkeypatch, restore
):
    store, _, _ = setup
    bodies = []
    for value in ("A", "B"):
        path = tmp_path / f"seed-{value}.sqlite"
        with closing(initialize_database(path)) as connection, connection:
            confirm_source_response(
                connection,
                source_id=SOURCE,
                fetched_at=AT,
                records_by_day={DAY: [{"value": value}]},
            )
        bodies.append(path.read_bytes())
    first, second = bodies
    assert first != second
    assert len(first) == len(second)
    store.store_object("indicators.sqlite", first)
    download = store.download_file

    def replace_at_get(key, *args, **kwargs):
        if key != "indicators.sqlite":
            return download(key, *args, **kwargs)
        store.store_object(key, second)
        try:
            return download(key, *args, **kwargs)
        finally:
            if restore:
                store.store_object(key, first)

    with monkeypatch.context() as race:
        race.setattr(store, "download_file", replace_at_get)
        before = list(store.put_keys)
        with pytest.raises(LakeCASConflict):
            run(tmp_path, setup)
        assert store.put_keys == before
        assert not (tmp_path / "run.sqlite").exists()

    report = run(tmp_path, setup, "retry")
    assert report["canonical_generations"] == {
        "economic_etag": store.head("indicators.sqlite").etag
    }
    with closing(sqlite3.connect(tmp_path / "retry.sqlite")) as conn:
        assert next(read_snapshots(conn, DAY, DAY, source_id=SOURCE)).records == (
            {"value": "A" if restore else "B"},
        )


def test_l1_put_unknown_ack_is_resolved_by_bytes(tmp_path, setup, monkeypatch):
    store, _, _ = setup
    stage(tmp_path, store)
    real = store.put_file

    def put(key, *args, **kwargs):
        result = real(key, *args, **kwargs)
        if key == "indicators.sqlite":
            raise R2Error("uncertain")
        return result

    monkeypatch.setattr(store, "put_file", put)
    assert run(tmp_path, setup)["l1_sealed"]


def test_cli_releases_merge_copy_after_candidate_validation_before_upload(
    tmp_path, setup, monkeypatch, capsys
):
    from baibai_engine.storage.sqlite import snapshot
    from baibai_jobs.integration import economic_sources

    store, lease, _ = setup
    stage(tmp_path, store)
    before = store.values.copy()
    monkeypatch.setattr(economic_sources, "Boto3R2Store", lambda **_: store)
    validate = snapshot.validate_snapshot

    def reject_candidate(path, **kwargs):
        validate(path, **kwargs)
        raise sqlite3.DatabaseError("candidate validation failed")

    def invoke(name):
        return economic_sources.main(
            [
                "--directory",
                str(tmp_path / name),
                "--db",
                str(tmp_path / f"{name}.sqlite"),
                "--asof",
                DAY.isoformat(),
                "--lease-handle",
                str(lease),
            ]
        )

    with monkeypatch.context() as local:
        local.setattr(snapshot, "validate_snapshot", reject_candidate)
        assert invoke("failed") == 1
    assert capsys.readouterr().out == ""
    assert store.values == before
    assert len(available_handoffs(store, market=False)) == 1
    assert len(list((tmp_path / "failed").glob("*/canonical.sqlite"))) == 1
    assert not (tmp_path / "failed.sqlite").exists()

    put = store.put_file

    capture = economic_sources.create_snapshot

    def capture_with_same_stat(source, output):
        capture(source, output)
        if output.name == "candidate.sqlite":
            # Same-size snapshots can share an mtime and still contain a new receipt.
            base = output.with_name("base.sqlite").stat()
            assert output.stat().st_size == base.st_size
            os.utime(output, ns=(base.st_atime_ns, base.st_mtime_ns))

    monkeypatch.setattr(economic_sources, "create_snapshot", capture_with_same_stat)

    def assert_released(key, path, **kwargs):
        if key == "indicators.sqlite":
            assert not path.with_name("canonical.sqlite").exists()
            assert path.with_name("base.sqlite").read_bytes() == before[key].body
        return put(key, path, **kwargs)

    monkeypatch.setattr(store, "put_file", assert_released)
    assert invoke("retry") == 0
    assert not available_handoffs(store, market=False)
    with closing(sqlite3.connect(tmp_path / "retry.sqlite")) as conn:
        assert next(read_snapshots(conn, DAY, DAY, source_id=SOURCE)).records == ({"value": "A"},)


@pytest.mark.parametrize("point", ["readback", "seal", "inputs"])
def test_fresh_runner_recovers_after_publication_without_refetch_or_new_originals(
    tmp_path, setup, monkeypatch, point
):
    store, _, _ = setup
    stage(tmp_path, store)
    original = store.head("indicators.sqlite")
    old_bytes = store.get_bytes("indicators.sqlite")
    store.store_object("indicators.sqlite.bak", old_bytes)
    legacy = store.values["indicators.sqlite.bak"]
    real_put, real_get = store.put_file, store.download_file
    uploaded = False

    def put(key, *args, **kwargs):
        nonlocal uploaded
        if point == "seal" and key.endswith("/integrated.json"):
            raise R2Error("stop before seal")
        if point == "inputs" and key.startswith("coordination/source-inputs/economic-fred_csv"):
            raise R2Error("stop midway inputs")
        if key == "indicators.sqlite":
            assert kwargs["if_match"] == original.etag
        result = real_put(key, *args, **kwargs)
        if key == "indicators.sqlite":
            uploaded = True
        return result

    def get(key, *args, **kwargs):
        if point == "readback" and uploaded and key == "indicators.sqlite":
            raise R2Error("readback unavailable")
        return real_get(key, *args, **kwargs)

    monkeypatch.setattr(store, "put_file", put)
    monkeypatch.setattr(store, "download_file", get)
    with pytest.raises(LakePublishError):
        run(tmp_path, setup)
    assert uploaded
    published = store.head("indicators.sqlite")
    assert published.etag != original.etag
    new_bytes = store.get_bytes("indicators.sqlite")
    assert new_bytes != old_bytes
    if point != "inputs":
        assert not any(key.endswith("/integrated.json") for key in store.values)
        assert len(available_handoffs(store, market=False)) == 1
    monkeypatch.setattr(store, "put_file", real_put)
    monkeypatch.setattr(store, "download_file", real_get)
    result = run(tmp_path, setup, "retry")
    assert result["l1_sealed"]
    assert result["canonical_generations"] == {"economic_etag": published.etag}
    assert store.get_bytes("indicators.sqlite") == new_bytes
    assert store.put_keys.count("indicators.sqlite") == 1
    assert store.values["indicators.sqlite.bak"] is legacy
    assert "indicators.sqlite.bak" not in store.head_keys + store.get_keys + store.put_keys
    assert not available_handoffs(store, market=False)
    assert sorted(result["inputs_updated"] + result["inputs_reused"]) == sorted(
        "economic-" + group for group in acquisition_groups()
    )
    if point == "inputs":
        groups = list(acquisition_groups())
        assert result["inputs_reused"] == [
            "economic-" + group for group in groups[: groups.index("fred_csv")]
        ]
    with closing(sqlite3.connect(tmp_path / "retry.sqlite")) as conn:
        assert conn.execute("SELECT count(*) FROM economic_source_records").fetchone()[0] == 1
        assert next(read_snapshots(conn, DAY, DAY, source_id=SOURCE)).records == ({"value": "A"},)


@pytest.mark.parametrize("lost_acknowledgement", [False, True])
def test_temporary_next_input_failure_keeps_current_l2_snapshot_and_resumes(
    tmp_path, setup, monkeypatch, lost_acknowledgement, capsys
):
    store, _, _ = setup
    stage(tmp_path, store)
    group = "economic-fred_csv"
    key = input_key(group)
    groups = ["economic-" + name for name in acquisition_groups()]
    failed_at = groups.index(group)
    real_put = store.put_file

    def temporary_failure(path, *args, **kwargs):
        if path != key:
            return real_put(path, *args, **kwargs)
        if lost_acknowledgement:
            real_put(path, *args, **kwargs)
            raise R2Error("private transport detail") from ReadTimeoutError(
                endpoint_url="https://private.invalid"
            )
        raise R2Error("private service detail", http_status=503)

    monkeypatch.setattr(store, "put_file", temporary_failure)
    report = run(tmp_path, setup, log_publication=True)
    captured = capsys.readouterr()
    group_logs = [line for line in captured.err.splitlines() if "phase=source_input " in line]
    assert [line.split()[4] for line in group_logs] == [
        f"group={name}" for name in groups[: failed_at + 1]
    ]
    assert "outcome=publication_deferred" in group_logs[-1]
    assert "export_count=1" in group_logs[-1]
    assert "confirm_count=0" in group_logs[-1]
    assert "private" not in captured.err
    assert report["l1_published"]
    assert report["l1_sealed"]
    assert report["inputs_updated"] == groups[:failed_at]
    assert report["inputs_reused"] == []
    assert report["inputs_publication_deferred"] == {
        "unconfirmed_group": group,
        "reason": "transport_uncertain" if lost_acknowledgement else "http_503",
        "not_attempted": groups[failed_at + 1 :],
    }
    assert report == json.loads((tmp_path / "run" / "applied.json").read_text())
    work = _attempt(tmp_path / "run")
    assert all(
        (work / name).is_file() for name in ("base.sqlite", "candidate.sqlite", "readback.sqlite")
    )
    assert (store.head(key) is not None) is lost_acknowledgement
    assert all(store.head(input_key(name)) is None for name in groups[failed_at + 1 :])
    assert not available_handoffs(store, market=False)
    with closing(sqlite3.connect(tmp_path / "run.sqlite")) as conn:
        assert next(read_snapshots(conn, DAY, DAY, source_id=SOURCE)).records == ({"value": "A"},)

    monkeypatch.setattr(store, "put_file", real_put)
    resumed = run(tmp_path, setup, "retry")
    assert "inputs_publication_deferred" not in resumed
    assert resumed["canonical_generations"] == report["canonical_generations"]
    assert resumed["inputs_updated"] == groups[failed_at + int(lost_acknowledgement) :]
    assert resumed["inputs_reused"] == groups[: failed_at + int(lost_acknowledgement)]
    assert store.put_keys.count("indicators.sqlite") == 1


@pytest.mark.parametrize(
    "fault",
    [
        R2Error("forbidden", http_status=403),
        R2Error("rate limited", http_status=429),
        R2OperationStopped("stop", http_status=429),
        R2PinnedObjectMismatch("response version differs", http_status=503),
        LakeCASConflict("ownership conflict"),
    ],
)
def test_next_input_non_deferrable_failure_stays_hard(tmp_path, setup, monkeypatch, fault):
    store, _, _ = setup
    key = input_key("economic-fred_csv")
    real_put = store.put_file

    def fail_input(path, *args, **kwargs):
        if path == key:
            raise fault
        return real_put(path, *args, **kwargs)

    monkeypatch.setattr(store, "put_file", fail_input)
    with pytest.raises(type(fault)) as raised:
        run(tmp_path, setup)
    assert raised.value is fault
    assert "inputs_publication_deferred" not in (tmp_path / "run" / "applied.json").read_text()


def test_next_input_transient_cannot_hide_lost_canonical_ownership(tmp_path, setup, monkeypatch):
    store, _, _ = setup
    key = input_key("economic-fred_csv")
    real_put, real_head = store.put_file, store.head
    lost_ownership = False

    def fail_input(path, *args, **kwargs):
        nonlocal lost_ownership
        if path == key:
            lost_ownership = True
            raise R2Error("temporarily unavailable", http_status=503)
        return real_put(path, *args, **kwargs)

    def head_after_failure(path):
        if lost_ownership and path == "indicators.sqlite":
            return None
        return real_head(path)

    monkeypatch.setattr(store, "put_file", fail_input)
    monkeypatch.setattr(store, "head", head_after_failure)
    with pytest.raises(LakeCASConflict, match="economic canonical changed"):
        run(tmp_path, setup)
    assert "inputs_publication_deferred" not in (tmp_path / "run" / "applied.json").read_text()


def test_newer_handoff_for_same_source_publishes_despite_old_invalid_marker(tmp_path, setup):
    store, _, _ = setup
    stage(tmp_path, store, name="old")
    run(tmp_path, setup, "first")
    marker = next(key for key in store.values if key.endswith("/integrated.json"))
    old = json.loads(store.values[marker].body)
    damaged = json.dumps({**old, "manifest_sha256": "0" * 64}).encode()
    store.store_object(marker, damaged)
    stage(tmp_path, store, name="next", value="B", clock=AT + timedelta(hours=1))

    report = run(tmp_path, setup, "next-run")
    assert report["l1_sealed"]
    assert report["l1_published"]
    assert [(row["applied"], row["failed"]) for row in report["handoffs"]] == [
        (False, True),
        (True, False),
    ]
    assert store.values[marker].body == damaged
    assert len(available_handoffs(store, market=False)) == 1
    with closing(sqlite3.connect(tmp_path / "next-run.sqlite")) as db:
        assert next(read_snapshots(db, DAY, DAY, source_id=SOURCE)).records == ({"value": "B"},)


def test_wrong_group_source_isolated_from_valid_handoff(tmp_path, setup):
    store, _, _ = setup
    stage(tmp_path, store, group="boj", name="wrong")
    stage(tmp_path, store, name="right")
    report = run(tmp_path, setup)
    assert report["handoffs"][0]["failed"]
    assert not report["handoffs"][1]["failed"]
    assert report["l1_published"]


def test_handoff_validation_timer_counts_only_entered_checks_including_failure(
    tmp_path, setup, monkeypatch, capsys
):
    from baibai_engine.data_collection.receipts.native_sources import confirmations

    store, lease, _ = setup
    stage(tmp_path, store, group="boj", name="wrong")  # rejected before merge
    stage(tmp_path, store, name="first")
    stage(tmp_path, store, name="next", clock=AT + timedelta(hours=1))
    validate = confirmations.validate_collection_confirmations
    checks = []

    def fail_first(conn, *, source_ids=None):
        validate(conn, source_ids=source_ids)
        checks.append(source_ids)
        if len(checks) == 1:
            raise ValueError("private validation error")

    ticks = iter((1.0, 2.25, 4.0, 6.5))
    monkeypatch.setattr(confirmations, "validate_collection_confirmations", fail_first)
    monkeypatch.setattr(confirmations, "perf_counter", lambda: next(ticks))
    report = integrate(
        store,
        tmp_path / "plan",
        database=tmp_path / "out.sqlite",
        asof=DAY,
        lease_handle=lease,
        log_publication=True,
    )
    captured = capsys.readouterr()
    assert captured.err.startswith(
        "economic L1 handoff: phase=validate_collection_confirmations "
        "checks=2 elapsed_seconds=3.750\n"
    )
    assert [r["applied"] for r in report["handoffs"]] == [False, False, True]
    assert checks == [frozenset({SOURCE})] * 2
    assert report["handoffs"][1]["result"] == {"reason": "MergeError"}
    assert json.loads(captured.out)["handoffs"] == report["handoffs"]
    assert json.loads((tmp_path / "plan/applied.json").read_bytes()) == report


def _seed_other_confirmed_source(tmp_path, store):
    path = tmp_path / "initial.sqlite"
    with closing(initialize_database(path)) as connection, connection:
        confirm_source_response(
            connection,
            source_id="fred-unrate",
            fetched_at=AT,
            records_by_day={DAY: [{"value": 3}]},
        )
    store.store_object("indicators.sqlite", path.read_bytes())


def test_private_integration_validates_each_changed_source_and_full_ends(
    tmp_path, setup, monkeypatch
):
    from baibai_engine.data_collection.receipts.native_sources import confirmations
    from baibai_jobs.integration import economic_sources

    store, _, _ = setup
    _seed_other_confirmed_source(tmp_path, store)
    stage(tmp_path, store, name="first")
    directory = tmp_path / "scoped"
    directory.mkdir()
    other = "mof-jgbcm-all"
    with closing(initialize_database(directory / "receipts.sqlite")) as conn, conn:
        confirmations.confirm_snapshot(
            conn, source_id=other, observed_at=DAY, fetched_at=AT, records=[{"value": 1}]
        )
    (directory / "result.json").write_text(
        json.dumps(
            {
                "group": "mof_jgb",
                "sources": [{"source_id": other, "status": "ok"}],
                "started_at": AT.isoformat(),
                "asof": DAY.isoformat(),
            }
        )
    )
    save_test_handoff(store, "mof_jgb-scoped", directory, "mof_jgb")
    validate = confirmations.validate_collection_confirmations
    calls = []

    def observe(connection, *, source_ids=None):
        path = connection.execute("PRAGMA database_list").fetchone()[2]
        calls.append((Path(path).name, source_ids))
        if source_ids is None:
            validate(connection)
        else:
            validate(connection, source_ids=source_ids)

    monkeypatch.setattr(confirmations, "validate_collection_confirmations", observe)
    monkeypatch.setattr(economic_sources, "validate_collection_confirmations", observe)
    report = run(tmp_path, setup)
    assert all(row["applied"] and not row["failed"] for row in report["handoffs"])
    assert [name for name, sources in calls if sources is None] == [
        "base.sqlite",
        "candidate.sqlite",
        "readback.sqlite",
    ]
    assert {sources for name, sources in calls if name == "canonical.sqlite"} == {
        frozenset({SOURCE}),
        frozenset({other}),
    }


@pytest.mark.parametrize("where", ["base", "candidate"])
def test_invalid_untouched_source_cannot_be_published(tmp_path, setup, monkeypatch, where):
    from baibai_jobs.integration import economic_sources

    store, _, _ = setup
    _seed_other_confirmed_source(tmp_path, store)
    stage(tmp_path, store, name="first")

    def corrupt(path):
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute(
                "UPDATE economic_source_collection_confirmations SET content_sha256=? "
                "WHERE source_id='fred-unrate'",
                ("0" * 64,),
            )

    if where == "base":
        path = tmp_path / "initial.sqlite"
        corrupt(path)
        store.store_object("indicators.sqlite", path.read_bytes())
    else:
        snapshot = economic_sources.create_snapshot

        def corrupt_candidate(source, target):
            result = snapshot(source, target)
            if target.name == "candidate.sqlite":
                corrupt(target)
            return result

        monkeypatch.setattr(economic_sources, "create_snapshot", corrupt_candidate)

    before = store.values.copy()
    writes = list(store.put_keys)
    with pytest.raises(ValueError, match="differs from its period set"):
        run(tmp_path, setup)
    assert store.values == before
    assert store.put_keys == writes


def test_candidate_lease_expires_during_checksum_before_any_put(tmp_path, setup, monkeypatch):
    from baibai_jobs.integration import economic_sources

    store, _, handle = setup
    stage(tmp_path, store)
    before = store.values.copy()
    put_keys = list(store.put_keys)
    moment = handle.acquired_at_utc
    verify_held = economic_sources.verify_held
    checksum = economic_sources.upload_checksums

    def finish_candidate_checksum(path):
        nonlocal moment
        result = checksum(path)
        # The snapshot already exists, but its conditional upload has not started.
        moment = handle.expires_at_utc
        return result

    monkeypatch.setattr(economic_sources, "upload_checksums", finish_candidate_checksum)
    monkeypatch.setattr(
        economic_sources,
        "verify_held",
        lambda remote, active: verify_held(remote, active, now=moment),
    )

    with pytest.raises(LeaseError, match="expired or replaced"):
        run(tmp_path, setup)
    assert moment == handle.expires_at_utc
    assert store.values == before
    assert store.put_keys == put_keys
    assert not (tmp_path / "run.sqlite").exists()


def test_expired_lease_before_seal_does_not_advance_watermark(tmp_path, setup, monkeypatch):
    store, _, handle = setup
    stage(tmp_path, store)
    original = store.download_file
    calls = 0

    def download(key, *args, **kwargs):
        nonlocal calls
        result = original(key, *args, **kwargs)
        if key == "indicators.sqlite":
            calls += 1
            if calls == 2:
                release(store, handle)
        return result

    monkeypatch.setattr(store, "download_file", download)
    with pytest.raises(RuntimeError):
        run(tmp_path, setup)
    assert not any(key.endswith("/integrated.json") for key in store.values)


def test_ordered_seal_failure_never_skips_forward_to_later_source_clock(
    tmp_path, setup, monkeypatch
):
    store, _, _ = setup
    stage(tmp_path, store, name="first")
    stage(tmp_path, store, value="B", clock=AT + timedelta(hours=1), name="second")
    real = store.put_file

    def put(key, *args, **kwargs):
        if key.endswith("fred_csv-first/integrated.json"):
            raise R2Error("first seal failed")
        return real(key, *args, **kwargs)

    monkeypatch.setattr(store, "put_file", put)
    with pytest.raises(R2Error):
        run(tmp_path, setup)
    assert not any(key.endswith("/integrated.json") for key in store.values)
    monkeypatch.setattr(store, "put_file", real)
    assert run(tmp_path, setup, "retry")["l1_sealed"]


def _attempt(directory: Path) -> Path:
    [attempt] = [path for path in directory.iterdir() if path.is_dir()]
    assert (attempt / "plan.json").is_file()
    assert (directory / "applied.json").is_file()
    return attempt


def _assert_completed_copies(tmp_path: Path, name: str, store: VerifiedMemoryR2Store) -> None:
    work = _attempt(tmp_path / name)
    output = tmp_path / f"{name}.sqlite"
    wire = store.values["indicators.sqlite"].body
    assert output.read_bytes() == wire
    assert all(
        not (work / name).exists()
        for name in ("base.sqlite", "candidate.sqlite", "readback.sqlite")
    )


def test_completed_cleanup_keeps_distinct_current_wire(tmp_path, setup, monkeypatch):
    from baibai_jobs.integration import economic_sources

    store, _, _ = setup
    stage(tmp_path, store)
    snapshot = economic_sources.create_snapshot

    def repack(source, output):
        snapshot(source, output)
        if output == tmp_path / "run.sqlite":
            # Repacking a valid SQLite copy changes the wire, not received facts.
            with closing(sqlite3.connect(output)) as conn:
                conn.execute("VACUUM")

    monkeypatch.setattr(economic_sources, "create_snapshot", repack)
    report = run(tmp_path, setup)
    assert report["l1_published"]
    assert report["l1_sealed"]
    work = _attempt(tmp_path / "run")
    wire = store.values["indicators.sqlite"].body
    assert (tmp_path / "run.sqlite").read_bytes() != wire
    assert (work / "readback.sqlite").read_bytes() == wire
    assert not (work / "base.sqlite").exists()
    assert not (work / "candidate.sqlite").exists()
    assert (work / "receipt-00000" / "receipts.sqlite").is_file()
    with closing(sqlite3.connect(tmp_path / "run.sqlite")) as conn:
        assert next(read_snapshots(conn, DAY, DAY, source_id=SOURCE)).records == ({"value": "A"},)


def test_completed_cleanup_unlink_failure_does_not_reverse_publication(
    tmp_path, setup, monkeypatch, capsys
):
    store, _, _ = setup
    stage(tmp_path, store)
    unlink = Path.unlink

    def fail_base(path, *args, **kwargs):
        if path.name == "base.sqlite" and path.parent.parent == tmp_path / "run":
            raise PermissionError("private path detail")
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail_base)
    report = run(tmp_path, setup)
    assert report["l1_published"]
    assert report["l1_sealed"]
    work = _attempt(tmp_path / "run")
    assert (work / "base.sqlite").is_file()
    assert not (work / "candidate.sqlite").exists()
    assert (tmp_path / "run.sqlite").is_file()
    assert store.put_keys.count("indicators.sqlite") == 1
    assert not available_handoffs(store, market=False)
    captured = capsys.readouterr()
    assert "retained base.sqlite (PermissionError)" in captured.err
    assert "private path detail" not in captured.err


def test_current_is_the_only_database_published_and_no_stage_does_not_republish(
    tmp_path, setup, capsys
):
    store, _, _ = setup
    stage(tmp_path, store)
    run(tmp_path, setup)
    _assert_completed_copies(tmp_path, "run", store)
    before = len([key for key in store.put_keys if key == "indicators.sqlite"])
    downloads = store.get_keys.count("indicators.sqlite")
    original = store.head("indicators.sqlite")
    old_writes = list(store.put_keys)
    result = run(tmp_path, setup, "no-new-stage", log_publication=True)
    captured = capsys.readouterr()
    phases = [
        line for line in captured.err.splitlines() if line.startswith("economic L1 handoff: ")
    ]
    assert [line.split()[3] for line in phases] == [
        "phase=validate_collection_confirmations",
        "phase=verify_accepted_handoffs",
        "phase=verify_owner_before_snapshot",
        "phase=l2_snapshot",
        "phase=seal_handoffs",
        *["phase=source_input" for _ in acquisition_groups()],
        "phase=verify_owner_after_inputs",
    ]
    group_logs = phases[5:-1]
    assert [line.split()[4] for line in group_logs] == [
        f"group=economic-{group}" for group in acquisition_groups()
    ]
    assert all(
        " outcome=reused " in line and " export_count=1 " in line and " confirm_count=1 " in line
        for line in group_logs
    )
    assert all(float(line.split(" elapsed_seconds=")[1].split()[0]) >= 0 for line in group_logs)
    assert json.loads(captured.out)["l1_published"]
    assert store.put_keys == old_writes
    assert not list((tmp_path / "no-new-stage").glob("*/canonical.sqlite"))
    _assert_completed_copies(tmp_path, "no-new-stage", store)
    assert len([key for key in store.put_keys if key == "indicators.sqlite"]) == before
    assert store.get_keys.count("indicators.sqlite") - downloads == 1
    assert store.head("indicators.sqlite") == original
    assert result["canonical_generations"] == {"economic_etag": original.etag}
    assert result["inputs_updated"] == []
    assert result["inputs_reused"] == ["economic-" + group for group in acquisition_groups()]
    assert "indicators.sqlite.bak" not in store.values
    assert "indicators.sqlite.bak" not in store.head_keys + store.get_keys + store.put_keys


@pytest.mark.parametrize("next_day", [False, True])
def test_market_only_update_preserves_the_same_fifteen_planning_inputs(
    tmp_path, setup, next_day, monkeypatch
):
    from baibai_jobs.integration import economic_handoff

    store, _, _ = setup
    stage(tmp_path, store, name="old-boj", source="boj-bank-lending-yoy", group="boj")
    initial = run(tmp_path, setup, "base")
    prefix = "coordination/source-inputs/"
    original_inputs = {key: value for key, value in store.values.items() if key.startswith(prefix)}
    first_put = len(store.put_keys)
    first_delete = len(store.delete_keys)
    inputs = []
    captures = []
    for index in range(3):
        response = capture(
            receipt_id=f"market-{index}", bars=True, received=AT + timedelta(minutes=index)
        )
        path = tmp_path / f"capture-{index}.json"
        path.write_text(response.model_dump_json(by_alias=True))
        inputs.append(path)
        captures.append(response)
    directory = tmp_path / "market-packet"
    prepare_market_captures(inputs, directory, expected_captures=3)
    save_handoff(store, MARKET_GROUP + "-new", directory)
    asof = DAY + timedelta(days=1) if next_day else DAY
    report = run(tmp_path, setup, "market-only", asof=asof)
    assert report["l1_sealed"]
    assert report["canonical_generations"] != initial["canonical_generations"]
    assert report["inputs_updated"] == []
    assert report["inputs_reused"] == initial["inputs_updated"]
    assert "inputs_retirement_pending" not in report
    assert not any(key.startswith(prefix) for key in store.put_keys[first_put:])
    assert store.delete_keys[first_delete:] == []
    assert {key: value for key, value in store.values.items() if key.startswith(prefix)} == (
        original_inputs
    )
    for response in captures:
        assert (
            read_market_capture(
                tmp_path / "market-only.sqlite", response.receipt_id, response.digest()
            )["observation"]["capture_sha256"]
            == response.digest()
        )

    # The same acquisition entrypoint used by Actions accepts the old advisory date.
    monkeypatch.setattr(economic_handoff, "Boto3R2Store", lambda **_: store)
    seed = tmp_path / "seed.sqlite"
    load = [
        "input",
        "--group",
        "boj",
        "--db",
        str(seed),
        "--directory",
        str(tmp_path / "download"),
    ]
    assert economic_handoff.main(load) == 0
    metadata = json.loads((tmp_path / "download/result.json").read_text())
    assert metadata["asof"] == DAY.isoformat()
    assert metadata["canonical_generations"] == initial["canonical_generations"]
    seed.unlink()
    pointer = json.loads(store.values[input_key("economic-boj")].body)
    manifest = json.loads(store.values[prefix + pointer["stage_id"] + "/handoff.json"].body)
    del store.values[manifest["planning_key"]]
    assert economic_handoff.main(load) == 1
    assert not seed.exists()


def test_changed_planning_pointer_after_checked_get_stops_before_any_new_put(
    tmp_path, setup, monkeypatch
):
    store, lease, _ = setup
    run(tmp_path, setup)
    first = input_key("economic-" + acquisition_groups()[0])
    before = list(store.put_keys)

    def checked(key, *, max_bytes):
        result = store.get_bytes_with_metadata(key)
        if key == first:
            store.store_object(key, b'{"stage_id":"replaced"}')
        return result

    monkeypatch.setattr(store, "get_checked_object", checked, raising=False)
    with pytest.raises(LakePublishError, match="private JSON object changed"):
        integrate(
            store,
            tmp_path / "next",
            database=tmp_path / "next.sqlite",
            asof=DAY + timedelta(days=1),
            lease_handle=lease,
        )
    assert store.put_keys == before


@pytest.mark.parametrize("case", ["matching", "stale", "corrupt", "multipart", "head_race"])
def test_pinned_canonical_copy_only_replaces_initial_get(tmp_path, setup, monkeypatch, case):
    store, lease, _ = setup
    key = "indicators.sqlite"
    body = store.values[key].body
    etag = store.values[key].etag
    digest = hashlib.sha256(body).hexdigest()
    if case == "stale":
        etag = "0" * 32
    elif case == "multipart":
        etag += "-2"
        store.values[key].etag = etag
    prior = tmp_path / "previous-readback.sqlite"
    pinned = body[:-1] + bytes([body[-1] ^ 1]) if case == "corrupt" else body
    prior.write_bytes(pinned)
    stage(tmp_path, store)
    downloads = []
    real_download = store.download_file

    def download(name, path, **kwargs):
        if name == key:
            downloads.append(path.name)
        return real_download(name, path, **kwargs)

    monkeypatch.setattr(store, "download_file", download)
    args = {
        "database": tmp_path / "run.sqlite",
        "asof": DAY,
        "lease_handle": lease,
        "canonical_copy": (prior, etag, digest),
    }
    if case == "head_race":
        real_head = store.head
        heads = 0

        def head(name):
            nonlocal heads
            if name == key:
                heads += 1
                if heads == 2:
                    store.store_object(key, b"another generation")
            return real_head(name)

        monkeypatch.setattr(store, "head", head)
        puts = list(store.put_keys)
        with pytest.raises(LakePublishError, match="economic canonical changed"):
            integrate(store, tmp_path / "run", **args)
        assert downloads == []
        assert store.put_keys == puts
        assert not args["database"].exists()
    else:
        report = integrate(store, tmp_path / "run", **args)
        assert report["l1_published"]
        assert report["l1_sealed"]
        assert downloads == (
            ["readback.sqlite"] if case == "matching" else ["base.sqlite", "readback.sqlite"]
        )
        assert report["canonical_generations"]["economic_etag"] == store.values[key].etag
        with closing(sqlite3.connect(args["database"])) as conn:
            assert next(read_snapshots(conn, DAY, DAY, source_id=SOURCE)).records == (
                {"value": "A"},
            )
    assert prior.read_bytes() == pinned


@pytest.mark.parametrize("guard", [3, 4], ids=["before-publication", "before-source-state"])
@pytest.mark.parametrize("missing", [False, True], ids=["changed", "missing"])
def test_unchanged_canonical_still_checks_remote_generation(
    tmp_path, setup, monkeypatch, guard, missing
):
    store, _, _ = setup
    replacement = tmp_path / "replacement.sqlite"
    with closing(initialize_database(replacement)) as conn, conn:
        confirm_source_response(
            conn, source_id=SOURCE, fetched_at=AT, records_by_day={DAY: [{"value": "B"}]}
        )
    real = store.head
    put_keys = list(store.put_keys)
    reads = 0

    def head(key):
        nonlocal reads
        if key == "indicators.sqlite":
            reads += 1
            if reads == guard:
                if missing:
                    del store.values[key]
                else:
                    store.store_object(key, replacement.read_bytes())
        return real(key)

    monkeypatch.setattr(store, "head", head)
    with pytest.raises(LakeCASConflict, match="economic canonical changed before"):
        run(tmp_path, setup)
    assert store.get_keys.count("indicators.sqlite") == 1
    assert store.put_keys == put_keys
    assert not (tmp_path / "run.sqlite").exists()


def test_unchanged_canonical_does_not_reuse_read_after_lease_expiry(tmp_path, setup, monkeypatch):
    store, _, handle = setup
    real = store.download_file

    def download(key, *args, **kwargs):
        result = real(key, *args, **kwargs)
        if key == "indicators.sqlite":
            release(store, handle)
        return result

    monkeypatch.setattr(store, "download_file", download)
    with pytest.raises(RuntimeError):
        run(tmp_path, setup)
    assert not any(key.startswith("coordination/source-inputs/") for key in store.put_keys)
    assert not (tmp_path / "run.sqlite").exists()


def test_current_put_conflict_keeps_the_winning_database_and_unsealed_handoff(
    tmp_path, setup, monkeypatch
):
    store, _, _ = setup
    original = store.head("indicators.sqlite")
    stage(tmp_path, store)
    winner = tmp_path / "winner.sqlite"
    with closing(initialize_database(winner)) as conn, conn:
        confirm_source_response(
            conn, source_id=SOURCE, fetched_at=AT, records_by_day={DAY: [{"value": "B"}]}
        )
    winning_bytes = winner.read_bytes()
    real = store.put_file

    def put(key, *args, **kwargs):
        if key == "indicators.sqlite":
            assert kwargs["if_match"] == original.etag
            # The current version changes after the publisher's last HEAD.
            store.store_object(key, winning_bytes)
        return real(key, *args, **kwargs)

    monkeypatch.setattr(store, "put_file", put)
    with pytest.raises(LakePublishError, match="economic PUT is not confirmed"):
        run(tmp_path, setup)
    assert store.get_bytes("indicators.sqlite") == winning_bytes
    assert store.put_keys.count("indicators.sqlite") == 1
    assert "indicators.sqlite.bak" not in store.head_keys + store.get_keys + store.put_keys
    assert not any(key.endswith("/integrated.json") for key in store.values)
    assert len(available_handoffs(store, market=False)) == 1


def test_tradingview_explicit_native_capture_remains_independent(tmp_path, setup):
    from tests.helpers.tradingview_market import capture

    from baibai_jobs.acquisition.market_context import prepare, read_exact

    store, _, _ = setup
    raw = capture(receipt_id="mcp-one")
    path = tmp_path / "capture.json"
    path.write_text(raw.model_dump_json(by_alias=True))
    directory = tmp_path / "capture"
    prepare([path], directory)
    save_handoff(store, "tradingview_market-one", directory)
    report = run(tmp_path, setup)
    assert report["handoffs"][0]["applied"]
    assert not report["handoffs"][0]["failed"]
    assert (
        read_exact(tmp_path / "run.sqlite", raw.receipt_id, raw.digest())["observation"][
            "capture_sha256"
        ]
        == raw.digest()
    )


def test_market_owner_rejects_economic_plan_before_touching_any_database(tmp_path):
    from baibai_jobs.integration.sources import apply

    (tmp_path / "plan.json").write_text(json.dumps({"handoffs": [{"market": False}]}))
    with pytest.raises(ValueError, match="independent L1"):
        apply(object(), tmp_path, market=tmp_path / "absent.sqlite", asof=DAY)
    assert not (tmp_path / "absent.sqlite").exists()


def test_l1_readback_remains_visible_when_following_seal_fails(tmp_path, setup, monkeypatch):
    store, _, _ = setup
    stage(tmp_path, store)
    real = store.put_file

    def put(key, *args, **kwargs):
        if key.endswith("/integrated.json"):
            raise R2Error("seal failed")
        return real(key, *args, **kwargs)

    monkeypatch.setattr(store, "put_file", put)
    with pytest.raises(R2Error):
        run(tmp_path, setup)
    report = json.loads((tmp_path / "run/applied.json").read_text())
    assert report["l1_published"]
    assert not report.get("l1_sealed")
    work = _attempt(tmp_path / "run")
    assert all(
        (work / name).is_file() for name in ("base.sqlite", "candidate.sqlite", "readback.sqlite")
    )
    from baibai_jobs.observability.discord import combined_integration_report

    merged = combined_integration_report({}, report)
    assert merged["economic_l1_published"]


@pytest.mark.parametrize("diagnostics", [{}, {"error_types": ["SourceWithheldError", "HTTPError"]}])
def test_retained_acquisition_failure_is_a_gap_not_failed_publication(
    tmp_path, setup, capsys, diagnostics
):
    from baibai_engine.data_collection.receipts.native_sources.store import record_source_run
    from baibai_jobs.integration.sources import main as check
    from baibai_jobs.observability.discord import render_source_failures

    store, _, _ = setup
    directory = tmp_path / "failure"
    directory.mkdir()
    with closing(initialize_database(directory / "receipts.sqlite")) as conn, conn:
        record_source_run(
            conn,
            source_id=SOURCE,
            start=DAY,
            end=DAY,
            started_at=AT,
            status="failed",
            record_count=0,
            error_message="private provider failure",
        )
    (directory / "result.json").write_text(
        json.dumps(
            {
                "group": "fred_csv",
                "started_at": AT.isoformat(),
                "asof": DAY.isoformat(),
                "sources": [
                    {
                        "source_id": SOURCE,
                        "status": "failed",
                        "http_status": 403,
                        **diagnostics,
                        "history_recovery_required": True,
                    }
                ],
            }
        )
    )
    save_test_handoff(store, "fred_csv-failure", directory, "fred_csv")
    report = run(tmp_path, setup)
    assert report["l1_published"]
    assert report["l1_sealed"]
    assert not report["handoffs"][0]["failed"]
    assert (_attempt(tmp_path / "run") / "base.sqlite").is_file()
    result = report["handoffs"][0]["result"]
    assert result["acquisition_failures"] == [
        {"source_id": SOURCE, "status": "failed", "http_status": 403, **diagnostics}
    ]
    assert result["acquisition_issues"] == [SOURCE + ":history_recovery_required"]
    assert check(["check", "--directory", str(tmp_path / "run")]) == 0
    checked = json.loads(capsys.readouterr().out)
    assert checked["integration_status"] == "completed_with_source_gaps"
    assert "取得失敗1件" in render_source_failures(report)[0]
    assert "private provider failure" not in json.dumps(report)


@pytest.mark.parametrize("source", ["multpl-shiller-pe", "nikkei-per"])
def test_incomplete_valuation_markup_is_a_gap_not_an_empty_revision(
    tmp_path, setup, monkeypatch, capsys, source
):
    from baibai_engine.data_collection.providers import multpl
    from baibai_engine.data_collection.providers.nikkei import indices
    from baibai_jobs.integration.economic_handoff import acquire as acquire_source
    from baibai_jobs.integration.sources import main as check

    asof, retained_day = date(2026, 10, 15), date(2026, 10, 1)
    if source == "multpl-shiller-pe":
        provider, group, field, missing = multpl, "multpl", "value_text", "null"
        prefix = '<table id="datatable"><tr><td>Oct 15, 2026</td><td>41.1</td></tr>'
        earlier = "<tr><td>Oct 1, 2026</td><td>{value}</td></tr></table>"
        truncated = prefix + "<tr><td>Oct 1, 2026</td><td>"
    else:
        provider, group, field, missing = indices, "nikkei_indexes", "weighted_text", "-"
        # Nikkei can return a fragment containing completed rows, with no outer table.
        prefix = "<tr><td>2026.10.15</td><td>41.1</td><td>46.9</td></tr>"
        earlier = "<tr><!--daily_changing--><td>2026.10.01</td><td>{value}</td><td>21</td></tr>"
        truncated = prefix + earlier.split("{value}")[0]
    responses = iter(
        [prefix + earlier.format(value="20.0"), truncated, prefix + earlier.format(value=missing)]
    )
    monkeypatch.setattr(provider, "fetch_text", lambda *a, **kw: next(responses))
    store, _, _ = setup
    database = tmp_path / "source.sqlite"
    with closing(initialize_database(database)):
        pass

    def stage_acquisition(label, expected_exit):
        packet = tmp_path / (label + "-packet")
        assert acquire_source(group, source, asof, packet, database) == expected_exit
        save_handoff(store, group + "-" + label, packet)
        report = run(tmp_path, setup, label, asof=asof)
        assert report["l1_published"]
        assert report["l1_sealed"]
        assert not available_handoffs(store, market=False)
        assert not report["handoffs"][0]["failed"]
        with closing(sqlite3.connect(tmp_path / (label + ".sqlite"))) as conn:
            row = next(read_snapshots(conn, retained_day, retained_day, source_id=source))
        return report, row

    _, original = stage_acquisition("initial-receive", 0)
    assert original.records[0][field] == "20.0"
    report, after_failure = stage_acquisition("truncated", 1)
    assert after_failure == original
    assert report["handoffs"][0]["result"]["acquisition_failures"] == [
        {"source_id": source, "status": "failed", "error_types": ["IndicatorsProviderError"]}
    ]
    capsys.readouterr()
    assert check(["check", "--directory", str(tmp_path / "truncated")]) == 0
    assert json.loads(capsys.readouterr().out)["integration_status"] == "completed_with_source_gaps"
    report, after_complete = stage_acquisition("complete", 0)
    assert after_complete.records[0][field] == missing
    assert after_complete.fetched_at > original.fetched_at
    assert report["handoffs"][0]["result"]["acquisition_failures"] == []


def test_h15_timeout_keeps_only_typed_causes_through_l1_handoff(
    tmp_path, setup, monkeypatch, capsys
):
    from unittest.mock import Mock

    import requests

    from baibai_jobs.integration.economic_handoff import acquire as acquire_source

    secret = "SYNTHETIC_SECRET_MARKER"
    get = Mock(
        side_effect=requests.ReadTimeout(
            f"private response https://redirect.example.test/?token={secret}"
        )
    )
    monkeypatch.setattr(requests.Session, "get", get)
    database = tmp_path / "source.sqlite"
    with closing(initialize_database(database)) as conn, conn:
        confirm_source_response(
            conn, source_id="fed-h15", fetched_at=AT, records_by_day={DAY: [{"value": "retained"}]}
        )
    directory = tmp_path / "h15-timeout"
    assert acquire_source("frb_h15", "", DAY, directory, database) == 1
    source_report = json.loads((directory / "result.json").read_text())
    failure = {
        "source_id": "fed-h15",
        "status": "failed",
        "error_types": ["IndicatorsProviderError", "ReadTimeout"],
    }
    assert source_report["sources"] == [{**failure, "history_recovery_required": False}]
    get.assert_called_once()
    with closing(sqlite3.connect(directory / "receipts.sqlite")) as conn:
        assert conn.execute("SELECT COUNT(*) FROM economic_source_runs").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM economic_source_records").fetchone()[0] == 0
    with closing(sqlite3.connect(database)) as conn:
        assert next(read_snapshots(conn, DAY, DAY, source_id="fed-h15")).records == (
            {"value": "retained"},
        )
    store, _, _ = setup
    save_handoff(store, "frb_h15-timeout", directory)
    report = run(tmp_path, setup)
    assert report["l1_published"]
    assert report["l1_sealed"]
    assert not report["handoffs"][0]["failed"]
    assert report["handoffs"][0]["result"]["acquisition_failures"] == [failure]
    public = json.dumps(report) + json.dumps(source_report) + capsys.readouterr().out
    assert secret not in public
    assert "redirect.example.test" not in public
    assert "private response" not in public


@pytest.mark.parametrize("status", [403, 429])
def test_pmi_group_stop_survives_private_handoff_and_l1_integration(tmp_path, setup, status):
    from baibai_engine.data_collection.receipts.native_sources.store import record_source_run
    from baibai_jobs.observability.discord import render_source_failures

    store, _, _ = setup
    directory = tmp_path / "pmi-stop"
    directory.mkdir()
    first, sibling = "spglobal-jp-pmi-mfg", "spglobal-jp-pmi-svc"
    with closing(initialize_database(directory / "receipts.sqlite")) as conn, conn:
        record_source_run(
            conn,
            source_id=first,
            start=DAY,
            end=DAY,
            started_at=AT,
            status="failed",
            record_count=0,
            error_message="private HTTP response",
        )
    failures = [
        {
            "source_id": first,
            "status": "failed",
            "http_status": status,
            "error_types": ["ProviderFetchStoppedError", "SourceWithheldError", "HTTPError"]
            if status == 403
            else ["ProviderRateLimitError", "HTTPError"],
        },
        {"source_id": sibling, "status": "failed", "blocked_by_source_id": first},
    ]
    (directory / "result.json").write_text(
        json.dumps(
            {
                "group": "spglobal_pmi",
                "started_at": AT.isoformat(),
                "asof": DAY.isoformat(),
                "sources": failures,
            }
        )
    )
    before = (directory / "receipts.sqlite").read_bytes()
    save_handoff(store, "pmi-stop", directory)
    report = run(tmp_path, setup)
    assert report["l1_published"]
    assert report["l1_sealed"]
    assert report["handoffs"][0]["result"]["acquisition_failures"] == failures
    assert not report["handoffs"][0]["failed"]
    if status == 403:
        assert not render_source_failures(report)
    else:
        assert render_source_failures(report) == [
            "要確認: economic-spglobal_pmi / 取得失敗1件・未試行1件"
        ]
    assert (directory / "receipts.sqlite").read_bytes() == before
    with closing(sqlite3.connect(tmp_path / "run.sqlite")) as conn:
        assert conn.execute("SELECT source_id, status FROM economic_source_runs").fetchall() == [
            (first, "failed")
        ]


@pytest.mark.parametrize(
    ("group", "source"), [("fred_csv", SOURCE), ("boj", "boj-bank-lending-yoy")]
)
def test_unsealed_recheck_uses_complete_response_proof_and_next_acquisition_advances(
    tmp_path, setup, monkeypatch, capsys, group, source
):
    from baibai_engine.data_collection.receipts.native_sources.handoff import export_receipts
    from baibai_engine.data_collection.receipts.native_sources.records import store_snapshot
    from baibai_jobs.integration.sources import main as check
    from baibai_jobs.observability.discord import render_source_failures

    store, _, _ = setup

    def received(path, value, clock):
        with closing(initialize_database(path)) as conn, conn:
            if group == "fred_csv":
                confirm_source_response(
                    conn,
                    source_id=source,
                    fetched_at=clock,
                    records_by_day={DAY: [{"value": value}]},
                )
            else:
                store_snapshot(
                    conn,
                    source_id=source,
                    observed_at=DAY,
                    fetched_at=clock,
                    records=[{"value": value}],
                )

    def publish(packet, name, clock):
        (packet / "result.json").write_text(
            json.dumps(
                {
                    "group": group,
                    "sources": [{"source_id": source, "status": "ok"}],
                    "started_at": clock.isoformat(),
                    "asof": DAY.isoformat(),
                }
            )
        )
        save_test_handoff(store, group + "-" + name, packet, group)

    for index, value in enumerate("AAB"):
        packet = tmp_path / f"stage-{index}"
        packet.mkdir()
        clock = AT + timedelta(hours=index)
        received(packet / "receipts.sqlite", value, clock)
        publish(packet, str(index), clock)
    namespace = FRED_HANDOFF_NAMESPACE if group == "fred_csv" else "economic-sources"
    immutable = {
        key: value.body
        for key, value in store.values.items()
        if key.startswith(f"coordination/{namespace}/")
    }
    real = store.put_file

    def stop(key, *args, **kwargs):
        if key.endswith("/integrated.json"):
            raise R2Error("stop after confirmed canonical before seal")
        return real(key, *args, **kwargs)

    monkeypatch.setattr(store, "put_file", stop)
    with pytest.raises(R2Error):
        run(tmp_path, setup)
    initial = json.loads((tmp_path / "run/applied.json").read_text())
    assert initial["l1_published"]
    assert not any(item["failed"] for item in initial["handoffs"])
    monkeypatch.setattr(store, "put_file", real)
    retried = run(tmp_path, setup, "retry")
    failed = [item for item in retried["handoffs"] if item["failed"]]
    # FRED proves the old A recheck against A before the later B. A generic
    # scoped receipt lacks that complete-response proof and remains recoverable.
    recovery = group != "fred_csv"
    assert [item["entry"]["stage_id"] for item in failed] == ([group + "-1"] if recovery else [])
    if recovery:
        assert failed[0]["result"]["late_recovery_required"]
    assert check(["check", "--directory", str(tmp_path / "retry")]) == int(recovery)
    assert json.loads(capsys.readouterr().out)["integration_status"] == (
        "failed" if recovery else "completed"
    )
    assert bool(render_source_failures(retried)) is recovery
    marker = f"coordination/{namespace}/{group}-1/integrated.json"
    marker_status = "needs_explicit_recovery" if recovery else "integrated"
    assert json.loads(store.get_bytes(marker))["status"] == marker_status
    assert retried["l1_published"]
    assert retried["l1_sealed"]
    assert len(retried["inputs_updated"]) == 16
    for key, body in immutable.items():
        assert store.get_bytes(key) == body

    # Both acquisition inputs omit old bodies; BOJ retains the exact day and
    # confirmation metadata while canonical keeps every adopted original.
    input_db = tmp_path / "source-input.sqlite"
    metadata = load_input(store, "economic-" + group, input_db, tmp_path / "input")
    assert metadata["canonical_generations"] == {
        "economic_etag": store.head("indicators.sqlite").etag
    }
    input_confirmation = None
    with closing(sqlite3.connect(input_db)) as conn:
        assert conn.execute("SELECT count(*) FROM economic_source_records").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM economic_source_documents").fetchone()[0] == 0
        if recovery:
            assert conn.execute(
                "SELECT observed_at FROM economic_boj_bank_lending_yoy_input_days"
            ).fetchall() == [(DAY.isoformat(),)]
            input_confirmation = conn.execute(
                "SELECT * FROM economic_source_record_confirmations WHERE source_id=?",
                (source,),
            ).fetchone()
            assert input_confirmation is not None
            assert datetime.fromisoformat(input_confirmation[2]) == AT + timedelta(hours=2)
            assert datetime.fromisoformat(input_confirmation[3]) == AT + timedelta(hours=2)
    with closing(sqlite3.connect(tmp_path / "retry.sqlite")) as conn:
        assert next(read_snapshots(conn, DAY, DAY, source_id=source)).records == ({"value": "B"},)
        assert conn.execute("SELECT count(*) FROM economic_source_records").fetchone()[0] == 2
        if recovery:
            assert (
                conn.execute(
                    "SELECT * FROM economic_source_record_confirmations WHERE source_id=?",
                    (source,),
                ).fetchone()
                == input_confirmation
            )
    packet = tmp_path / "next-stage"
    packet.mkdir()
    clock = AT + timedelta(hours=3)
    received(input_db, "C", clock)
    export_receipts(input_db, packet / "receipts.sqlite", source_ids=[source], since=clock)
    publish(packet, "next", clock)
    next_report = run(tmp_path, setup, "next")
    assert len(next_report["handoffs"]) == 1
    assert not next_report["handoffs"][0]["failed"]
    assert next_report["l1_sealed"]
    assert next_report["inputs_updated"] == (["economic-boj"] if recovery else [])
    with closing(sqlite3.connect(tmp_path / "next.sqlite")) as conn:
        assert next(read_snapshots(conn, DAY, DAY, source_id=source)).records == ({"value": "C"},)
        assert conn.execute("SELECT count(*) FROM economic_source_records").fetchone()[0] == 3
    assert json.loads(store.get_bytes(marker))["status"] == marker_status


@pytest.mark.parametrize("initial_read_fails", [False, True])
def test_cli_logs_only_this_attempts_confirmed_publication(
    tmp_path, setup, monkeypatch, capsys, initial_read_fails
):
    from baibai_jobs.integration import economic_sources

    store, lease, _ = setup
    stage(tmp_path, store)
    directory = tmp_path / "cli"
    directory.mkdir()
    (directory / "applied.json").write_text(json.dumps({"l1_published": True, "asof": "old"}))
    monkeypatch.setattr(economic_sources, "Boto3R2Store", lambda **_: store)
    real_put, real_download = store.put_file, store.download_file

    def put(key, *args, **kwargs):
        if key.endswith("/integrated.json"):
            raise R2Error("private failure detail")
        return real_put(key, *args, **kwargs)

    def download(key, *args, **kwargs):
        if initial_read_fails:
            raise R2Error("private failure detail")
        return real_download(key, *args, **kwargs)

    monkeypatch.setattr(store, "put_file", put)
    monkeypatch.setattr(store, "download_file", download)
    assert (
        economic_sources.main(
            [
                "--directory",
                str(directory),
                "--db",
                str(tmp_path / "cli.sqlite"),
                "--asof",
                DAY.isoformat(),
                "--lease-handle",
                str(lease),
            ]
        )
        == 1
    )
    captured = capsys.readouterr()
    assert "private failure detail" not in captured.out + captured.err
    if initial_read_fails:
        assert captured.out == ""
    else:
        report = json.loads(captured.out)
        assert report["asof"] == DAY.isoformat()
        assert report["l1_published"]
        assert report["canonical_generations"] == {
            "economic_etag": store.head("indicators.sqlite").etag
        }
        assert report["handoffs"][0]["entry"]["stage_id"] == "fred_csv-one"
        assert len(report["handoffs"][0]["entry"]["manifest_sha256"]) == 64
        assert report["handoffs"][0]["result"]["late_recovery_required"] == []


def _first_retirement(store):
    group = "economic-boj"
    pointer = input_key(group)
    stage_id = json.loads(store.values[pointer].body)["stage_id"]
    return group, pointer, f"coordination/source-inputs/{stage_id}/handoff.json"


@pytest.mark.parametrize("fault", ["503", "read-timeout"])
@pytest.mark.parametrize("resume_boundary", ["delete", "old-manifest"])
def test_detached_retirement_failure_allows_l2_and_other_groups_but_bounds_one_group(
    tmp_path, setup, monkeypatch, fault, resume_boundary, capsys
):
    store, _, _ = setup
    run(tmp_path, setup, "first")
    group, pointer, old = _first_retirement(store)
    delete = store.delete_object

    def failure():
        if fault == "503":
            raise R2Error("known transient service reply", http_status=503)
        try:
            raise ReadTimeoutError(endpoint_url="https://private.invalid")
        except ReadTimeoutError as cause:
            raise R2Error("uncertain detached transport") from cause

    def unavailable(key):
        return failure() if key == old else delete(key)

    monkeypatch.setattr(store, "delete_object", unavailable)
    stage(tmp_path, store, name="new-boj", source="boj-bank-lending-yoy", group="boj")
    second = run(tmp_path, setup, "second", asof=DAY + timedelta(days=1))
    assert second["inputs_retirement_pending"] == {group: "verified_successor"}
    assert (_attempt(tmp_path / "second") / "base.sqlite").is_file()
    assert second["inputs_updated"] == [group]
    b = store.values[pointer]
    assert old in store.values
    fixed = store.get_verified_object
    if resume_boundary == "old-manifest":

        def old_manifest(key, **contract):
            return failure() if key == old else fixed(key, **contract)

        monkeypatch.setattr(store, "get_verified_object", old_manifest)
        monkeypatch.setattr(store, "delete_object", delete)
    third = run(tmp_path, setup, "third", asof=DAY + timedelta(days=2), log_publication=True)
    group_log = next(
        line
        for line in capsys.readouterr().err.splitlines()
        if f"phase=source_input group={group} " in line
    )
    assert "outcome=retirement_advance_blocked" in group_log
    assert "confirm_count=1" in group_log
    assert third["inputs_retirement_pending"] == {group: "advance_blocked"}
    assert third["inputs_updated"] == []
    assert third["inputs_reused"] == [
        "economic-" + g for g in acquisition_groups() if "economic-" + g != group
    ]
    assert store.values[pointer] is b
    assert old in store.values
    assert (tmp_path / "third.sqlite").read_bytes() == (tmp_path / "second.sqlite").read_bytes()

    # Same selected input may finish an older cleanup without creating another stage.
    monkeypatch.setattr(store, "get_verified_object", fixed)
    monkeypatch.setattr(store, "delete_object", delete)
    before = list(store.put_keys)
    resumed = run(tmp_path, setup, "cleanup", asof=DAY + timedelta(days=2), log_publication=True)
    group_log = next(
        line
        for line in capsys.readouterr().err.splitlines()
        if f"phase=source_input group={group} " in line
    )
    assert "outcome=reused" in group_log
    assert "confirm_count=2" in group_log
    assert "inputs_retirement_pending" not in resumed
    assert resumed["inputs_updated"] == []
    assert resumed["inputs_reused"] == ["economic-" + g for g in acquisition_groups()]
    assert store.put_keys == before
    assert store.values[pointer] is b
    assert old not in store.values


@pytest.mark.parametrize("status", [403, 429, None, "strict"])
def test_unclassified_or_refused_cleanup_never_attempts_another_remote_operation(
    tmp_path, setup, monkeypatch, status
):
    store, _, _ = setup
    run(tmp_path, setup, "first")
    _, _, old = _first_retirement(store)
    stage(tmp_path, store, name="new-boj", source="boj-bank-lending-yoy", group="boj")
    delete = store.delete_object
    observed = []

    def refused(key):
        if key != old:
            return delete(key)
        observed.append((len(store.get_keys), len(store.head_keys), len(store.put_keys)))
        if status == "strict":
            raise R2OperationStopped("confirmed policy stop")
        raise R2Error("external instruction not established", http_status=status)

    monkeypatch.setattr(store, "delete_object", refused)
    expected = R2OperationStopped if status == "strict" else R2Error
    with pytest.raises(expected):
        run(tmp_path, setup, "refused", asof=DAY + timedelta(days=1))
    assert observed == [(len(store.get_keys), len(store.head_keys), len(store.put_keys))]
    assert old in store.values


@pytest.mark.parametrize("fault", ["active-missing", "lease-lost", "retired-429"])
def test_deferred_old_manifest_read_requires_active_successor_and_owner(
    tmp_path, setup, monkeypatch, fault
):
    store, _, handle = setup
    run(tmp_path, setup, "first")
    _, pointer, old = _first_retirement(store)
    delete = store.delete_object

    def defer_once(key):
        if key == old:
            raise R2Error("defer detached deletion", http_status=503)
        return delete(key)

    monkeypatch.setattr(store, "delete_object", defer_once)
    stage(tmp_path, store, name="new-boj", source="boj-bank-lending-yoy", group="boj")
    run(tmp_path, setup, "second", asof=DAY + timedelta(days=1))
    monkeypatch.setattr(store, "delete_object", delete)
    b = store.values[pointer]
    if fault == "active-missing":
        b_stage = json.loads(b.body)["stage_id"]
        del store.values[f"coordination/source-inputs/{b_stage}/handoff.json"]
    fixed = store.get_verified_object
    last_read = []

    def old_manifest(key, **contract):
        if key != old:
            return fixed(key, **contract)
        if fault == "lease-lost":
            release(store, handle)
        last_read.append((len(store.get_keys), len(store.head_keys), len(store.put_keys)))
        raise R2Error(
            "failure on detached manifest", http_status=429 if fault == "retired-429" else 503
        )

    monkeypatch.setattr(store, "get_verified_object", old_manifest)
    with pytest.raises(LeaseError if fault == "lease-lost" else LakePublishError):
        run(tmp_path, setup, "third", asof=DAY + timedelta(days=2))
    assert last_read
    assert len(store.put_keys) == last_read[0][2]
    if fault == "retired-429":
        assert last_read == [(len(store.get_keys), len(store.head_keys), len(store.put_keys))]
    assert store.values[pointer] is b
    assert old in store.values
