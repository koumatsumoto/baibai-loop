"""TSR complete archive: a fresh receipt, an empty seed and local month selection."""

import json
from contextlib import closing
from datetime import UTC, date, datetime, timedelta

import pytest
import requests
from tests.helpers.provider_fixtures import _FakeResponse
from tests.helpers.r2_store import MemoryR2Store

import baibai_engine.data_collection.acquisition.refresh as acquisition
import baibai_engine.data_collection.providers.tsr.bankruptcies as tsr
import baibai_engine.data_collection.receipts.native_sources.store as native_store
import baibai_jobs.acquisition.source_inputs as inputs
import baibai_jobs.integration.economic_handoff as handoff
from baibai_engine.data_collection.acquisition.policy import recent_start
from baibai_engine.data_collection.catalog import require_source
from baibai_engine.data_collection.receipts.native_sources.documents import (
    SourceDocument,
    store_document,
)
from baibai_engine.data_collection.receipts.native_sources.handoff import (
    accept_rechecks,
    export_receipts,
)
from baibai_engine.machine_analysis.observations.economic_indicators.service import (
    IndicatorsService,
)
from baibai_jobs.acquisition.economic_staging import load_handoff
from baibai_jobs.integration.native_source_merge import merge_stores, verify_stores

SOURCE = "tsr-bankruptcies"
GROUP = "economic-tsr_bankruptcies"
DAY = date(2026, 11, 6)
WHEN = datetime(2026, 11, 6, 1, tzinfo=UTC)
MONTH = date(2026, 9, 1)


def body(value=100, *, padding=0):
    return json.dumps(
        [
            {
                "period_division": "月次",
                "title": f"2026年9月の全国企業倒産{value}件",
                "original_notes": "synthetic TSR original body " + "x" * padding,
            }
        ],
        ensure_ascii=False,
    ).encode()


def document(when=WHEN, payload=None):
    return SourceDocument(
        source_id=SOURCE,
        request_key="history",
        source_url=require_source(SOURCE).source_url,
        content_type="application/json",
        fetched_at=when,
        payload=body() if payload is None else payload,
        metadata={"params": {"data": "data"}},
    )


def run(conn, first, last, *, when=WHEN, status="ok"):
    native_store.record_source_run(
        conn,
        source_id=SOURCE,
        start=first,
        end=last,
        started_at=when,
        status=status,
        record_count=int(status == "ok"),
        error_message="synthetic failure" if status == "failed" else None,
    )


def save(path, item, *, status="ok"):
    with closing(native_store.initialize_database(path)) as conn, conn:
        store_document(conn, item)
        run(
            conn,
            recent_start(require_source(SOURCE), DAY),
            DAY,
            when=item.fetched_at,
            status=status,
        )


def rows(path, table):
    with closing(native_store.open_read_only_connection(path)) as conn:
        return sorted(tuple(row) for row in conn.execute(f"SELECT * FROM {table}"))  # nosec B608


def publish(remote, path, identity, monkeypatch, *, full_seed=False):
    with monkeypatch.context() as patch:
        if full_seed:
            # Equivalence control only: read a complete fixture through the same public entry.
            patch.setattr(
                inputs,
                "export_economic_receipts",
                lambda source, target, **kwargs: export_receipts(
                    source, target, source_ids=[SOURCE], since=kwargs["since"]
                ),
            )
        result = inputs.publish_inputs(
            remote,
            market=path.parent / "unused-market.sqlite",
            economic=path,
            identity=identity,
            asof=DAY,
            generations={"economic_etag": identity},
            only_group=GROUP,
        )
    assert result == {"updated": [GROUP], "failed": []}


def test_seed_is_empty_and_reusable_but_still_bound_to_current_canonical(tmp_path, monkeypatch):
    canonical = tmp_path / "canonical.sqlite"
    save(canonical, document())
    original = canonical.read_bytes()
    remote = MemoryR2Store()
    for identity in ("one", "two"):
        publish(remote, canonical, identity, monkeypatch)
        target = tmp_path / f"{identity}.sqlite"
        result = inputs.load_input(remote, GROUP, target, tmp_path / identity)
        assert result["canonical_generations"] == {"economic_etag": identity}
        for table in (*native_store.RECEIPT_KEYS, *native_store.CONFIRMATION_TABLES):
            assert rows(target, table) == []
    assert len([key for key in remote.values if key.endswith(".sqlite")]) == 1
    assert canonical.read_bytes() == original
    with closing(native_store.open_connection(canonical)) as conn, conn:
        conn.execute("PRAGMA user_version=12")
    with pytest.raises(native_store.EconomicSchemaError, match="expected 13"):
        publish(remote, canonical, "invalid", monkeypatch)


