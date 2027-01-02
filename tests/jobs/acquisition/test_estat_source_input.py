"""e-Stat requests and fresh-canonical acceptance do not need old native values."""

import json
import tempfile
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qsl

import pytest
from tests.helpers.native_handoff import (
    accept_and_merge,
    integrate_economic,
    prepare_acquisition_input,
    publish_fixture_input,
    receipt_state,
    recovery_plans,
)
from tests.helpers.provider_fixtures import _dashboard_payload, _estat_payload, _FakeResponse
from tests.helpers.r2_store import MemoryR2Store, VerifiedMemoryR2Store

import baibai_engine.data_collection.acquisition.refresh as acquisition
import baibai_jobs.acquisition.source_inputs as inputs
import baibai_jobs.integration.economic_handoff as handoff
from baibai_engine.data_collection.acquisition.policy import (
    recent_start,
    source_policy,
)
from baibai_engine.data_collection.catalog import load_sources
from baibai_engine.data_collection.receipts.native_sources import planning_inputs, store
from baibai_engine.data_collection.receipts.native_sources.confirmations import confirm_snapshot
from baibai_engine.data_collection.receipts.native_sources.handoff import (
    EconomicReceiptConflict,
)
from baibai_engine.data_collection.receipts.native_sources.records import (
    read_snapshots,
    store_snapshot,
)
from baibai_engine.data_collection.transport.context import FetchContext
from baibai_engine.machine_analysis.observations.economic_indicators.service import (
    IndicatorsService,
)

SOURCES = sorted(
    (
        item
        for item in load_sources().values()
        if source_policy(item).acquisition_group == "estat" and item.acquisition == "daily"
    ),
    key=lambda item: item.source_id,
)
GROUP = "economic-estat"
DAY = date(2026, 11, 6)
MONTH = DAY.replace(day=1)
WHEN = datetime(2026, 11, 5, tzinfo=UTC)
CPI = "estat-cpi"
WAGES = "estat-dashboard-nominal-wage-index"
UNEMPLOYMENT = "estat-dashboard-unemployment-sa"
FAILED = "estat-dashboard-real-wage-index"


def _native(item, month, *, value="20.0", unit="index", provisional="1"):
    if item.provider == "estat":
        query = item.provider_series_id.partition("?")[2]
        identity = {"@" + key[2:].lower(): value for key, value in parse_qsl(query)}
        period = f"{month.year:04d}00{month.month:02d}{month.month:02d}"
    else:
        query = dict(parse_qsl(item.source_url.partition("?")[2]))
        identity = {
            "@indicator": query["IndicatorCode"],
            "@cycle": query["Cycle"],
            "@isSeasonal": query["IsSeasonalAdjustment"],
            "@regionCode": query["RegionCode"],
            "@isProvisional": provisional,
        }
        period = f"{month.year:04d}{month.month:02d}00"
    return {**identity, "@time": period, "@unit": unit, "$": value}


def _seed(path):
    with closing(store.initialize_database(path)) as connection, connection:
        for index, item in enumerate(SOURCES):
            for number, (first, last, status) in enumerate(
                (
                    ("2025-10-01", "2025-10-03", "ok"),
                    ("2025-10-04", "2025-10-20", "failed"),
                    ("1970-01-01", "2025-01-31", "failed"),
                )
            ):
                connection.execute(
                    "INSERT INTO economic_source_runs VALUES (?,?,?,?,?,?,?,?,?)",
                    (
                        f"seed-{index}-{number}",
                        item.source_id,
                        first,
                        last,
                        WHEN.isoformat(timespec="microseconds"),
                        WHEN.isoformat(timespec="microseconds"),
                        status,
                        0,
                        None if status == "ok" else "synthetic failed history",
                    ),
                )
            store_snapshot(
                connection,
                source_id=item.source_id,
                observed_at=date(2025, 10, 5 + index % 4),
                fetched_at=WHEN,
                records=[] if index % 2 == 0 else [{"old": "retained partial response"}],
            )
            confirm_snapshot(
                connection,
                source_id=item.source_id,
                observed_at=MONTH,
                fetched_at=WHEN,
                records=[_native(item, MONTH)],
            )


