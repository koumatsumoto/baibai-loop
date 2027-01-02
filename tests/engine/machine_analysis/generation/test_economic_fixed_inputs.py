"""Fixed metadata references originals, including adverse and absent evidence."""

import json
import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime, timedelta

import pytest
from tests.helpers.model_generation import publish_generation
from tests.helpers.r2_store import MemoryR2Store
from tests.helpers.tradingview_market import CLOCK, capture

import baibai_engine.machine_analysis.generation.economic_inputs as economic_inputs
from baibai_engine.data_collection.providers.jquants.flows import group_publications
from baibai_engine.data_collection.providers.tradingview.market_receipts import (
    retain_market_capture,
)
from baibai_engine.data_collection.receipts.native_sources.confirmations import (
    confirm_source_response,
)
from baibai_engine.data_collection.receipts.native_sources.documents import (
    SourceDocument,
    store_document,
)
from baibai_engine.data_collection.receipts.native_sources.handoff import accept_rechecks
from baibai_engine.data_collection.receipts.native_sources.records import (
    read_snapshots,
    store_snapshot,
)
from baibai_engine.data_collection.receipts.native_sources.store import initialize_database
from baibai_engine.machine_analysis.generation.contracts import InputSnapshot
from baibai_engine.machine_analysis.generation.economic_inputs import (
    EconomicInputSession,
    rebuild_economic_input,
)
from baibai_engine.machine_analysis.generation.query import read_generation
from baibai_engine.machine_analysis.generation.runners.market_reading import reading_snapshot
from baibai_engine.machine_analysis.generation.runners.reading_rules import DEFAULT_RULES_PATH
from baibai_engine.machine_analysis.observations.prices.tradingview_market import (
    stored_market_context,
)
from baibai_engine.storage.objects.r2 import LakePublishError
from baibai_jobs.integration.native_source_merge import merge_stores

ASOF = date(2026, 1, 5)
EVALUATED = CLOCK + timedelta(hours=1)
PERIOD = date(2026, 1, 1)


def seed(path, *, value="100000", at=CLOCK):
    with closing(initialize_database(path)) as connection, connection:
        confirm_source_response(
            connection,
            source_id="fred-payems",
            fetched_at=at,
            records_by_day={PERIOD: [{"PAYEMS": value}]},
        )


def run(path, identity, *, status="failed", at=CLOCK):
    with closing(initialize_database(path)) as connection, connection:
        connection.execute(
            "INSERT INTO economic_source_runs VALUES (?,?,?,?,?,?,?,?,?)",
            (
                identity,
                "fred-payems",
                "2026-01-01",
                "2026-01-05",
                at.isoformat(),
                at.isoformat(),
                status,
                1,
                "private diagnostic must not be saved",
            ),
        )


def freeze(store, path, **kwargs):
    return EconomicInputSession(store).retain(path, as_of=ASOF, evaluation_time=EVALUATED, **kwargs)


def current(path):
    return {
        "reading": reading_snapshot(path, asof=ASOF),
        "tradingview_market": stored_market_context(path, asof=ASOF, known_at=EVALUATED),
    }


def root(store, saved):
    return json.loads(
        store.values[
            "fixed-inputs/economic/v1/" + saved.descriptor["selection_sha256"] + ".json"
        ].body
    )


