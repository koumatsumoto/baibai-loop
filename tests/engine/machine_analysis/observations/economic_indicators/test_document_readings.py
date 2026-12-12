"""原本保持・部分取得失敗とoffline投影の境界を結合して検証する。"""

import json
from contextlib import closing
from dataclasses import replace
from datetime import UTC, date, datetime

import pytest
from tests.helpers.indicator_store import observations, store_h15_observations

import baibai_engine.data_collection.acquisition.refresh as acquisition
import baibai_engine.data_collection.providers.spglobal.pmi as spglobal_pmi
import baibai_engine.machine_analysis.observations.economic_indicators.pmi as pmi
import baibai_engine.machine_analysis.observations.economic_indicators.service as indicator_service
from baibai_engine.data_collection.catalog import require_source
from baibai_engine.data_collection.receipts.native_sources import store as db
from baibai_engine.data_collection.receipts.native_sources.documents import (
    SourceDocument,
    read_documents,
    store_document,
)
from baibai_engine.data_collection.transport.context import FetchContext
from baibai_engine.machine_analysis.generation.runners.market_reading import (
    READING_RULES_PATH,
    read_store_snapshot,
)
from baibai_engine.machine_analysis.observations.economic_indicators.definitions import (
    load_definitions,
)
from baibai_engine.machine_analysis.observations.economic_indicators.documents import (
    read_document_series,
)

WHEN = datetime(2026, 10, 17, tzinfo=UTC)
MONTH = date(2026, 6, 1)


def tsr_document(body):
    series = load_definitions().by_id()["jp.bankruptcies"]
    return SourceDocument(
        source_id=series.source_id,
        request_key="history",
        source_url=series.source_url,
        content_type="application/json",
        fetched_at=WHEN,
        payload=body,
        metadata={"params": {"data": "data"}},
    )


def test_tsr_l2_is_reproducible_from_original_json(tmp_path):
    series = load_definitions().by_id()["jp.bankruptcies"]
    body = json.dumps(
        [
            {"period_division": "月次", "title": "2026年6月 全国企業倒産 1,001件", "extra": None},
            {
                "period_division": "月次",
                "title": "2026年5月 全国企業倒産 999件",
                "extra": "retained",
            },
        ],
        ensure_ascii=False,
    ).encode()
    document = tsr_document(body)
    with closing(db.initialize_database(tmp_path / "data.sqlite")) as conn:
        with conn:
            store_document(conn, document)
        first = read_document_series(conn, series, start=date(2026, 5, 1), end=MONTH)
        second = read_document_series(conn, series, start=date(2026, 5, 1), end=MONTH)
        assert first == second
        assert [item.value for item in first] == [999, 1001]
        assert all(item.vintage_at == WHEN for item in first)
        assert next(read_documents(conn, series.source_id)).payload == body


@pytest.mark.parametrize(
    ("latest", "expected"),
    [
        (("2026年6月 全国企業倒産 1001件", "2026年6月 全国企業倒産 1001件"), 1001),
        (("2026年6月 全国企業倒産 1001件", "2026年6月 全国企業倒産 1002件"), None),
        (("2026年6月 全国企業倒産状況",), None),
        (("月次の全国企業倒産状況",), None),
        ((None,), None),
    ],
)
def test_tsr_unreadable_month_is_local_to_its_market_reading(tmp_path, latest, expected):
    body = json.dumps(
        [
            {"period_division": "月次", "title": title}
            for title in ("2026年5月 全国企業倒産 999件", *latest)
        ]
    ).encode()
    with closing(db.initialize_database(tmp_path / "data.sqlite")) as conn, conn:
        store_document(conn, tsr_document(body))
        store_h15_observations(conn, observations("us.10y", [(WHEN.date(), 4.0)], unit="percent"))
        conn.commit()
        snapshot = read_store_snapshot(conn, asof=WHEN.date(), rules_path=READING_RULES_PATH)

    readings = {row.series_id: row for row in snapshot.series}
    jp = readings["jp.bankruptcies"]
    assert jp.latest_value == expected
    assert jp.observed_at == (None if expected is None else MONTH)
    assert jp.flags == (("source_unreadable",) if expected is None else ())
    assert readings["us.10y"].latest_value == 4.0
    assert readings["us.10y"].observed_at == WHEN.date()


