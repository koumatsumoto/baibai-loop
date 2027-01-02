"""FRED acquisition needs a complete response, not a second native history."""

import gzip
import hashlib
import json
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pytest
import requests
from tests.helpers.native_handoff import publish_fixture_input
from tests.helpers.r2_store import MemoryR2Store

import baibai_engine.data_collection.acquisition.policy as policy
import baibai_engine.data_collection.acquisition.refresh as acquisition
import baibai_engine.data_collection.providers.fred as fred
import baibai_engine.data_collection.receipts.native_sources.store as native_store
import baibai_jobs.acquisition.source_inputs as inputs
import baibai_jobs.integration.economic_handoff as handoff
from baibai_engine.data_collection.catalog import SourceDefinition
from baibai_engine.data_collection.receipts.native_sources.confirmations import (
    confirm_source_response,
)
from baibai_engine.data_collection.receipts.native_sources.handoff import (
    EconomicReceiptConflict,
    accept_rechecks,
    export_receipts,
)
from baibai_engine.data_collection.receipts.native_sources.records import store_snapshot
from baibai_jobs.acquisition.economic_staging import load_handoff, save_handoff
from baibai_jobs.integration.native_source_merge import merge_stores, verify_stores

SOURCE = SourceDefinition(
    "fred-test", "fred_csv", "https://example.test/fred.csv", "monthly", "TEST"
)
GROUP = "economic-fred_csv"
WHEN = datetime(2026, 11, 1, tzinfo=UTC)
DAY = date(2026, 10, 1)
OTHER = date(2026, 9, 1)
TABLES = (*native_store.RECEIPT_KEYS, *native_store.CONFIRMATION_TABLES)


def csv(values):
    return "observation_date,TEST\n" + "".join(
        f"{day},{value}\n" for day, value in sorted(values.items())
    )


def rows(path, table):
    with closing(native_store.open_read_only_connection(path)) as conn:
        return sorted(tuple(row) for row in conn.execute(f"SELECT * FROM {table}"))


def state(path):
    return {table: rows(path, table) for table in TABLES}


def receive(path, hour, values):
    with closing(native_store.initialize_database(path)) as conn, conn:
        confirm_source_response(
            conn,
            source_id=SOURCE.source_id,
            fetched_at=WHEN + timedelta(hours=hour),
            records_by_day=fred.parse_fred_csv(SOURCE, csv(values)),
        )


@pytest.fixture
def work(tmp_path):
    return tmp_path


@pytest.fixture
def harness(monkeypatch):
    control = SimpleNamespace(clock=WHEN, payload="", requests=[], clock_reads=0)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            control.clock_reads += 1
            return control.clock.astimezone(tz or UTC)

    def fetch(_session, url, **kwargs):
        control.requests.append((url, kwargs.get("params")))
        if isinstance(control.payload, Exception):
            raise control.payload
        return control.payload if isinstance(control.payload, bytes) else control.payload.encode()

    for module in (acquisition, native_store, handoff, inputs, fred):
        monkeypatch.setattr(module, "datetime", Clock)
    monkeypatch.setattr(acquisition, "load_sources", lambda: {SOURCE.source_id: SOURCE})
    monkeypatch.setattr(policy, "load_sources", lambda: {SOURCE.source_id: SOURCE})
    monkeypatch.setattr(handoff, "load_economic_sources", lambda: {SOURCE.source_id: SOURCE})
    monkeypatch.setattr(fred, "fetch_bytes", fetch)
    monkeypatch.setattr(
        native_store.uuid,
        "uuid4",
        lambda: SimpleNamespace(hex=f"run{int(control.clock.timestamp())}"),
    )

    def acquire(root, seed, mode, hour, payload):
        clock_reads = control.clock_reads
        root.mkdir()
        control.clock = WHEN + timedelta(hours=hour)
        control.payload = payload
        database = root / "input.sqlite"
        if mode == "full":
            export_receipts(
                seed,
                database,
                source_ids=[SOURCE.source_id],
                since=datetime.min.replace(tzinfo=UTC),
            )
        else:
            assert mode == "empty"
            remote = MemoryR2Store()
            published = publish_fixture_input(
                remote,
                economic=seed,
                identity="test",
                asof=WHEN.date(),
                generations={"economic_etag": "fixed-seed"},
                group=GROUP,
            )
            assert published == f"{GROUP}-test"
            metadata = inputs.load_input(remote, GROUP, database, root / "loaded")
            assert metadata["canonical_generations"] == {"economic_etag": "fixed-seed"}
        seed_rows = state(database)
        if mode == "empty":
            assert all(not values for values in seed_rows.values())
        request_count = len(control.requests)
        packet = root / "packet"
        status = handoff.acquire("fred_csv", "", WHEN.date(), packet, database)
        assert len(control.requests) == request_count + 1
        assert control.requests[-1] == (SOURCE.source_url, None)
        handoff.validate_handoff(packet, "fred_csv")
        report = json.loads((packet / "result.json").read_text())
        assert report["sources"][0]["history_recovery_required"] is False
        acquire.clock_reads = control.clock_reads - clock_reads
        return packet / "receipts.sqlite", status, report, seed_rows

    return acquire