def test_cold_rebuild_uses_originals_not_current_adoption_runs_or_l2(tmp_path):
    path = tmp_path / "economic.sqlite"
    store = MemoryR2Store()
    seed(path)
    run(path, "failed")
    with closing(initialize_database(path)) as c:
        retain_market_capture(c, capture())
    expected = current(path)
    saved = freeze(store, path)
    assert rebuild_economic_input(store, path, saved).context == expected
    original_bytes = path.read_bytes()
    seed(path, value="200000", at=CLOCK + timedelta(minutes=2))
    run(path, "recovered", status="ok", at=CLOCK + timedelta(minutes=3))
    with closing(initialize_database(path)) as c:
        retain_market_capture(
            c, capture(receipt_id="failed-later", error=True, received=CLOCK + timedelta(minutes=4))
        )
    assert path.read_bytes() != original_bytes
    assert current(path) != expected
    after = path.read_bytes()
    assert rebuild_economic_input(store, path, saved).context == expected
    assert path.read_bytes() == after
    assert rebuild_economic_input(store, path, freeze(store, path)).context == current(path)
    assert all(b"private diagnostic" not in item.body for item in store.values.values())
    assert all(b'PAYEMS": "100' not in item.body for item in store.values.values())
    assert all(item.content_type == "application/json" for item in store.values.values())


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    ("balances", "expected"),
    [((1, 2), None), ((1, None, 2), None), ((0, 0), 0), ((0, None), 25)],
    ids=("conflict", "conflict-with-missing", "observed-zero", "confirmed-missing"),
)
def test_jquants_flow_adopts_one_publication_before_resolving_balances(
    tmp_path, balances, expected, reverse
):
    path = tmp_path / "indicators.sqlite"
    store = MemoryR2Store()
    asof, latest, earlier = date(2026, 11, 29), date(2026, 11, 26), date(2026, 11, 19)
    week, prior_week = date(2026, 11, 20), date(2026, 11, 13)
    close = date(2026, 11, 27)
    clock = datetime(2026, 11, 29, 10, 30, tzinfo=UTC)

    def record(published, period_end, balance):
        return {
            "Section": "TSEPrime",
            "PubDate": published.isoformat(),
            "StDate": (period_end - timedelta(days=4)).isoformat(),
            "EnDate": period_end.isoformat(),
            "FrgnBal": balance,
        }

    def retain_records(records, received):
        grouped = group_publications(records, start=earlier, end=asof + timedelta(days=1))
        with closing(initialize_database(path)) as connection, connection:
            for published, rows in grouped.items():
                store_snapshot(
                    connection,
                    source_id="jquants-trades-spec",
                    observed_at=published,
                    fetched_at=received,
                    records=rows,
                )

    retain_records(
        [
            record(earlier, prior_week, 25),
            record(latest, week, 17),
            record(asof + timedelta(days=1), week, 999),
        ],
        clock,
    )
    with closing(initialize_database(path)) as connection, connection:
        store_snapshot(
            connection,
            source_id="jquants-indices-topix",
            observed_at=close,
            fetched_at=clock,
            records=[{"Date": close.isoformat(), "C": 3000}],
        )
    correction = tuple(
        record(latest, week, value) for value in (balances[::-1] if reverse else balances)
    )
    retain_records(correction, clock + timedelta(minutes=1))
    session = EconomicInputSession(store)
    identity = session.retain(path, as_of=asof, evaluation_time=clock + timedelta(minutes=2))
    model = session.rebuild(path, identity)
    rows = {row["series_id"]: row for row in model.context["reading"]["series"]}
    flow = rows["jp.foreign_flows"]
    assert flow["latest_value"] == expected
    if expected is None:
        assert flow["observed_at"] is None
        assert flow["vintage_at"] is None
        assert flow["flags"] == ["source_unreadable"]
    else:
        observed, published = (week, latest) if expected == 0 else (prior_week, earlier)
        assert flow["observed_at"] == observed.isoformat()
        assert flow["vintage_at"] == published.isoformat() + "T00:00:00+00:00"
        assert flow["flags"] == []
    assert rows["jp.topix"]["latest_value"] == 3000
    assert rows["jp.topix"]["observed_at"] == close.isoformat()
    with closing(sqlite3.connect(path)) as connection:
        [saved] = read_snapshots(connection, latest, latest, source_id="jquants-trades-spec")
        assert saved.records == correction


def test_same_response_changes_only_root_not_period_metadata_or_body(tmp_path):
    path = tmp_path / "economic.sqlite"
    store = MemoryR2Store()
    seed(path)
    first = freeze(store, path)
    count = len(store.put_keys)
    seed(path, at=CLOCK + timedelta(minutes=3))
    second = freeze(store, path)
    assert first != second
    assert root(store, first)["months"] == root(store, second)["months"]
    assert len(store.put_keys) == count + 1
    with closing(sqlite3.connect(path)) as c, c:
        assert c.execute("SELECT COUNT(*) FROM economic_source_records").fetchone()[0] == 1
    assert (
        rebuild_economic_input(store, path, first).context
        == rebuild_economic_input(store, path, second).context
    )
    count = len(store.put_keys)
    assert freeze(store, path) == second
    assert len(store.put_keys) == count