def test_document_projection_failure_preserves_source_and_success(tmp_path, monkeypatch):
    path = tmp_path / "data.sqlite"
    body = b'{"shape": "changed"}'
    monkeypatch.setattr(
        acquisition, "fetch_source_documents", lambda *a, **k: iter([tsr_document(body)])
    )
    outcome = acquisition.refresh_sources(
        [tsr_document(body).source_id], db_path=path, start=MONTH, end=MONTH
    )[0]
    assert isinstance(outcome, acquisition.SourceRefreshSuccess)
    service = indicator_service.IndicatorsService(path)
    with pytest.raises(ValueError, match="root is not a list"):
        service.get_range("jp.bankruptcies", start=MONTH, end=MONTH)
    with closing(db.open_read_only_connection(path)) as conn:
        assert next(read_documents(conn, tsr_document(body).source_id)).payload == body
        assert [
            tuple(row)
            for row in conn.execute("SELECT status, record_count FROM economic_source_runs")
        ] == [("ok", 1)]


def test_ordinary_read_neither_acquires_nor_writes(tmp_path, monkeypatch):
    path = tmp_path / "data.sqlite"
    with closing(db.initialize_database(path)):
        pass
    before = path.read_bytes()

    def forbidden(*args, **kwargs):
        raise AssertionError("read must not acquire")

    monkeypatch.setattr(acquisition, "fetch_source_documents", forbidden)
    monkeypatch.setattr(acquisition, "fetch_native_records", forbidden)
    service = indicator_service.IndicatorsService(path)
    assert service.get_range("jp.bankruptcies", start=MONTH, end=MONTH).observations == ()
    assert service.get_range("us.10y", start=MONTH, end=MONTH).observations == ()
    assert path.read_bytes() == before


