"""BOJ planning needs ranges and received days, not past workbook/API values."""

import calendar
import json
import tempfile
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from tests.helpers.native_handoff import (
    accept_and_merge,
    prepare_acquisition_input,
    publish_fixture_input,
    receipt_state,
    recovery_plans,
)
from tests.helpers.provider_fixtures import _boj_workbook_bytes, _FakeResponse
from tests.helpers.r2_store import MemoryR2Store

import baibai_engine.data_collection.acquisition.refresh as acquisition
import baibai_jobs.acquisition.source_inputs as inputs
import baibai_jobs.integration.economic_handoff as handoff
from baibai_engine.data_collection.acquisition.policy import (
    acquisition_group_sources,
    recent_start,
    source_policy,
)
from baibai_engine.data_collection.catalog import load_sources
from baibai_engine.data_collection.providers.boj.timeseries import parse_boj_timeseries_json
from baibai_engine.data_collection.providers.boj.workbooks import parse_boj_xlsx
from baibai_engine.data_collection.receipts.native_sources import store
from baibai_engine.data_collection.receipts.native_sources.confirmations import confirm_snapshot
from baibai_engine.data_collection.receipts.native_sources.handoff import (
    EconomicReceiptConflict,
)
from baibai_engine.data_collection.receipts.native_sources.records import (
    read_snapshots,
    store_snapshot,
)
from baibai_engine.data_collection.transport.context import FetchContext

SOURCES = sorted(
    (
        item
        for item in load_sources().values()
        if source_policy(item).acquisition_group == "boj" and item.acquisition == "daily"
    ),
    key=lambda item: item.source_id,
)
GROUP = "economic-boj"
DAY = date(2026, 11, 6)
WHEN = datetime(2026, 11, 5, tzinfo=UTC)
WORKBOOK = "boj-mblong"
MONTHLY = "boj-cgpi"
DAILY = "boj-timeseries-strdclucon"
QUARTERLY = "boj-tankan-lmfg"
OMITTED_QUARTERLY = "boj-tankan-lnonmfg"
FAILED = "boj-cai"
RESEARCH_SOURCES = {
    "boj-stock-short-loan-rate",
    "boj-stock-long-loan-rate",
    "boj-building-service-private-price",
    "boj-building-service-public-price",
}


def _periods(item):
    if item.frequency == "quarterly":
        return [date(2024, 3, 1), date(2024, 6, 1), date(2026, 9, 1), date(2026, 12, 1)]
    if item.frequency == "daily":
        return [date(2024, 3, 1), date(2026, 10, 5), date(2026, 11, 5), DAY]
    return [date(2024, 3, 1), date(2025, 10, 1), date(2026, 10, 1), DAY.replace(day=1)]


def _primary(item):
    return _periods(item)[2 if item.frequency == "quarterly" else 3]


def _body(
    item, *, value=20, unit="original unit", provisional="provisional", old_value=10, omitted=()
):
    values = {
        day: value if day == _primary(item) else old_value if index == 0 else 30
        for index, day in enumerate(_periods(item))
        if day not in omitted
    }
    if item.provider == "boj":
        return _boj_workbook_bytes(
            [
                (None, day.replace(day=calendar.monthrange(day.year, day.month)[1]), cell, "p")
                for day, cell in values.items()
            ],
            metadata="Unit: " + unit,
            other_metadata=(5, provisional),
        )
    labels = [
        int(day.strftime("%Y%m%d"))
        if item.frequency == "daily"
        else day.year * 100 + day.month // 3
        if item.frequency == "quarterly"
        else int(day.strftime("%Y%m"))
        for day in values
    ]
    return json.dumps(
        {
            "STATUS": 200,
            "MESSAGE": "synthetic response metadata",
            "RESULTSET": [
                {
                    "SERIES_CODE": item.provider_series_id.split(":")[1],
                    "FREQUENCY": item.frequency.upper(),
                    "UNIT": unit,
                    "PROVISIONAL": provisional,
                    "VALUES": {
                        "SURVEY_DATES": labels,
                        "VALUES": list(values.values()),
                        "NOTE": "original period labels",
                    },
                }
            ],
        }
    ).encode()


def _records(item, **changes):
    body = _body(item, **changes)
    arguments = {"start": date(2024, 1, 1), "end": date(2026, 12, 31)}
    return (
        parse_boj_xlsx(item, body, **arguments)
        if item.provider == "boj"
        else parse_boj_timeseries_json(item, body.decode(), **arguments)
    )