def test_fred_failed_body_does_not_rewrite_native_selection_or_saved_read(tmp_path):
    path = tmp_path / "economic.sqlite"
    store = MemoryR2Store()
    seed(path)
    run(path, "original", status="ok")
    expected = current(path)
    saved_without_body = freeze(store, path)
    count = len(store.put_keys)
    tables = (
        "economic_source_records",
        "economic_source_record_confirmations",
        "economic_source_collection_confirmations",
        "economic_source_runs",
    )
    with closing(initialize_database(path)) as connection, connection:
        original_rows = {
            table: connection.execute(f"SELECT * FROM {table}").fetchall() for table in tables
        }
        assert not connection.execute("SELECT 1 FROM economic_source_documents").fetchone()
        store_document(
            connection,
            SourceDocument(
                source_id="fred-payems",
                request_key="history",
                source_url="https://example.test/payems.csv",
                content_type="text/csv",
                fetched_at=CLOCK,
                payload=b"\xffunreadable response",
                metadata={
                    "provider": "fred_csv",
                    "provider_series_id": "PAYEMS",
                    "frequency": "monthly",
                    "representation": "fred-csv-v1",
                },
            ),
        )
        assert original_rows == {
            table: connection.execute(f"SELECT * FROM {table}").fetchall() for table in tables
        }
    # Isolate the failure body from the existing failed-run input metadata.
    # It is extra L1 evidence, not a replacement for any fixed native row.
    assert freeze(store, path) == saved_without_body
    assert len(store.put_keys) == count
    assert current(path) == expected
    cold = rebuild_economic_input(store, path, saved_without_body)
    assert cold.context == expected
    assert cold.evaluation_time == EVALUATED


def test_scoped_confirmation_has_an_independent_saved_clock_and_cold_read(tmp_path, monkeypatch):
    path = tmp_path / "economic.sqlite"
    store = MemoryR2Store()
    with closing(initialize_database(path)):
        pass
    saved = []
    expected = []
    for hour, value in ((0, "2.01"), (3, "2.01"), (4, "3.01")):
        raw, accepted = tmp_path / f"raw{hour}", tmp_path / f"accepted{hour}"
        with closing(initialize_database(raw)) as connection, connection:
            store_snapshot(
                connection,
                source_id="nikkei-pbr",
                observed_at=PERIOD,
                fetched_at=CLOCK + timedelta(hours=hour),
                records=[
                    {"date_text": "2026.01.01", "weighted_text": value, "index_based_text": "2.80"}
                ],
            )
        assert not accept_rechecks(raw, path, accepted)["late_recovery_required"]
        merge_stores(accepted, path)
        saved.append(freeze(store, path))
        expected.append(current(path))
    assert expected[0] == expected[1]
    assert expected[1] != expected[2]
    assert root(store, saved[1])["confirmations"]["nikkei-pbr"] is None
    assert root(store, saved[0])["months"] != root(store, saved[1])["months"]

    inspected = []

    def read_projection(projection, **kwargs):
        with closing(sqlite3.connect(projection)) as connection:
            inspected.append(
                connection.execute(
                    "SELECT checked_at,adopted_fetched_at FROM economic_source_record_confirmations WHERE source_id='nikkei-pbr'"
                ).fetchone()
            )
            assert not connection.execute(
                "SELECT 1 FROM economic_source_collection_confirmations"
            ).fetchone()
        return reading_snapshot(projection, **kwargs)

    monkeypatch.setattr(economic_inputs, "reading_snapshot", read_projection)
    original = path.read_bytes()
    for selection, context in zip(saved, expected, strict=True):
        assert rebuild_economic_input(store, path, selection).context == context
    assert inspected == [
        tuple((CLOCK + timedelta(hours=hour)).isoformat(timespec="microseconds") for hour in pair)
        for pair in ((0, 0), (3, 0), (4, 4))
    ]
    assert path.read_bytes() == original


def test_old_receipt_metadata_has_no_new_null_field():
    wire = {"key": ["source", "day", "clock"], "sha256": "a" * 64, "confirmed": True}
    assert economic_inputs._Receipt.model_validate(wire).model_dump(mode="json") == wire


def test_absent_run_and_empty_source_do_not_acquire_later_evidence(tmp_path):
    path = tmp_path / "economic.sqlite"
    with closing(initialize_database(path)):
        pass
    store = MemoryR2Store()
    saved = freeze(store, path)
    expected = current(path)
    assert not root(store, saved)["months"]
    assert all(item is None for item in root(store, saved)["runs"].values())
    seed(path)
    run(path, "new-failure")
    assert rebuild_economic_input(store, path, saved).context == expected
    assert current(path) != expected