def integrate(raw, canonical, accepted):
    outcome = accept_rechecks(raw, canonical, accepted)
    merge_stores(accepted, canonical)
    verify_stores(accepted, canonical)
    return outcome


@pytest.mark.parametrize(
    "values",
    [
        {DAY: "A", OTHER: "B"},
        {DAY: "C", OTHER: "B"},
        {DAY: "A"},
        {DAY: ".", OTHER: "B"},
        {DAY: "A", OTHER: "B", date(1905, 1, 1): "new-old-period"},
    ],
)
def test_latest_complete_response_canonical_exact_match(work, harness, values):
    seed = work / "seed.sqlite"
    receive(seed, 0, {DAY: "A", OTHER: "B"})
    original = seed.read_bytes()
    final = []
    for mode in ("full", "empty"):
        canonical = work / f"canonical-{mode}.sqlite"
        canonical.write_bytes(original)
        raw, status, report, _ = harness(work / mode, seed, mode, 2, csv(values))
        assert status == 0
        assert report["sources"][0]["status"] == "ok"
        outcome = integrate(raw, canonical, work / f"accepted-{mode}.sqlite")
        assert not outcome["late_recovery_required"]
        final.append(state(canonical))
    assert final[0] == final[1]
    assert seed.read_bytes() == original
    assert set(rows(seed, "economic_source_records")) <= set(final[0]["economic_source_records"])


def test_stale_seed_a_b_a_and_canonical_only_disappearance(work, harness):
    seed = work / "seed.sqlite"
    receive(seed, 0, {DAY: "A"})
    final = []
    for mode in ("full", "empty"):
        canonical = work / f"canonical-{mode}.sqlite"
        canonical.write_bytes(seed.read_bytes())
        # Neither old full seed nor empty seed knows this canonical-only period.
        receive(canonical, 1, {DAY: "A", OTHER: "unknown-to-seed"})
        for index, value in enumerate(("B", "A"), 2):
            raw, status, _, _ = harness(
                work / f"{mode}-{index}", seed, mode, index, csv({DAY: value})
            )
            assert status == 0
            outcome = integrate(raw, canonical, work / f"accepted-{mode}-{index}.sqlite")
            assert not outcome["late_recovery_required"]
        final.append(state(canonical))
    assert final[0] == final[1]
    records = final[0]["economic_source_records"]
    assert [(row[2], row[3]) for row in records if row[1] == str(OTHER)][-1] == (
        (WHEN + timedelta(hours=2)).isoformat(timespec="microseconds"),
        0,
    )
    assert [
        json.loads(gzip.decompress(row[4]))[0]["TEST"] for row in records if row[1] == str(DAY)
    ] == ["A", "B", "A"]