def _seed(path):
    with closing(store.initialize_database(path)) as connection, connection:
        for index, item in enumerate(SOURCES):
            first = recent_start(item, DAY) - timedelta(days=20)
            for number, (start, end, status) in enumerate(
                (
                    (first, first + timedelta(days=3), "ok"),
                    (first + timedelta(days=4), first + timedelta(days=12), "failed"),
                    (date(1970, 1, 1), date(2010, 12, 31), "failed"),
                )
            ):
                connection.execute(
                    "INSERT INTO economic_source_runs VALUES (?,?,?,?,?,?,?,?,?)",
                    (
                        f"seed-{index}-{number}",
                        item.source_id,
                        start.isoformat(),
                        end.isoformat(),
                        WHEN.isoformat(timespec="microseconds"),
                        WHEN.isoformat(timespec="microseconds"),
                        status,
                        0,
                        None if status == "ok" else "synthetic failed history",
                    ),
                )
            for offset, records in ((5, []), (8, [{"partial": "retained original"}])):
                store_snapshot(
                    connection,
                    source_id=item.source_id,
                    observed_at=first + timedelta(days=offset),
                    fetched_at=WHEN,
                    records=records,
                )
            for day, records in _records(item).items():
                confirm_snapshot(
                    connection,
                    source_id=item.source_id,
                    observed_at=day,
                    fetched_at=WHEN,
                    records=records,
                )


@pytest.fixture
def source(monkeypatch):
    control = SimpleNamespace(
        clock=WHEN, serial=0, changes={}, failures=set(), calls=[], plans=[], current=None
    )

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return control.clock.astimezone(tz or UTC)

    def uid():
        control.serial += 1
        return SimpleNamespace(hex=f"run{int(control.clock.timestamp())}-{control.serial}")

    class Session:
        def get(self, url, **kwargs):
            item, start, end = control.current
            assert url == item.source_url
            params = kwargs["params"]
            if item.provider == "boj":
                assert params is None
            else:
                database, code = item.provider_series_id.split(":")
                expected = {"format": "json", "lang": "en", "db": database, "code": code}
                if item.frequency != "quarterly":
                    expected.update(startDate=start.strftime("%Y%m"), endDate=end.strftime("%Y%m"))
                assert params == expected
            control.calls.append((item.source_id, url, params))
            control.clock += timedelta(seconds=1)
            body = (
                b"invalid BOJ response"
                if item.source_id in control.failures
                else _body(item, **control.changes.get(item.source_id, {}))
            )
            return _FakeResponse(body)

        def close(self):
            pass

    class Context(FetchContext):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self.session.close()
            self.session = Session()

        def browser_fetcher(self):
            raise AssertionError("BOJ must not use a browser")

    fetch = acquisition.fetch_native_records

    def observed_fetch(item, *, start, end, context):
        control.current = item, start, end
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
    status = handoff.acquire("boj", selected, DAY, packet, database)
    handoff.validate_handoff(packet, "boj", selected or None)
    raw = packet / "receipts.sqlite"
    with closing(store.open_read_only_connection(raw)) as connection:
        assert not connection.execute(
            "SELECT 1 FROM sqlite_master WHERE name LIKE 'economic_boj_%_input_days'"
        ).fetchone()
    return raw, status, json.loads((packet / "result.json").read_text())


def test_daily_boj_plan_excludes_retained_on_demand_research_sources(tmp_path):
    registered = {
        item.source_id
        for item in load_sources().values()
        if source_policy(item).acquisition_group == "boj"
    }
    daily = {item.source_id for item in SOURCES}
    assert registered - daily >= RESEARCH_SOURCES
    assert {item.source_id for item in acquisition_group_sources("boj")} == daily

    canonical = tmp_path / "canonical.sqlite"
    _seed(canonical)
    observed = date(2026, 10, 1)
    with closing(store.open_connection(canonical)) as connection, connection:
        for source_id in RESEARCH_SOURCES:
            confirm_snapshot(
                connection,
                source_id=source_id,
                observed_at=observed,
                fetched_at=WHEN,
                records=[{"value": 20}],
            )
            store.record_source_run(
                connection,
                source_id=source_id,
                start=observed,
                end=DAY,
                started_at=WHEN,
                status="ok",
                record_count=1,
            )

    before = canonical.read_bytes()
    original = receipt_state(canonical)
    remote = MemoryR2Store()
    publish_fixture_input(
        remote,
        economic=canonical,
        identity="fixed",
        asof=DAY,
        generations={"economic_etag": "fixed-seed"},
        group=GROUP,
    )
    database = tmp_path / "input.sqlite"
    inputs.load_input(remote, GROUP, database, tmp_path / "loaded")
    current = receipt_state(database)
    assert not current["economic_source_records"]
    assert not current["economic_source_documents"]
    for table in ("economic_source_runs", *store.CONFIRMATION_TABLES):
        filtered = [
            row
            for row in original[table]
            if row[1 if table == "economic_source_runs" else 0] in daily
        ]
        assert current[table] == filtered
    assert canonical.read_bytes() == before


