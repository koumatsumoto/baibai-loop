"""Scope reduction uses the calculation owners, not an independent window policy."""

import hashlib
import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from unittest import mock

import pytest
import yaml
from tests.helpers.option_chain import ASOF, _chain, _records
from tests.helpers.r2_store import MemoryR2Store

import baibai_engine.machine_analysis.generation.economic_inputs as fixed
import baibai_engine.machine_analysis.observations.economic_indicators.flows as flows
import baibai_engine.machine_analysis.observations.economic_indicators.reader as reader
from baibai_engine.data_collection.receipts.native_sources.confirmations import (
    confirm_source_response,
)
from baibai_engine.data_collection.receipts.native_sources.records import store_snapshot
from baibai_engine.data_collection.receipts.native_sources.store import initialize_database
from baibai_engine.machine_analysis.generation.contracts import InputSnapshot
from baibai_engine.machine_analysis.generation.runners.market_reading import (
    read_store_snapshot,
    reading_observation_ranges,
    reading_snapshot,
)
from baibai_engine.machine_analysis.generation.runners.reading_rules import (
    DEFAULT_RULES_PATH,
    load_reading_rules,
)
from baibai_engine.machine_analysis.observations.economic_indicators import options
from baibai_engine.machine_analysis.observations.economic_indicators.definitions import (
    load_definitions,
)
from baibai_engine.machine_analysis.observations.economic_indicators.formulas import (
    FORMULAS,
    DerivedFormula,
)
from baibai_engine.primitives.json import canonical_json

DAY = date(2026, 1, 5)
AT = datetime(2026, 1, 5, 6, tzinfo=UTC)


def selection(store, saved):
    return json.loads(
        store.values[fixed._PREFIX + saved.descriptor["selection_sha256"] + ".json"].body
    )


def test_shared_source_union_and_nested_monthly_requests_match_reader(monkeypatch):
    definitions = load_definitions().by_id()
    nested = replace(definitions["us.erp"], series_id="nested", reading_key="nested")
    monkeypatch.setitem(
        FORMULAS,
        "nested",
        DerivedFormula(
            inputs=("us.erp", "us.10y_2y_spread"),
            unit=nested.unit,
            compute=lambda values: 0.0,
        ),
    )
    series = (*definitions.values(), nested)
    requested = {
        "nested": (date(2024, 1, 17), date(2024, 2, 20)),
        "us.2y": (date(2023, 1, 1), date(2023, 1, 31)),
    }
    planned = reader.source_record_ranges(series=series, requested=requested)
    actual = {}

    def native(connection, definition, *, start, end, vintage_cutoff=None):
        previous = actual.get(definition.source_id, (start, end))
        actual[definition.source_id] = (min(previous[0], start), max(previous[1], end))
        return ()

    monkeypatch.setattr(reader, "read_native_series", native)
    with closing(sqlite3.connect(":memory:")) as connection:
        read = reader.build_store_observation_reader(connection, series=series)
        for series_id, bounds in requested.items():
            assert read(series_id, *bounds) == ()
    assert planned == actual
    assert planned[definitions["us.sp500_earnings_yield"].source_id][0] == date(2024, 1, 1)
    assert planned[definitions["us.10y"].source_id] == (date(2023, 1, 1), date(2024, 2, 20))


def test_flow_plan_matches_publication_read_not_aggregation_window(monkeypatch):
    series = load_definitions().series
    flow = next(item for item in series if item.provider == "jquants_flows")
    bounds = (date(2024, 1, 15), date(2024, 1, 31))
    cutoff = date(2024, 2, 10)
    actual = []

    def snapshots(connection, start, end, *, source_id):
        actual.append((source_id, start, end))
        return ()

    monkeypatch.setattr(flows, "read_snapshots", snapshots)
    with closing(sqlite3.connect(":memory:")) as connection:
        read = reader.build_store_observation_reader(
            connection, series=series, vintage_cutoff=cutoff
        )
        assert read(flow.series_id, *bounds) == ()
    planned = reader.source_record_ranges(
        series=series, requested={flow.series_id: bounds}, vintage_cutoff=cutoff
    )
    assert planned == {flow.source_id: (date.min, cutoff)}
    assert actual == [(flow.source_id, *planned[flow.source_id])]