@pytest.mark.parametrize("damage", ["missing", "payload", "record_count"])
def test_lost_or_changed_original_does_not_fall_back(tmp_path, damage):
    path = tmp_path / "economic.sqlite"
    store = MemoryR2Store()
    seed(path)
    saved = freeze(store, path)
    seed(path, value="200000", at=CLOCK + timedelta(minutes=2))
    with closing(sqlite3.connect(path)) as c, c:
        if damage == "missing":
            c.execute(
                "DELETE FROM economic_source_records WHERE fetched_at=?",
                (CLOCK.isoformat(timespec="microseconds"),),
            )
        elif damage == "payload":
            c.execute(
                "UPDATE economic_source_records SET payload=? WHERE fetched_at=?",
                (b"changed", CLOCK.isoformat(timespec="microseconds")),
            )
        else:
            c.execute(
                "UPDATE economic_source_records SET record_count=99 WHERE fetched_at=?",
                (CLOCK.isoformat(timespec="microseconds"),),
            )
    with pytest.raises(ValueError, match="fixed economic original"):
        rebuild_economic_input(store, path, saved)


def test_current_confirmation_can_be_absent_without_reselecting(tmp_path):
    path = tmp_path / "economic.sqlite"
    store = MemoryR2Store()
    seed(path)
    saved = freeze(store, path)
    expected = current(path)
    with closing(sqlite3.connect(path)) as c, c:
        c.execute("DELETE FROM economic_source_record_confirmations")
        c.execute("DELETE FROM economic_source_collection_confirmations")
    assert rebuild_economic_input(store, path, saved).context == expected


def test_disappeared_period_stays_empty_after_later_return(tmp_path):
    path = tmp_path / "economic.sqlite"
    store = MemoryR2Store()
    seed(path)
    other = date(2026, 2, 1)
    with closing(initialize_database(path)) as c, c:
        confirm_source_response(
            c,
            source_id="fred-payems",
            fetched_at=CLOCK + timedelta(minutes=1),
            records_by_day={other: [{"PAYEMS": "100000"}]},
        )
    saved = freeze(store, path)
    expected = current(path)
    with closing(initialize_database(path)) as c, c:
        confirm_source_response(
            c,
            source_id="fred-payems",
            fetched_at=CLOCK + timedelta(minutes=2),
            records_by_day={PERIOD: [{"PAYEMS": "100000"}], other: [{"PAYEMS": "100000"}]},
        )
    assert current(path) != expected
    assert rebuild_economic_input(store, path, saved).context == expected


def test_original_timestamp_spelling_is_not_reformatted_in_a_locator(tmp_path):
    path = tmp_path / "economic.sqlite"
    store = MemoryR2Store()
    seed(path)
    with closing(sqlite3.connect(path)) as c, c:
        c.execute("UPDATE economic_source_records SET fetched_at=?", (CLOCK.isoformat(),))
        c.execute(
            "UPDATE economic_source_record_confirmations SET checked_at=?, adopted_fetched_at=?",
            (CLOCK.isoformat(), CLOCK.isoformat()),
        )
        c.execute(
            "UPDATE economic_source_collection_confirmations SET checked_at=?", (CLOCK.isoformat(),)
        )
    saved = freeze(store, path)
    assert rebuild_economic_input(store, path, saved).context == current(path)


def test_lost_metadata_put_acknowledgement_reuses_exact_object(tmp_path):
    path = tmp_path / "economic.sqlite"
    seed(path)

    class LostAckStore(MemoryR2Store):
        def put_file(self, *args, **kwargs):
            super().put_file(*args, **kwargs)
            raise LakePublishError("lost acknowledgement")

    store = LostAckStore()
    saved = freeze(store, path)
    assert len(store.put_keys) == len(store.values)
    assert rebuild_economic_input(store, path, saved).context == current(path)


@pytest.mark.parametrize("count", [200, 201, 205])
def test_tradingview_boundary_keeps_unusable_receipts_and_201st(tmp_path, count):
    path = tmp_path / "economic.sqlite"
    store = MemoryR2Store()
    with closing(initialize_database(path)) as c:
        for i in range(count):
            retain_market_capture(
                c,
                capture(
                    receipt_id=f"receipt-{i:03d}", received=CLOCK + timedelta(seconds=i), error=True
                ),
            )
    expected = current(path)
    assert expected["tradingview_market"]["history_bounded"] is (count > 200)
    saved = freeze(store, path)
    assert rebuild_economic_input(store, path, saved).context == expected
    rows = sum(len(json.loads(item.body).get("documents", [])) for item in store.values.values())
    assert rows == min(count, 201)