@pytest.fixture
def source(monkeypatch):
    control = SimpleNamespace(
        clock=WHEN,
        serial=0,
        changes={},
        failures=set(),
        calls=[],
        plans=[],
        current=None,
        api_bodies={},
    )
    monkeypatch.setenv("ESTAT_APP_ID", "synthetic-estat-app-id")

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return control.clock.astimezone(tz or UTC)

    def uid():
        control.serial += 1
        return SimpleNamespace(hex=f"run{int(control.clock.timestamp())}-{control.serial}")

    class Session:
        def get(self, url, **kwargs):
            item, end = control.current
            assert url == item.source_url
            params = kwargs["params"]
            if item.provider == "estat":
                data_id, _, query = item.provider_series_id.partition("?")
                assert params == {
                    "appId": "synthetic-estat-app-id",
                    "statsDataId": data_id,
                    "metaGetFlg": "N",
                    "cntGetFlg": "N",
                    **dict(parse_qsl(query)),
                }
            else:
                assert params == {"TimeFrom": "19480100", "TimeTo": f"{end:%Y%m}00"}
            control.calls.append((item.source_id, url, params.copy()))
            control.clock += timedelta(seconds=1)
            if (body := control.api_bodies.get(item.source_id)) is not None:
                return _FakeResponse(body)
            if item.source_id in control.failures:
                payload = (
                    {"GET_STATS_DATA": {"RESULT": {"STATUS": 100, "ERROR_MSG": "unavailable"}}}
                    if item.provider == "estat"
                    else {"GET_STATS": {"RESULT": {"status": "1", "errorMsg": "unavailable"}}}
                )
                return _FakeResponse(json.dumps(payload).encode())
            change = control.changes.get(item.source_id, {})
            records = [
                _native(item, month)
                for month in (date(2000, 1, 1), date(2025, 10, 1), date(2026, 10, 1))
            ]
            if change != "omit":
                records.append(_native(item, MONTH, **change))
            text = (
                _estat_payload(records)
                if item.provider == "estat"
                else _dashboard_payload([{"VALUE": record} for record in records])
            )
            return _FakeResponse(text.encode())

        def close(self):
            pass

    class Context(FetchContext):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self.session.close()
            self.session = Session()

        def browser_fetcher(self):
            raise AssertionError("e-Stat must not use a browser")

    fetch = acquisition.fetch_native_records

    def observed_fetch(item, *, start, end, context):
        control.current = item, end
        control.plans.append((item.source_id, start, end))
        return fetch(item, start=start, end=end, context=context)

    for module in (acquisition, handoff, inputs, store):
        monkeypatch.setattr(module, "datetime", Clock)
    monkeypatch.setattr(acquisition, "FetchContext", Context)
    monkeypatch.setattr(acquisition, "fetch_native_records", observed_fetch)
    monkeypatch.setattr(store.uuid, "uuid4", uid)
    return control


def _acquire(directory, canonical, mode, source, selected=""):
    database = prepare_acquisition_input(
        directory, canonical, mode, group=GROUP, sources=SOURCES, day=DAY
    )
    source.calls.clear()
    source.plans.clear()
    packet = directory / "packet"
    status = handoff.acquire("estat", selected, DAY, packet, database)
    handoff.validate_handoff(packet, "estat", selected or None)
    raw = packet / "receipts.sqlite"
    with closing(store.open_read_only_connection(raw)) as connection:
        assert not connection.execute(
            "SELECT 1 FROM sqlite_master WHERE name LIKE 'economic_estat_%_input_days'"
        ).fetchone()
    return raw, status, json.loads((packet / "result.json").read_text())