@pytest.mark.parametrize(
    "payload",
    [
        requests.RequestException("synthetic timeout"),
        "observation_date,TEST\n",
        "observation_date,TEST\n2026-10-01\n",
        "observation_date,TEST,TEST\n2026-10-01,1,2\n",
        pytest.param(
            b'observation_date,TEST\r\n2026-09-01,"21.0\r\n2026-10-01,22.0\r\n',
            id="unclosed-quote-swallows-next-period",
        ),
        pytest.param(
            b'observation_date,TEST\n2026-10-01,"22.0"tail\n',
            id="trailing-text-after-closed-quote",
        ),
        b"\xffnot UTF-8",
        b'\xef\xbb\xbfTEST,observation_date,unused\r\n"1",2026-10-01\r\n',
        "observation_date,TEST\n2026-10-01," + "1" * 140_000,
    ],
)
def test_failure_keeps_canonical_originals_and_confirmation(work, harness, payload):
    seed = work / "seed.sqlite"
    receive(seed, 0, {DAY: "A", OTHER: "B"})
    before = state(seed)
    final = []
    for mode in ("full", "empty"):
        canonical = work / f"canonical-{mode}.sqlite"
        canonical.write_bytes(seed.read_bytes())
        raw, status, report, _ = harness(work / mode, seed, mode, 2, payload)
        assert status == 1
        assert report["sources"][0]["status"] == "failed"
        outcome = integrate(raw, canonical, work / f"accepted-{mode}.sqlite")
        assert not outcome["late_recovery_required"]
        after = state(canonical)
        for table in TABLES:
            if table not in {"economic_source_runs", "economic_source_documents"}:
                assert after[table] == before[table]
        assert after["economic_source_runs"][0][6] == "failed"
        assert after["economic_source_runs"][0][7] == 0
        assert not rows(raw, "economic_source_records")
        assert not rows(raw, "economic_source_collection_confirmations")
        documents = rows(raw, "economic_source_documents")
        if isinstance(payload, Exception):
            assert not documents
        else:
            assert len(documents) == 1
            document = documents[0]
            assert document[:5] == (
                SOURCE.source_id,
                "history",
                (WHEN + timedelta(hours=2)).isoformat(timespec="microseconds"),
                SOURCE.source_url,
                "text/csv",
            )
            assert document[5] == (payload if isinstance(payload, bytes) else payload.encode())
            assert json.loads(document[6]) == {
                "provider": "fred_csv",
                "provider_series_id": "TEST",
                "frequency": "monthly",
                "representation": "fred-csv-v1",
            }
            assert after["economic_source_documents"] == documents
        final.append(after)
    assert final[0] == final[1]


def test_quoted_multiline_cell_keeps_both_fred_periods(work, harness):
    seed = work / "seed.sqlite"
    receive(seed, 0, {OTHER: "21.0", DAY: "22.0"})
    body = (
        b'observation_date,TEST,note\r\n2026-09-01,"21.0","first, ""quoted""\r\n'
        b'second line"\r\n2026-10-01,22.0,"last"'
    )
    raw, status, report, _ = harness(work / "valid", seed, "empty", 2, body)
    assert status == 0
    assert report["sources"][0]["record_count"] == 2
    assert not rows(raw, "economic_source_documents")
    integrate(raw, seed, work / "accepted.sqlite")
    assert {
        row[1]: json.loads(gzip.decompress(row[4]))
        for row in rows(seed, "economic_source_records")
        if row[2] == (WHEN + timedelta(hours=2)).isoformat(timespec="microseconds")
    } == {
        str(OTHER): [
            {
                "observation_date": str(OTHER),
                "TEST": "21.0",
                "note": 'first, "quoted"\r\nsecond line',
            }
        ],
        str(DAY): [{"observation_date": str(DAY), "TEST": "22.0", "note": "last"}],
    }