def test_native_scope_skips_old_and_future_bodies_and_reduces_projection(tmp_path, monkeypatch):
    source = tmp_path / "native.sqlite"
    source_id = "cftc-cot-jpy"
    with closing(initialize_database(source)) as c, c:
        store_snapshot(
            c,
            source_id=source_id,
            observed_at=date(2026, 1, 1),
            fetched_at=AT,
            records=[{"noncomm_positions_long_all": "3", "noncomm_positions_short_all": "5"}],
        )
        # Invalid and large outside-window bytes must never be decoded or copied.
        for day in ("1990-01-01", "2030-01-01"):
            c.execute(
                "INSERT INTO economic_source_records VALUES (?,?,?,?,?)",
                (source_id, day, AT.isoformat(), 1, b"not-gzip" * 150_000),
            )
    expected = reading_snapshot(source, asof=DAY)
    before = source.read_bytes()
    store = MemoryR2Store()
    raw_rows = fixed.read_snapshot_rows
    retained = []

    statements = []

    def selected_rows(connection, *args, **kwargs):
        if kwargs["source_id"] == source_id:
            connection.set_trace_callback(statements.append)
        for row in raw_rows(connection, *args, **kwargs):
            retained.append(row[:3])
            yield row
        connection.set_trace_callback(None)

    original_row = fixed._row
    exact = []

    def row(connection, kind, key):
        exact.append((kind, key))
        return original_row(connection, kind, key)

    monkeypatch.setattr(fixed, "read_snapshot_rows", selected_rows)
    monkeypatch.setattr(fixed, "_row", row)
    saved = fixed.EconomicInputSession(store).retain(source, as_of=DAY, evaluation_time=AT)
    assert saved.descriptor["format"] == "economic-input-v3"
    assert [item[1] for item in retained] == ["2026-01-01"]
    assert len(statements) == 1  # The adopted receipt and its check time share one query.
    assert not exact  # Already-selected raw rows are not fetched a second time.
    root = selection(store, saved)
    assert root["v"] == 3
    assert root["record_ranges"][source_id][1] == DAY.isoformat()
    assert set(root["months"]) == {source_id + "/2026"}
    sizes = []

    def read_projection(path, **kwargs):
        sizes.append(path.stat().st_size)
        return reading_snapshot(path, **kwargs)

    monkeypatch.setattr(fixed, "reading_snapshot", read_projection)
    assert fixed.rebuild_economic_input(store, source, saved).context["reading"] == expected
    assert exact == [("records", retained[0])]
    assert sizes[0] < len(before) // 10
    assert source.read_bytes() == before


def test_custom_rule_window_and_yoy_lookback_are_saved_from_same_owner(tmp_path):
    source = tmp_path / "native.sqlite"
    with closing(initialize_database(source)):
        pass
    raw = yaml.safe_load(DEFAULT_RULES_PATH.read_text())
    raw["overrides"]["us.nonfarm_payrolls"] = {"percentile_window_years": 2, "statistic": "yoy"}
    rules_path = tmp_path / "custom-rules.yaml"
    rules_path.write_text(yaml.safe_dump(raw))
    definitions = load_definitions().series
    rules = load_reading_rules(rules_path)
    requested = reading_observation_ranges(series=definitions, rules=rules, asof=DAY)
    plan = reader.source_record_ranges(series=definitions, requested=requested)
    assert requested["us.nonfarm_payrolls"][0] < date(2024, 1, 5)
    store = MemoryR2Store()
    saved = fixed.EconomicInputSession(store).retain(
        source, as_of=DAY, evaluation_time=AT, rules_path=rules_path
    )
    actual = selection(store, saved)["record_ranges"]
    assert actual == {
        key: [start.isoformat(), end.isoformat()] for key, (start, end) in plan.items()
    }
    assert fixed.rebuild_economic_input(store, source, saved, rules_path=rules_path).context[
        "reading"
    ] == reading_snapshot(
        source,
        asof=DAY,
        rules_path=rules_path,
    )


def test_fred_subset_keeps_global_provenance_without_claiming_complete_projection(
    tmp_path, monkeypatch
):
    source = tmp_path / "native.sqlite"
    with closing(initialize_database(source)) as c, c:
        confirm_source_response(
            c,
            source_id="fred-payems",
            fetched_at=AT,
            records_by_day={
                date(1990, 1, 1): [{"PAYEMS": "100000"}],
                date(2026, 1, 1): [{"PAYEMS": "120000"}],
            },
        )
    store = MemoryR2Store()
    saved = fixed.EconomicInputSession(store).retain(source, as_of=DAY, evaluation_time=AT)
    root = selection(store, saved)
    assert root["confirmations"]["fred-payems"] is not None
    assert set(root["months"]) == {"fred-payems/2026"}

    def inspect_projection(path, **kwargs):
        with closing(sqlite3.connect(path)) as c:
            assert (
                c.execute("SELECT COUNT(*) FROM economic_source_record_confirmations").fetchone()[0]
                == 1
            )
            assert (
                c.execute(
                    "SELECT COUNT(*) FROM economic_source_collection_confirmations"
                ).fetchone()[0]
                == 0
            )
        return reading_snapshot(path, **kwargs)

    monkeypatch.setattr(fixed, "reading_snapshot", inspect_projection)
    assert fixed.rebuild_economic_input(store, source, saved).context[
        "reading"
    ] == reading_snapshot(source, asof=DAY)


def test_v1_selection_is_not_reinterpreted_as_narrowed_v2(tmp_path):
    descriptor = {"format": "economic-input-v1", "selection_sha256": "a" * 64}
    saved = InputSnapshot(
        kind="native_l1",
        reference="old-selection",
        sha256=hashlib.sha256(canonical_json(descriptor).encode()).hexdigest(),
        descriptor=descriptor,
    )
    store = MemoryR2Store()
    with pytest.raises(ValueError, match="saved economic fixed selection is required"):
        fixed.rebuild_economic_input(store, tmp_path / "not-opened.sqlite", saved)
    assert not store.get_keys