def test_both_estat_providers_preserve_group_requests_receipts_and_recovery(tmp_path, source):
    assert len(SOURCES) == 16
    assert {item.provider for item in SOURCES} == {"estat", "estat_dashboard"}
    results = []
    for mode in ("full", "planning"):
        with tempfile.TemporaryDirectory(dir=tmp_path) as temporary:
            root = Path(temporary)
            canonical = root / "canonical.sqlite"
            _seed(canonical)
            original, initial = receipt_state(canonical), recovery_plans(canonical, SOURCES, DAY)
            assert len(set(initial.values())) == 4
            phases = []
            for phase in (1, 2, 3):
                source.clock, source.serial = WHEN + timedelta(days=phase), 0
                source.failures = {FAILED} if phase == 1 else set()
                source.changes = (
                    {
                        CPI: {"value": "21.0", "unit": "rebased index"},
                        WAGES: {"value": "null", "unit": "指数", "provisional": "2"},
                        UNEMPLOYMENT: "omit",
                    }
                    if phase == 2
                    else {}
                )
                with tempfile.TemporaryDirectory(dir=root) as work:
                    directory = Path(work)
                    raw, status, report = _acquire(directory, canonical, mode, source)
                    assert status == int(phase == 1)
                    raw_bytes = raw.read_bytes()
                    acceptance = accept_and_merge(raw, canonical, directory / "accepted.sqlite")
                    assert not acceptance["late_recovery_required"]
                    assert raw.read_bytes() == raw_bytes
                    assert {item[0] for item in source.calls} == {
                        item.source_id for item in SOURCES
                    }
                    assert all(row["history_recovery_required"] for row in report["sources"])
                    plans = recovery_plans(canonical, SOURCES, DAY)
                    for item in SOURCES:
                        old = initial[item.source_id]
                        expected = old[0] if phase == 1 and item.source_id == FAILED else ()
                        assert plans[item.source_id] == (expected, old[1])
                    phases.append(
                        (
                            receipt_state(raw),
                            receipt_state(canonical),
                            report,
                            acceptance,
                            source.calls[:],
                            source.plans[:],
                        )
                    )
                if phase == 2:
                    with closing(store.open_read_only_connection(canonical)) as connection:
                        for owner, expected in (
                            (CPI, {"value": "21.0", "unit": "rebased index"}),
                            (WAGES, {"value": "null", "unit": "指数", "provisional": "2"}),
                        ):
                            item = next(item for item in SOURCES if item.source_id == owner)
                            snapshot = next(
                                read_snapshots(connection, MONTH, MONTH, source_id=owner)
                            )
                            assert snapshot.records == (_native(item, MONTH, **expected),)
                        assert (
                            next(
                                read_snapshots(connection, MONTH, MONTH, source_id=UNEMPLOYMENT)
                            ).records
                            == ()
                        )
            assert set(original["economic_source_records"]) <= set(
                receipt_state(canonical)["economic_source_records"]
            )
            # Same content in phase 1 advances confirmation, not a new body vintage.
            changed = [
                row
                for row in receipt_state(canonical)["economic_source_records"]
                if row[:2] == (CPI, MONTH.isoformat())
            ]
            assert len(changed) == 3  # initial A, corrected B, and actual return to A
            results.append(phases)
    assert results[0] == results[1]