def test_workbook_and_api_plans_receipts_revisions_and_recovery_match_full_input(tmp_path, source):
    assert len(SOURCES) == 13
    assert {item.provider for item in SOURCES} == {"boj", "boj_timeseries"}
    results = []
    for mode in ("full", "planning"):
        with tempfile.TemporaryDirectory(dir=tmp_path) as temporary:
            root = Path(temporary)
            canonical = root / "canonical.sqlite"
            _seed(canonical)
            original, initial = receipt_state(canonical), recovery_plans(canonical, SOURCES, DAY)
            phases = []
            for phase in (1, 2, 3):
                source.clock, source.serial = WHEN + timedelta(days=phase), 0
                source.failures = {FAILED} if phase == 1 else set()
                source.changes = (
                    {
                        WORKBOOK: {"value": None, "unit": "revised unit", "provisional": "final"},
                        MONTHLY: {"value": "0", "unit": "rebased index", "provisional": "final"},
                        DAILY: {"omitted": [DAY]},
                        QUARTERLY: {
                            "value": None,
                            "old_value": 11,
                            "omitted": [date(2024, 6, 1)],
                            "unit": "revised D.I.",
                        },
                        OMITTED_QUARTERLY: {"omitted": [date(2026, 9, 1)]},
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
                    assert {call[0] for call in source.calls} == {
                        item.source_id for item in SOURCES
                    }
                    assert {
                        row["source_id"]
                        for row in report["sources"]
                        if row["history_recovery_required"]
                    } == {item.source_id for item in SOURCES if item.frequency != "quarterly"}
                    plans = recovery_plans(canonical, SOURCES, DAY)
                    for item in SOURCES:
                        old = initial[item.source_id]
                        gap_remains = phase == 1 and item.source_id == FAILED
                        assert plans[item.source_id] == (old[0] if gap_remains else (), old[1])
                        if item.frequency == "quarterly":
                            assert [plan for plan in source.plans if plan[0] == item.source_id] == [
                                (item.source_id, recent_start(item, DAY), DAY)
                            ]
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
                        for owner in (WORKBOOK, MONTHLY, QUARTERLY):
                            item = next(item for item in SOURCES if item.source_id == owner)
                            day = _primary(item)
                            snapshot = next(read_snapshots(connection, day, day, source_id=owner))
                            assert snapshot.records == tuple(
                                _records(item, **source.changes[owner])[day]
                            )
                            assert snapshot.fetched_at.date() != snapshot.observed_at
                        assert (
                            next(read_snapshots(connection, DAY, DAY, source_id=DAILY)).records
                            == ()
                        )
                        for owner, day in (
                            (QUARTERLY, date(2024, 6, 1)),
                            (OMITTED_QUARTERLY, date(2026, 9, 1)),
                        ):
                            snapshot = next(read_snapshots(connection, day, day, source_id=owner))
                            assert snapshot.fetched_at < source.clock - timedelta(days=1)
                            assert snapshot.records[0]["value"] in (20, 30)
                        assert not connection.execute(
                            "SELECT 1 FROM economic_source_collection_confirmations"
                        ).fetchone()
            final = receipt_state(canonical)
            assert set(original["economic_source_records"]) <= set(final["economic_source_records"])
            for owner in (WORKBOOK, MONTHLY):
                item = next(item for item in SOURCES if item.source_id == owner)
                assert (
                    len(
                        [
                            row
                            for row in final["economic_source_records"]
                            if row[:2] == (owner, _primary(item).isoformat())
                        ]
                    )
                    == 3
                )
            results.append(phases)
    assert results[0] == results[1]


@pytest.mark.parametrize("selected", [DAILY, QUARTERLY])
@pytest.mark.parametrize("hour", [1, 2, 3])
def test_stale_seed_return_to_a_uses_fresh_canonical_and_real_clock(
    tmp_path, source, selected, hour
):
    seed = tmp_path / "seed.sqlite"
    _seed(seed)
    original_bytes = seed.read_bytes()
    for mode in ("full", "planning"):
        with tempfile.TemporaryDirectory(dir=tmp_path) as temporary:
            root = Path(temporary)
            canonical = root / "canonical.sqlite"
            canonical.write_bytes(original_bytes)
            for index, (when, value) in enumerate(((2, 30), (hour, 20))):
                source.clock, source.serial = WHEN + timedelta(hours=when), 0
                source.changes, source.failures = {selected: {"value": value}}, set()
                with tempfile.TemporaryDirectory(dir=root) as work:
                    directory = Path(work)
                    raw, status, report = _acquire(directory, seed, mode, source, selected)
                    assert status == 0
                    assert [row["source_id"] for row in report["sources"]] == [selected]
                    assert {call[0] for call in source.calls} == {selected}
                    before = receipt_state(canonical)
                    if index == 1 and hour == 2:
                        with pytest.raises(EconomicReceiptConflict):
                            accept_and_merge(raw, canonical, directory / "accepted.sqlite")
                    else:
                        result = accept_and_merge(raw, canonical, directory / "accepted.sqlite")
                        assert bool(result["late_recovery_required"]) == (index == 1 and hour < 2)
                    if index == 1 and hour <= 2:
                        assert (
                            receipt_state(canonical)["economic_source_records"]
                            == before["economic_source_records"]
                        )
                    elif index == 1:
                        item = next(item for item in SOURCES if item.source_id == selected)
                        day = _primary(item)
                        with closing(store.open_read_only_connection(canonical)) as connection:
                            snapshot = next(
                                read_snapshots(connection, day, day, source_id=selected)
                            )
                            assert snapshot.records[0]["value"] == 20
                            assert snapshot.fetched_at >= WHEN + timedelta(hours=3)
    assert seed.read_bytes() == original_bytes