@pytest.mark.parametrize(
    "body",
    [
        b'\xef\xbb\xbfTEST,observation_date,unused\r\n"1",2026-10-01,"kept, quoted"\r\n',
        csv({DAY: "."}).encode(),
    ],
)
def test_successful_native_handoff_bytes_and_clocks_stay_unchanged(
    work, harness, monkeypatch, body
):
    seed = work / "seed.sqlite"
    receive(seed, 0, {DAY: "0"})

    class NoFailureClock:
        @classmethod
        def now(cls, tz=None):
            pytest.fail("successful native acquisition must not read a failure receipt clock")

    monkeypatch.setattr(fred, "datetime", NoFailureClock)
    candidate, status, _, _ = harness(work / "candidate", seed, "empty", 2, body)
    clock_reads = harness.clock_reads
    assert status == 0
    assert not rows(candidate, "economic_source_documents")

    def previous_success(_self, source, *, session, context, **kwargs):
        # Prior success contract: fetch_text decoded UTF-8-sig before DictReader.
        received = fred.fetch_bytes(session, source.source_url, params=None, context=context)
        return fred.parse_fred_csv(source, received.decode("utf-8-sig"))

    monkeypatch.setattr(fred.FredSource, "fetch_records", previous_success)
    reference, status, _, _ = harness(work / "reference", seed, "empty", 2, body)
    assert status == 0
    assert harness.clock_reads == clock_reads
    assert state(candidate) == state(reference)
    assert (
        hashlib.sha256(candidate.read_bytes()).digest()
        == hashlib.sha256(reference.read_bytes()).digest()
    )
    # The acquisition input/receipt DBs add no whole successful response BLOB.
    assert (work / "candidate/input.sqlite").read_bytes() == (
        work / "reference/input.sqlite"
    ).read_bytes()


def test_failed_body_is_private_evidence_not_a_run_error_or_public_report(work, harness, capsys):
    seed = work / "seed.sqlite"
    receive(seed, 0, {DAY: "1"})
    marker = "private-body-marker-fred"
    body = f"observation_date,TEST\n{marker},1\n".encode()
    raw, status, report, _ = harness(work / "failed", seed, "empty", 2, body)
    assert status == 1
    assert report["sources"][0]["status"] == "failed"
    assert rows(raw, "economic_source_documents")[0][5] == body
    (run,) = rows(raw, "economic_source_runs")
    assert run[6:8] == ("failed", 0)
    assert run[-1] == "FRED CSV decode/parse failed: ValueError"
    captured = capsys.readouterr()
    assert marker not in captured.out + captured.err + json.dumps(report) + repr(run)


def test_repeated_invalid_body_stays_in_each_failed_stage_but_is_suppressed_in_canonical(
    work, harness
):
    seed, canonical = work / "seed.sqlite", work / "canonical.sqlite"
    receive(seed, 0, {DAY: "1"})
    with closing(native_store.initialize_database(seed)) as connection, connection:
        native_store.record_source_run(
            connection,
            source_id=SOURCE.source_id,
            start=DAY,
            end=DAY,
            started_at=WHEN,
            status="ok",
            record_count=1,
        )
    canonical.write_bytes(seed.read_bytes())
    original = state(seed)
    for hour, body, count in (
        (1, b"invalid CSV", 1),
        (2, b"invalid CSV", 1),
        (3, b"different invalid CSV", 2),
    ):
        raw, status, _, _ = harness(work / f"failure-{hour}", seed, "empty", hour, body)
        assert status == 1
        received = rows(raw, "economic_source_documents")
        assert len(received) == 1
        assert received[0][5] == body
        outcome = integrate(raw, canonical, work / f"accepted-{hour}.sqlite")
        assert not outcome["late_recovery_required"]
        current = state(canonical)
        assert len(current["economic_source_documents"]) == count
        assert all(current[table] == original[table] for table in native_store.CONFIRMATION_TABLES)
        assert current["economic_source_records"] == original["economic_source_records"]
        assert [row for row in current["economic_source_runs"] if row[6] == "ok"] == original[
            "economic_source_runs"
        ]
        assert [row[6:8] for row in current["economic_source_runs"] if row[6] != "ok"] == [
            ("failed", 0)
        ] * hour