@pytest.mark.parametrize("full_seed", [False, True])
def test_original_get_corrections_failures_and_l2_are_unchanged(tmp_path, monkeypatch, full_seed):
    canonical = tmp_path / "canonical.sqlite"
    save(canonical, document())
    remote = MemoryR2Store()
    clock, payload = WHEN, body()
    requests_seen = []
    real_context = acquisition.FetchContext

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.astimezone(tz or UTC)

    class Session:
        def get(self, url, **kwargs):
            requests_seen.append((url, kwargs["params"]))
            if payload is None:
                raise requests.Timeout("synthetic failure")
            return _FakeResponse(payload)

        def close(self):
            pass

    def context(**kwargs):
        value = real_context(**kwargs)
        value.session.close()
        value.session = Session()
        return value

    for module in (acquisition, tsr, native_store, handoff):
        monkeypatch.setattr(module, "datetime", Clock)
    monkeypatch.setattr(acquisition, "FetchContext", context)
    events = [
        (1, body(), 1, 0, 100),
        (2, body(200), 0, 0, 200),
        (3, body(), 0, 0, 100),
        (2.5, body(300), 0, 1, 100),  # delayed handoff from the older fixed input
        (4, None, 0, 0, 100),
        (5, b"not JSON", 0, 0, 100),
        (6, b"[]", 0, 0, None),  # valid empty body is not the older value
        (7, b'{"unrecognized": null}', 0, 0, "unreadable"),
    ]
    for index, (hours, payload, unchanged, late, expected) in enumerate(events):
        clock = WHEN + timedelta(hours=hours)
        database, packet = tmp_path / f"copy{index}.sqlite", tmp_path / f"packet{index}"
        if late:
            fixed = tmp_path / f"input{index}"
            load_handoff(
                remote, GROUP + "-cycle0", fixed, namespace="source-inputs", input_group=GROUP
            )
            database.write_bytes((fixed / "receipts.sqlite").read_bytes())
        else:
            publish(remote, canonical, f"cycle{index}", monkeypatch, full_seed=full_seed)
            inputs.load_input(remote, GROUP, database, tmp_path / f"input{index}")
        failed = payload is None or payload == b"not JSON"
        assert handoff.acquire("tsr_bankruptcies", "", DAY, packet, database) == int(failed)
        assert len(requests_seen) == index + 1
        assert requests_seen[-1] == (require_source(SOURCE).source_url, {"data": "data"})
        received = rows(packet / "receipts.sqlite", "economic_source_documents")
        assert len(received) == int(not failed)
        if received:
            assert received[0][1:3] == ("history", clock.isoformat(timespec="microseconds"))
            assert received[0][5] == payload
            assert json.loads(received[0][6]) == {"params": {"data": "data"}}
        accepted = tmp_path / f"accepted{index}.sqlite"
        result = accept_rechecks(packet / "receipts.sqlite", canonical, accepted)
        assert result["unchanged_rechecks"] == unchanged
        assert len(result["late_recovery_required"]) == late
        merge_stores(accepted, canonical)
        verify_stores(accepted, canonical)
        fixed = tmp_path / f"l2-input{index}.sqlite"
        fixed.write_bytes(canonical.read_bytes())
        if expected == "unreadable":
            with pytest.raises(ValueError, match="root is not a list"):
                IndicatorsService(fixed).get_range("jp.bankruptcies", start=MONTH, end=MONTH)
        else:
            result = IndicatorsService(fixed).get_range("jp.bankruptcies", start=MONTH, end=MONTH)
            assert [item.value for item in result.observations] == (
                [] if expected is None else [expected]
            )
            assert result == IndicatorsService(canonical).get_range(
                "jp.bankruptcies", start=MONTH, end=MONTH
            )
    assert len(rows(canonical, "economic_source_documents")) == 5
    assert [row[6] for row in rows(canonical, "economic_source_runs")].count("failed") == 2


def test_daily_tsr_uses_one_complete_document_even_after_a_calendar_gap(tmp_path, monkeypatch):
    canonical = tmp_path / "seed.sqlite"
    with closing(native_store.initialize_database(canonical)) as conn, conn:
        run(conn, date(2003, 1, 1), date(2010, 1, 1), status="failed")
        run(conn, date(2020, 1, 1), date(2020, 1, 31))
        run(conn, date(2020, 3, 1), DAY)
    requests_seen = []

    def wire(*args, **kwargs):
        requests_seen.append(kwargs["params"])
        return body().replace("2026年9月".encode(), "2020年2月".encode())

    monkeypatch.setattr(tsr, "fetch_bytes", wire)
    packet = tmp_path / "output"
    assert handoff.acquire("tsr_bankruptcies", "", DAY, packet, canonical) == 0
    [result] = json.loads((packet / "result.json").read_text())["sources"]
    assert (result["record_count"], result["history_recovery_required"]) == (1, False)
    assert requests_seen == [{"data": "data"}]
    historic_month = date(2020, 2, 1)
    values = IndicatorsService(canonical).get_range(
        "jp.bankruptcies", start=historic_month, end=historic_month
    )
    assert [item.value for item in values.observations] == [100]