def test_tradingview_same_time_disagreement_and_cutoffs_are_fixed(tmp_path):
    path = tmp_path / "economic.sqlite"
    store = MemoryR2Store()
    with closing(initialize_database(path)) as c:
        retain_market_capture(c, capture(receipt_id="success"))
        retain_market_capture(c, capture(receipt_id="failure", error=True))
        retain_market_capture(
            c, capture(receipt_id="future", received=EVALUATED + timedelta(seconds=1))
        )
        retain_market_capture(
            c, capture(receipt_id="next-jst-day", received=datetime(2026, 1, 5, 15, tzinfo=UTC))
        )
    expected = current(path)
    assert expected["tradingview_market"]["quotes"][0]["status"] == "ambiguous_same_time"
    saved = freeze(store, path)
    assert rebuild_economic_input(store, path, saved).context == expected


def test_latest_matsui_unreadable_document_is_not_discarded(tmp_path):
    path = tmp_path / "economic.sqlite"
    store = MemoryR2Store()
    with closing(initialize_database(path)) as c, c:
        store_document(
            c,
            SourceDocument(
                source_id="matsui-margin",
                request_key="2026-02-05",
                fetched_at=datetime(2026, 2, 5, tzinfo=UTC),
                source_url="https://example.invalid/fixture",
                content_type="text/html",
                payload=b"<html>unreadable</html>",
                metadata={"receipt_jst_date": "2026-02-05"},
            ),
        )
    expected = current(path)
    matsui = next(
        s
        for s in expected["reading"]["series"]
        if s["series_id"] == "jp.matsui_margin_long_evaluation_pnl"
    )
    assert "source_unreadable" in matsui["flags"]
    saved = freeze(store, path)
    assert rebuild_economic_input(store, path, saved).context == expected
    with closing(sqlite3.connect(path)) as c, c:
        c.execute("UPDATE economic_source_documents SET metadata='{}'")
    with pytest.raises(ValueError, match="failed integrity"):
        rebuild_economic_input(store, path, saved)


def test_same_rule_stem_different_bytes_is_not_same_recipe(tmp_path):
    path = tmp_path / "economic.sqlite"
    seed(path)
    store = MemoryR2Store()
    rules = tmp_path / DEFAULT_RULES_PATH.name
    rules.write_bytes(DEFAULT_RULES_PATH.read_bytes())
    saved = freeze(store, path, rules_path=rules)
    rules.write_text(rules.read_text() + "\n# changed without renaming\n")
    with pytest.raises(ValueError, match="recipe differs"):
        rebuild_economic_input(store, path, saved, rules_path=rules)


def test_world_publication_change_preserves_fixed_economic_recipe(tmp_path, monkeypatch):
    path = tmp_path / "economic.sqlite"
    seed(path)
    store = MemoryR2Store()
    package = tmp_path / "baibai_engine"
    world = package / "world_economy/projection.py"
    shared = [
        package / "data_collection/catalog.yaml",
        package / "data_collection/providers/world_macro.py",
        package / "machine_analysis/observations/world_economy/macro.py",
        package / "machine_analysis/models/market_context/us_industry.py",
    ]
    for source in (world, *shared):
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text("initial")
    monkeypatch.setattr(
        economic_inputs, "__file__", str(package / "machine_analysis/generation/economic_inputs.py")
    )
    saved = freeze(store, path)
    world.write_text("World display changed")
    assert freeze(store, path) == saved
    assert rebuild_economic_input(store, path, saved).context == current(path)
    for source in shared:
        before = economic_inputs._recipe(DEFAULT_RULES_PATH)
        source.write_text("shared source or observation changed")
        assert economic_inputs._recipe(DEFAULT_RULES_PATH) != before
    with pytest.raises(ValueError, match="recipe differs"):
        rebuild_economic_input(store, path, saved)