CASES = [
    ({DAY: "A"}, [(3, {DAY: "A"})], {DAY: "A"}, False),
    ({DAY: "A"}, [(3, {DAY: "B"})], {DAY: "A"}, False),
    ({DAY: "A"}, [(3, {DAY: "A", OTHER: "new-at-3"})], {DAY: "A"}, False),
    ({DAY: "A"}, [(1, {DAY: "B"}), (3, {DAY: "A"})], {DAY: "A"}, True),
    ({DAY: "A"}, [(3, {DAY: "A"})], {DAY: "A", OTHER: "unseen-at-2"}, True),
    ({DAY: "A", OTHER: "B"}, [(3, {DAY: "A", OTHER: "B"})], {DAY: "A"}, True),
    ({DAY: "A"}, [(1, {DAY: "A", OTHER: "B"}), (3, {DAY: "A"})], {DAY: "A"}, True),
    ({DAY: "A", OTHER: "B"}, [(1, {DAY: "A"}), (3, {DAY: "A"})], {DAY: "A"}, False),
    ({DAY: "A"}, [(2, {DAY: "B"}), (3, {DAY: "A"})], {DAY: "B"}, False),
]


@pytest.mark.parametrize(
    ("initial", "history", "response", "late"),
    CASES,
    ids=[
        "same-since-0",
        "changed-only-after-response",
        "period-first-seen-later",
        "earlier-a-b-a-return",
        "unreceived-period",
        "omitted-period-then-restored",
        "earlier-disappearance",
        "already-proven-absence",
        "exact-clock-replay",
    ],
)
def test_complete_late_response_and_actual_receipt_clock(
    work, harness, initial, history, response, late
):
    seed = work / "seed.sqlite"
    receive(seed, 0, initial)
    seed_bytes = seed.read_bytes()
    for mode in ("full", "empty"):
        canonical = work / f"canonical-{mode}.sqlite"
        canonical.write_bytes(seed_bytes)
        for hour, values in history:
            receive(canonical, hour, values)
        before = state(canonical)
        raw, status, _, _ = harness(work / mode, seed, mode, 2, csv(response))
        assert status == 0
        raw_bytes = raw.read_bytes()
        checked = rows(raw, "economic_source_collection_confirmations")[0][1]
        assert checked == (WHEN + timedelta(hours=2)).isoformat(timespec="microseconds")
        outcome = integrate(raw, canonical, work / f"accepted-{mode}.sqlite")
        assert bool(outcome["late_recovery_required"]) is late, (mode, outcome)
        assert raw.read_bytes() == raw_bytes
        assert seed.read_bytes() == seed_bytes
        after = state(canonical)
        assert all(
            after[table] == before[table] for table in TABLES if table != "economic_source_runs"
        )
        assert after["economic_source_runs"][-1][4] == checked


@pytest.mark.parametrize("at_two", [{DAY: "B"}, {DAY: "A", OTHER: "B"}])
def test_old_complete_confirmation_same_clock_conflict_is_rejected(work, harness, at_two):
    seed = work / "seed.sqlite"
    receive(seed, 0, {DAY: "A"})
    for mode in ("full", "empty"):
        canonical = work / f"canonical-{mode}.sqlite"
        canonical.write_bytes(seed.read_bytes())
        receive(canonical, 2, at_two)
        receive(canonical, 3, {DAY: "A"})
        raw, status, _, _ = harness(work / mode, seed, mode, 2, csv({DAY: "A"}))
        assert status == 0
        before, raw_bytes = canonical.read_bytes(), raw.read_bytes()
        # A full input carries A@0 plus the real @2 recheck, rather than a new
        # A@2 raw row. The complete response still conflicts with known B@2.
        with pytest.raises(EconomicReceiptConflict):
            integrate(raw, canonical, work / f"accepted-{mode}.sqlite")
        assert canonical.read_bytes() == before
        assert raw.read_bytes() == raw_bytes