@pytest.mark.parametrize("different_window", [False, True])
def test_fixed_reading_shares_only_exact_option_chain_window(tmp_path, different_window):
    source_id = "jquants-options-n225"
    rules_path = DEFAULT_RULES_PATH
    if different_window:
        rules = yaml.safe_load(rules_path.read_text())
        rules["overrides"]["jp.n225_iv_term"] = {"percentile_window_years": 3}
        rules_path = tmp_path / "short-term-history.yaml"
        rules_path.write_text(yaml.safe_dump(rules))
    at = datetime(2026, 7, 29, 21, tzinfo=UTC)
    days = (date(2018, 7, 29), ASOF - timedelta(days=2), ASOF - timedelta(days=1), ASOF)

    def chain(day, *, extra=0.0):
        return _records(
            [
                *_chain(day + timedelta(days=16), level=extra),
                *_chain(day + timedelta(days=44), level=1.0 + extra),
            ],
            day,
        )

    with closing(initialize_database(tmp_path / "native.sqlite")) as connection:
        with connection:
            for day in days:
                store_snapshot(
                    connection,
                    source_id=source_id,
                    observed_at=day,
                    fetched_at=at,
                    records=chain(day),
                )
            # The selected empty revision remains missing; the older chain cannot revive it.
            store_snapshot(
                connection,
                source_id=source_id,
                observed_at=days[-2],
                fetched_at=at + timedelta(days=1),
                records=[],
            )
        independent = read_store_snapshot(connection, asof=ASOF, rules_path=rules_path)
        assert not connection.in_transaction
        connection.execute("BEGIN")
        read_raw = options.read_snapshots
        calls = []
        loaded = []

        def tracked(connection, start, end, *, source_id):
            calls.append((source_id, start, end))
            for original in read_raw(connection, start, end, source_id=source_id):
                loaded.append((original.observed_at, original.fetched_at, len(original.payload)))
                yield original

        with (
            mock.patch.object(options, "read_snapshots", side_effect=tracked),
            mock.patch.object(
                options, "option_iv_readings", wraps=options.option_iv_readings
            ) as calc,
        ):
            fixed = read_store_snapshot(connection, asof=ASOF, rules_path=rules_path)
        assert fixed == independent
        assert sorted(calls) == (
            [(source_id, date(2016, 7, 29), ASOF), (source_id, date(2023, 7, 29), ASOF)]
            if different_window
            else [(source_id, date(2016, 7, 29), ASOF)]
        )
        # The existing small calculated readings also cover overlapping windows, without
        # recalculating, retaining raw bodies or widening any one series' range.
        assert calc.call_count == 4
        assert len(loaded) == (7 if different_window else 4)
        assert sum(1 for day, _, _ in loaded if day == days[0]) == 1
        assert all(
            fetched == at + timedelta(days=1) for day, fetched, _ in loaded if day == days[-2]
        )
        connection.rollback()

        with connection:
            store_snapshot(
                connection,
                source_id=source_id,
                observed_at=ASOF,
                fetched_at=at + timedelta(days=2),
                records=chain(ASOF, extra=2.5),
            )
        connection.execute("BEGIN")
        revised = read_store_snapshot(connection, asof=ASOF, rules_path=rules_path)
        iv = next(row for row in fixed.series if row.series_id == "jp.n225_iv_30d")
        revised_iv = next(row for row in revised.series if row.series_id == "jp.n225_iv_30d")
        expected_iv = options.option_iv_readings(
            options.quotes_from_records(chain(ASOF, extra=2.5)), ASOF
        ).iv_30d
        assert revised_iv.latest_value == expected_iv
        assert revised_iv.latest_value > iv.latest_value
        assert revised == read_store_snapshot(connection, asof=ASOF, rules_path=rules_path)


def test_fixed_option_group_does_not_hide_invalid_selected_chain(tmp_path):
    at = datetime(2026, 7, 29, 21, tzinfo=UTC)
    source = "jquants-options-n225"
    records = _records(_chain(ASOF + timedelta(days=30)), ASOF)
    with closing(initialize_database(tmp_path / "native.sqlite")) as connection:
        with connection:
            store_snapshot(
                connection,
                source_id=source,
                observed_at=ASOF,
                fetched_at=at,
                records=records,
            )
            store_snapshot(
                connection,
                source_id=source,
                observed_at=ASOF,
                fetched_at=at + timedelta(days=1),
                records=[*records, records[0]],
            )
        with pytest.raises(ValueError, match="duplicate settlement"):
            read_store_snapshot(connection, asof=ASOF, rules_path=DEFAULT_RULES_PATH)
        connection.execute("BEGIN")
        with pytest.raises(ValueError, match="duplicate settlement"):
            read_store_snapshot(connection, asof=ASOF, rules_path=DEFAULT_RULES_PATH)