@pytest.mark.parametrize("mode", ["full", "planning"])
@pytest.mark.parametrize("annual_only", [False, True], ids=["empty-cells", "annual-only"])
def test_api_without_monthly_cells_does_not_withdraw_existing_cpi(
    tmp_path, source, mode, annual_only
):
    canonical = tmp_path / "canonical.sqlite"
    _seed(canonical)
    series = "jp.cpi.headline"
    service = IndicatorsService(canonical)
    before = service.get_range(series, start=MONTH, end=MONTH)
    assert [row.value for row in before.observations] == [20.0]

    source.clock = WHEN + timedelta(days=1)
    owner = next(item for item in SOURCES if item.source_id == CPI)
    rows = [{**_native(owner, MONTH), "@time": "2026100000"}] if annual_only else []
    source.api_bodies[CPI] = json.dumps(
        {
            "GET_STATS_DATA": {
                "RESULT": {"STATUS": 0},
                "STATISTICAL_DATA": {
                    "RESULT_INF": {"TOTAL_NUMBER": len(rows)},
                    "DATA_INF": {"VALUE": rows},
                },
            }
        }
    ).encode()

    with tempfile.TemporaryDirectory(dir=tmp_path) as work:
        directory = Path(work)
        raw, status, report = _acquire(directory, canonical, mode, source)
        assert status == 1
        assert {row["source_id"] for row in report["sources"] if row["status"] == "failed"} == {CPI}
        receipts = receipt_state(raw)
        assert {row[0] for row in receipts["economic_source_records"]} == {
            item.source_id for item in SOURCES if item.source_id != CPI
        }
        failed = [row for row in receipts["economic_source_runs"] if row[1] == CPI]
        assert len(failed) == 1
        assert failed[0][6:8] == ("failed", 0)
        assert "response contains no monthly cells" in failed[0][8]
        accept_and_merge(raw, canonical, directory / "accepted.sqlite")
    assert service.get_range(series, start=MONTH, end=MONTH) == before


@pytest.mark.parametrize("hour", [1, 2])
def test_late_or_conflicting_same_clock_estat_response_keeps_fresh_canonical(
    tmp_path, source, hour
):
    original = tmp_path / "seed.sqlite"
    _seed(original)
    original_bytes = original.read_bytes()
    for mode in ("full", "planning"):
        with tempfile.TemporaryDirectory(dir=tmp_path) as temporary:
            root = Path(temporary)
            canonical = root / "canonical.sqlite"
            canonical.write_bytes(original_bytes)
            for index, (when, value) in enumerate(((2, "30.0"), (hour, "40.0"))):
                source.clock, source.serial = WHEN + timedelta(hours=when), 0
                source.changes, source.failures = {CPI: {"value": value}}, set()
                with tempfile.TemporaryDirectory(dir=root) as work:
                    directory = Path(work)
                    raw, status, _ = _acquire(directory, original, mode, source, CPI)
                    assert status == 0
                    before = receipt_state(canonical)
                    if index == 1 and hour == 2:
                        with pytest.raises(EconomicReceiptConflict):
                            accept_and_merge(raw, canonical, directory / "accepted.sqlite")
                    else:
                        result = accept_and_merge(raw, canonical, directory / "accepted.sqlite")
                        assert bool(result["late_recovery_required"]) == (index == 1)
                    if index == 1:
                        assert (
                            receipt_state(canonical)["economic_source_records"]
                            == before["economic_source_records"]
                        )
    assert original.read_bytes() == original_bytes


def test_unknown_estat_planning_format_cannot_become_a_receipt_handoff(tmp_path):
    canonical = tmp_path / "canonical.sqlite"
    _seed(canonical)
    remote = MemoryR2Store()
    stage = publish_fixture_input(
        remote,
        economic=canonical,
        identity="unknown-wire",
        asof=DAY,
        generations={"economic_etag": "fixed"},
        group=GROUP,
    )
    assert stage == f"{GROUP}-unknown-wire"
    key = f"coordination/source-inputs/{GROUP}-unknown-wire/handoff.json"
    manifest = json.loads(remote.get_bytes(key))
    manifest["receipt_format"] = "estat-acquisition-input-v999"
    remote.store_object(key, json.dumps(manifest).encode())
    remote.get_keys.clear()
    with pytest.raises(ValueError, match="invalid source handoff manifest"):
        inputs.load_input(remote, GROUP, tmp_path / "rejected.sqlite", tmp_path / "download")
    assert not (tmp_path / "rejected.sqlite").exists()
    assert not any(key.endswith(".sqlite") for key in remote.get_keys)