def test_legacy_unconfirmed_empty_is_not_historical_absence_proof(work, harness):
    seed = work / "seed.sqlite"
    with closing(native_store.initialize_database(seed)) as conn, conn:
        for day, value in ((DAY, "A"), (OTHER, "B")):
            store_snapshot(
                conn,
                source_id=SOURCE.source_id,
                observed_at=day,
                fetched_at=WHEN,
                records=[{"observation_date": str(day), "TEST": value}],
            )
        store_snapshot(
            conn,
            source_id=SOURCE.source_id,
            observed_at=OTHER,
            fetched_at=WHEN + timedelta(hours=1),
            records=[],
        )
    assert not rows(seed, "economic_source_record_confirmations")
    for mode in ("full", "empty"):
        canonical = work / f"canonical-{mode}.sqlite"
        canonical.write_bytes(seed.read_bytes())
        receive(canonical, 3, {DAY: "A"})
        # The real current absence anchor is @3, not the unconfirmed [] at @1.
        absent = next(
            row
            for row in rows(canonical, "economic_source_record_confirmations")
            if row[1] == str(OTHER)
        )
        assert absent[3] == (WHEN + timedelta(hours=3)).isoformat(timespec="microseconds")
        before = state(canonical)
        raw, status, _, _ = harness(work / mode, seed, mode, 2, csv({DAY: "A"}))
        assert status == 0
        outcome = integrate(raw, canonical, work / f"accepted-{mode}.sqlite")
        assert outcome["late_recovery_required"]
        after = state(canonical)
        assert all(
            after[table] == before[table] for table in TABLES if table != "economic_source_runs"
        )


def test_same_payload_with_different_record_count_is_not_noop(work, harness):
    seed = work / "seed.sqlite"
    receive(seed, 0, {DAY: "A"})
    canonical = work / "canonical.sqlite"
    canonical.write_bytes(seed.read_bytes())
    receive(canonical, 3, {DAY: "A"})
    raw, status, _, _ = harness(work / "empty", seed, "empty", 2, csv({DAY: "A"}))
    assert status == 0
    with closing(native_store.open_connection(raw)) as conn, conn:
        conn.execute("UPDATE economic_source_records SET record_count=2")
    before = state(canonical)
    outcome = integrate(raw, canonical, work / "accepted.sqlite")
    assert outcome["late_recovery_required"]
    after = state(canonical)
    assert all(after[table] == before[table] for table in TABLES if table != "economic_source_runs")


def test_actual_empty_input_replaces_verified_legacy_full_input(work, harness):
    seed = work / "canonical.sqlite"
    receive(seed, 0, {DAY: "A", OTHER: "B"})
    original = seed.read_bytes()
    remote = MemoryR2Store()
    legacy = work / "legacy"
    legacy.mkdir()
    export_receipts(
        seed,
        legacy / "receipts.sqlite",
        source_ids=[SOURCE.source_id],
        since=datetime.min.replace(tzinfo=UTC),
    )
    old_stage = GROUP + "-legacy"
    old_generations = {"economic_etag": "old"}
    (legacy / "result.json").write_text(
        json.dumps(
            {
                "group": GROUP,
                "canonical_generations": old_generations,
                "asof": WHEN.date().isoformat(),
            }
        )
    )
    save_handoff(remote, old_stage, legacy, namespace="source-inputs")
    remote.store_object(
        inputs.input_key(GROUP),
        json.dumps({"stage_id": old_stage, "canonical_generations": old_generations}).encode(),
    )
    old = work / "old.sqlite"
    inputs.load_input(remote, GROUP, old, work / "old", expected_stage=old_stage)
    assert rows(old, "economic_source_records")
    load_handoff(
        remote, old_stage, work / "fixed-old", namespace="source-inputs", input_group=GROUP
    )
    assert (work / "fixed-old/receipts.sqlite").read_bytes() == old.read_bytes()
    manifest_key = f"coordination/source-inputs/{old_stage}/handoff.json"
    old_body = json.loads(remote.values[manifest_key].body)["receipt_key"]

    # The real owner publishes the empty seed and retires only the detached legacy input.
    stage = publish_fixture_input(
        remote,
        economic=seed,
        identity="new",
        asof=WHEN.date(),
        generations={"economic_etag": "new"},
        group=GROUP,
    )
    assert stage == f"{GROUP}-new"
    new = work / "new.sqlite"
    metadata = inputs.load_input(remote, GROUP, new, work / "new", expected_stage=stage)
    assert metadata["canonical_generations"] == {"economic_etag": "new"}
    assert all(not values for values in state(new).values())
    assert remote.delete_keys == [old_body, manifest_key]
    assert seed.read_bytes() == original