def test_wrong_document_source_is_not_saved(tmp_path, monkeypatch):
    path = tmp_path / "data.sqlite"
    wrong = replace(tsr_document(b"[]"), source_id="another-source")
    monkeypatch.setattr(acquisition, "fetch_source_documents", lambda *a, **k: iter([wrong]))
    outcome = acquisition.refresh_sources(
        [tsr_document(b"[]").source_id], db_path=path, start=MONTH, end=MONTH
    )[0]
    assert isinstance(outcome, acquisition.SourceRefreshFailure)
    assert "another-source" in outcome.message
    with closing(db.open_read_only_connection(path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM economic_source_documents").fetchone()[0] == 0


def test_pmi_keeps_received_pdf_when_manifest_has_a_later_gap(tmp_path, monkeypatch):
    path = tmp_path / "data.sqlite"
    url = "https://www.pmi.spglobal.com/Public/Home/PressRelease/" + "a" * 32
    release = spglobal_pmi.Release(MONTH, MONTH, url)
    monkeypatch.setattr(spglobal_pmi, "load_manifest", lambda _: {"jp_manufacturing": (release,)})
    monkeypatch.setattr(spglobal_pmi, "fetch_pdf_bytes", lambda *a, **k: b"%PDF original")
    monkeypatch.setattr(pmi, "extract_pdf_text", lambda _: "The headline PMI posted 50.4 in June.")
    source_id = load_definitions().by_id()["jp.pmi_manufacturing"].source_id
    outcome = acquisition.refresh_sources(
        [source_id], db_path=path, start=MONTH, end=date(2026, 8, 10)
    )[0]
    assert isinstance(outcome, acquisition.SourceRefreshFailure)
    assert "expects 2026-07-01" in outcome.message
    service = indicator_service.IndicatorsService(path)
    result = service.get_range("jp.pmi_manufacturing", start=MONTH, end=MONTH)
    assert [item.value for item in result.observations] == [50.4]
    with closing(db.open_read_only_connection(path)) as conn:
        assert next(read_documents(conn, result.series.source_id)).payload == b"%PDF original"
        assert [
            tuple(row)
            for row in conn.execute("SELECT status, record_count FROM economic_source_runs")
        ] == [("failed", 1)]


@pytest.mark.parametrize(
    ("reuse", "changed_url", "changed_metadata", "expected"),
    [
        (False, False, False, 1),
        (True, False, False, 0),
        (True, True, False, 1),
        (True, False, True, 1),
    ],
)
def test_pmi_recovery_reuses_only_the_same_release_metadata(
    monkeypatch, reuse, changed_url, changed_metadata, expected
):
    source = require_source("spglobal-jp-pmi-mfg")
    url = "https://www.pmi.spglobal.com/Public/Home/PressRelease/" + "a" * 32
    release = spglobal_pmi.Release(MONTH, MONTH, url)
    old_metadata = {
        "observed_at": MONTH.isoformat(),
        "release_observed_at": "2026-05-01" if changed_metadata else MONTH.isoformat(),
    }
    old = SourceDocument(
        source_id=source.source_id,
        request_key=MONTH.isoformat(),
        source_url=url + ("changed" if changed_url else ""),
        content_type="application/pdf",
        fetched_at=WHEN,
        payload=b"%PDF old",
        metadata=old_metadata,
    )
    monkeypatch.setattr(spglobal_pmi, "load_manifest", lambda _: {"jp_manufacturing": (release,)})
    fetched = []

    def fetch(url, **kwargs):
        fetched.append(url)
        return b"%PDF new"

    monkeypatch.setattr(spglobal_pmi, "fetch_pdf_bytes", fetch)
    with FetchContext() as context:
        documents = list(
            spglobal_pmi.SpGlobalPmiSource().fetch_documents(
                source,
                start=MONTH,
                end=date(2026, 7, 5),
                session=context.session,
                context=context,
                reusable={old.request_key: old} if reuse else {},
            )
        )
    assert len(fetched) == len(documents) == expected


def test_actual_pdf_bytes_recompute_pmi_without_a_network_request(tmp_path, monkeypatch):
    text = b"BT /F1 12 Tf 72 720 Td (The headline PMI posted 50.4 in June.) Tj ET"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>",
        b"<< /Length " + str(len(text)).encode() + b" >>\nstream\n" + text + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    body = b"%PDF-1.4\n"
    offsets = []
    for index, obj in enumerate(objects, 1):
        offsets.append(len(body))
        body += str(index).encode() + b" 0 obj\n" + obj + b"\nendobj\n"
    xref = len(body)
    body += b"xref\n0 6\n0000000000 65535 f \n"
    body += b"".join(f"{offset:010d} 00000 n \n".encode() for offset in offsets)
    body += b"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n" + str(xref).encode() + b"\n%%EOF\n"
    series = load_definitions().by_id()["jp.pmi_manufacturing"]
    url = "https://www.pmi.spglobal.com/Public/Home/PressRelease/" + "a" * 32
    document = SourceDocument(
        source_id=series.source_id,
        request_key=MONTH.isoformat(),
        source_url=url,
        content_type="application/pdf",
        fetched_at=WHEN,
        payload=body,
        metadata={"observed_at": MONTH.isoformat(), "release_observed_at": MONTH.isoformat()},
    )
    path = tmp_path / "data.sqlite"
    with closing(db.initialize_database(path)) as conn, conn:
        store_document(conn, document)

    def forbidden(*args, **kwargs):
        raise AssertionError("L2 read must not contact the publisher")

    monkeypatch.setattr(acquisition, "fetch_source_documents", forbidden)
    service = indicator_service.IndicatorsService(path)
    first = service.get_range(series.series_id, start=MONTH, end=MONTH)
    second = service.get_range(series.series_id, start=MONTH, end=MONTH)
    assert first.observations == second.observations
    assert first.observations[0].value == 50.4
    assert first.observations[0].vintage_at == WHEN
    assert first.observations[0].source_url == url

    correction = replace(
        document,
        fetched_at=WHEN.replace(hour=1),
        payload=body.replace(b"50.4 in June", b"51.2 in July"),
    )
    with closing(db.initialize_database(path)) as conn, conn:
        store_document(conn, correction)
        store_h15_observations(conn, observations("us.10y", [(WHEN.date(), 4.0)], unit="percent"))
        conn.commit()
        snapshot = read_store_snapshot(conn, asof=WHEN.date(), rules_path=READING_RULES_PATH)
        assert list(read_documents(conn, series.source_id)) == [correction]
    readings = {row.series_id: row for row in snapshot.series}
    assert readings[series.series_id].latest_value is None
    assert readings[series.series_id].flags == ("source_unreadable",)
    assert readings["us.10y"].latest_value == 4.0

    july = date(2026, 7, 1)
    later = replace(
        correction,
        request_key=july.isoformat(),
        metadata={"observed_at": july.isoformat(), "release_observed_at": july.isoformat()},
    )
    with closing(db.initialize_database(path)) as conn, conn:
        store_document(conn, later)
        values = read_document_series(conn, series, start=MONTH, end=july)
        assert [(row.observed_at, row.value) for row in values] == [(july, 51.2)]