def test_job_openings_migrates_old_input_through_owner_with_no_history_reacquisition(
    tmp_path, source, monkeypatch
):
    old = "estat-job-openings-ci"
    direct = "estat-dashboard-job-openings-ratio"
    active = {item.source_id for item in SOURCES}
    assert direct in active
    assert old not in active
    assert load_sources()[old].acquisition == "on_demand"
    assert load_sources()[direct].provider == "estat_dashboard"
    with pytest.raises(ValueError, match="source must belong"):
        handoff.selected_sources("estat", old)
    current_tables = planning_inputs._DAY_INPUTS[GROUP]
    old_tables = tuple(
        (old, "economic_estat_job_openings_ci_input_days") if name == direct else (name, table)
        for name, table in current_tables
    )
    canonical = tmp_path / "canonical.sqlite"
    with closing(store.initialize_database(canonical)) as connection, connection:
        store_snapshot(
            connection,
            source_id=old,
            observed_at=MONTH,
            fetched_at=WHEN,
            records=[{"$": "1.19", "@unit": "倍"}],
        )
    # Standalone first-history receipt, older than the ordinary revision window.
    first = date(2023, 1, 1)
    source.changes = {direct: {"value": "1.20", "unit": "104", "provisional": "0"}}
    source.clock = WHEN + timedelta(hours=1)
    outcomes = acquisition.refresh_sources([direct], db_path=canonical, start=first, end=DAY)
    assert len(outcomes) == 1
    assert len(source.calls) == 1
    assert source.plans == [(direct, first, DAY)]
    original = receipt_state(canonical)

    # The fixture UUID counter is shared with the real lease and input owner.
    def unique_uuid():
        source.serial += 1
        return SimpleNamespace(hex=f"{source.serial:032x}")

    monkeypatch.setattr(store.uuid, "uuid4", unique_uuid)
    remote = VerifiedMemoryR2Store()
    with monkeypatch.context() as previous:
        previous.setitem(planning_inputs._DAY_INPUTS, GROUP, old_tables)
        before = integrate_economic(remote, tmp_path / "old-owner", canonical, DAY)
        assert GROUP in before["inputs_updated"]
        old_pointer = json.loads(remote.values[inputs.input_key(GROUP)].body)
        old_manifest = "coordination/source-inputs/" + old_pointer["stage_id"] + "/handoff.json"
        inputs.load_input(remote, GROUP, tmp_path / "old-seed.sqlite", tmp_path / "old-read")
    source.calls.clear()
    source.plans.clear()
    with pytest.raises(ValueError, match="invalid acquisition coverage table"):
        inputs.load_input(remote, GROUP, tmp_path / "obsolete.sqlite", tmp_path / "obsolete")

    after = integrate_economic(remote, tmp_path / "new-owner", canonical, DAY)
    assert after["l1_published"]
    assert after["l1_sealed"]
    assert after["handoffs"] == []
    assert after["inputs_updated"] == [GROUP]
    assert set(after["inputs_reused"]) == set(before["inputs_updated"]) - {GROUP}
    assert "inputs_retirement_pending" not in after
    assert old_manifest not in remote.values
    assert receipt_state(canonical) == original
    assert not source.calls
    assert not source.plans
    seed = tmp_path / "current-seed.sqlite"
    inputs.load_input(remote, GROUP, seed, tmp_path / "current-read")
    with closing(store.open_read_only_connection(seed)) as connection:
        table = dict(current_tables)[direct]
        coverage = connection.execute(
            f"SELECT MIN(observed_at),MAX(observed_at),COUNT(*) FROM {table}"  # nosec B608
        ).fetchone()
        assert tuple(coverage) == (first.isoformat(), DAY.isoformat(), (DAY - first).days + 1)
        assert not connection.execute(
            "SELECT 1 FROM sqlite_master WHERE name='economic_estat_job_openings_ci_input_days'"
        ).fetchone()
    assert recovery_plans(seed, SOURCES, DAY)[direct] == ((), ())
    source.clock = WHEN + timedelta(days=1)
    assert handoff.acquire("estat", direct, DAY, tmp_path / "next-receipt", seed) == 0
    assert source.plans == [(direct, recent_start(load_sources()[direct], DAY), DAY)]
    assert [item[0] for item in source.calls] == [direct]