def test_unseen_intermediate_change_is_not_hidden_by_equal_final_response(work, harness):
    seed, canonical = work / "seed.sqlite", work / "canonical.sqlite"
    receive(seed, 0, {DAY: "A"})
    canonical.write_bytes(seed.read_bytes())
    receive(canonical, 3, {DAY: "A"})
    raw, status, _, _ = harness(work / "empty", seed, "empty", 2, csv({DAY: "A"}))
    assert status == 0
    with closing(native_store.open_connection(raw)) as conn, conn:
        store_snapshot(
            conn,
            source_id=SOURCE.source_id,
            observed_at=DAY,
            fetched_at=WHEN + timedelta(hours=1),
            records=[{"observation_date": str(DAY), "TEST": "B"}],
        )
    raw_bytes, before = raw.read_bytes(), state(canonical)
    outcome = integrate(raw, canonical, work / "accepted.sqlite")
    assert outcome["late_recovery_required"]
    assert raw.read_bytes() == raw_bytes
    after = state(canonical)
    assert all(after[table] == before[table] for table in TABLES if table != "economic_source_runs")


def test_calendar_only_empty_does_not_create_a_historical_period(work, harness):
    seed, canonical = work / "seed.sqlite", work / "canonical.sqlite"
    receive(seed, 0, {DAY: "A"})
    with closing(native_store.open_connection(seed)) as conn, conn:
        store_snapshot(
            conn,
            source_id=SOURCE.source_id,
            observed_at=OTHER,
            fetched_at=WHEN,
            records=[],
        )
    canonical.write_bytes(seed.read_bytes())
    receive(canonical, 3, {DAY: "A"})
    raw, status, _, _ = harness(work / "empty", seed, "empty", 2, csv({DAY: "A"}))
    assert status == 0
    before = state(canonical)
    outcome = integrate(raw, canonical, work / "accepted.sqlite")
    assert not outcome["late_recovery_required"]
    after = state(canonical)
    assert all(after[table] == before[table] for table in TABLES if table != "economic_source_runs")


def test_late_absence_without_retained_proof_stays_recoverable(work, harness):
    seed = work / "seed.sqlite"
    receive(seed, 0, {DAY: "A", OTHER: "B"})
    receive(seed, 1, {DAY: "A"})
    for mode in ("full", "empty"):
        canonical = work / f"canonical-{mode}.sqlite"
        canonical.write_bytes(seed.read_bytes())
        receive(canonical, 3, {DAY: "A", OTHER: "C"})
        before = state(canonical)
        raw, status, _, _ = harness(work / mode, seed, mode, 2, csv({DAY: "A"}))
        assert status == 0
        raw_bytes = raw.read_bytes()
        outcome = integrate(raw, canonical, work / f"accepted-{mode}.sqlite")
        # Current confirmation now points to C. Only the old full seed retains
        # proof that [] at @1 was a received absence, not a legacy calendar row.
        assert bool(outcome["late_recovery_required"]) is (mode == "empty")
        assert raw.read_bytes() == raw_bytes
        after = state(canonical)
        assert all(
            after[table] == before[table] for table in TABLES if table != "economic_source_runs"
        )