def test_hash_only_legacy_or_tampered_descriptor_is_not_upgraded(tmp_path):
    path = tmp_path / "economic.sqlite"
    seed(path)
    store = MemoryR2Store()
    legacy = InputSnapshot(kind="sqlite_snapshot", reference="old", sha256="a" * 64)
    with pytest.raises(ValueError, match="fixed selection"):
        rebuild_economic_input(store, path, legacy)
    saved = freeze(store, path)
    altered = saved.model_copy(
        update={"descriptor": {"format": "economic-input-v1", "selection_sha256": "b" * 64}}
    )
    with pytest.raises(ValueError, match="digest-matching"):
        rebuild_economic_input(store, path, altered)


def test_saved_hash_only_generation_remains_readable_without_original_snapshot(tmp_path):
    from tests.helpers.model_generation import generation

    legacy = InputSnapshot(kind="sqlite_snapshot", reference="old", sha256="a" * 64)
    original = generation()
    original = original.model_copy(update={"inputs": {**original.inputs, "economic": legacy}})
    publish_generation(original, path=tmp_path / "runs.sqlite")
    restored = read_generation(original.generation_id, path=tmp_path / "runs.sqlite")
    assert restored == original
    assert restored.inputs["economic"].model_dump_json() == legacy.model_dump_json()
    with pytest.raises(ValueError, match="fixed selection"):
        rebuild_economic_input(
            MemoryR2Store(), tmp_path / "missing-old-economic.sqlite", restored.inputs["economic"]
        )


def test_missing_or_changed_selection_object_is_an_integrity_failure(tmp_path):
    path = tmp_path / "economic.sqlite"
    seed(path)
    store = MemoryR2Store()
    saved = freeze(store, path)
    key = "fixed-inputs/economic/v1/" + saved.descriptor["selection_sha256"] + ".json"
    store.store_object(key, b"{}")
    with pytest.raises(LakePublishError, match="missing or changed"):
        rebuild_economic_input(store, path, saved)


def test_job_openings_direct_read_pins_real_receipt_and_does_not_fall_back_to_ci(tmp_path):
    path = tmp_path / "raw.sqlite"
    remote = MemoryR2Store()
    old, direct = "estat-job-openings-ci", "estat-dashboard-job-openings-ratio"
    month, previous = date(2026, 11, 1), date(2026, 10, 1)
    received = datetime(2026, 12, 31, 1, 10, 30, tzinfo=UTC)
    asof = date(2026, 12, 30)

    def reading(saved):
        result = rebuild_economic_input(remote, path, saved).context
        return next(
            row
            for row in result["reading"]["series"]
            if row["series_id"] == "jp.job_openings_ratio"
        )

    def retain_direct(period, value, clock):
        with closing(initialize_database(path)) as connection, connection:
            store_snapshot(
                connection,
                source_id=direct,
                observed_at=period,
                fetched_at=clock,
                records=[
                    {
                        "@indicator": "0301020001000010010",
                        "@unit": "104",
                        "@stat": "00450222",
                        "@regionCode": "00000",
                        "@time": f"{period:%Y%m}00",
                        "@cycle": "1",
                        "@regionRank": "2",
                        "@isSeasonal": "2",
                        "@isProvisional": "0",
                        "$": value,
                    }
                ],
            )

    with closing(initialize_database(path)) as connection, connection:
        store_snapshot(
            connection,
            source_id=old,
            observed_at=previous,
            fetched_at=received - timedelta(days=1),
            records=[{"@unit": "倍", "$": "9.99"}],
        )
    # An old CI receipt does not substitute for an unseeded direct source.
    session = EconomicInputSession(remote)
    absent = session.retain(path, as_of=asof, evaluation_time=received - timedelta(seconds=1))
    assert reading(absent)["latest_value"] is None

    retain_direct(previous, "1.19", received)
    retain_direct(month, "1.20", received)
    saved = EconomicInputSession(remote).retain(
        path, as_of=asof, evaluation_time=received + timedelta(minutes=1)
    )
    chosen = root(remote, saved)
    assert direct in chosen["sources"]
    assert old not in chosen["sources"]
    assert direct in chosen["record_ranges"]
    assert old not in chosen["record_ranges"]
    expected = reading(saved)
    assert expected["latest_value"] == 1.20
    assert expected["observed_at"] == month.isoformat()
    assert expected["vintage_at"] == received.isoformat()
    assert expected["unit"] == "ratio"
    retain_direct(month, "1.21", received + timedelta(hours=1))
    assert reading(saved) == expected
    with closing(initialize_database(path)) as connection:
        assert next(read_snapshots(connection, previous, previous, source_id=old)).records == (
            {"@unit": "倍", "$": "9.99"},
        )
