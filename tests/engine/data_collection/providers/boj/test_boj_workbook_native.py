"""Retain BOJ workbook revisions and same-response research detail."""

import io
from contextlib import closing
from datetime import date

import openpyxl
from tests.helpers.indicator_store import IndicatorWindow
from tests.helpers.provider_fixtures import _boj_workbook_bytes

import baibai_engine.data_collection.acquisition.refresh as acquisition
import baibai_engine.data_collection.providers.boj.workbooks as boj
from baibai_engine.data_collection.catalog import require_source
from baibai_engine.data_collection.receipts.native_sources import store as db
from baibai_engine.data_collection.receipts.native_sources.records import (
    read_receipt_snapshots,
    read_snapshots,
)
from baibai_engine.machine_analysis.observations.economic_indicators.definitions import (
    load_definitions,
)
from baibai_engine.machine_analysis.observations.economic_indicators.reader import (
    build_store_observation_reader,
)


def test_null_revision_and_all_null_workbook_leave_no_stale_reading(tmp_path, monkeypatch):
    path = tmp_path / "indicators.sqlite"
    series = load_definitions().by_id()["jp.monetary_base"]
    first, second = date(2026, 5, 1), date(2026, 6, 1)
    replies = iter(
        [
            _boj_workbook_bytes(
                [(None, date(2026, 5, 31), 350000, 17), (None, date(2026, 6, 30), 360000, 18)]
            ),
            _boj_workbook_bytes(
                [(None, date(2026, 5, 31), None, 17), (None, date(2026, 6, 30), 360000, 18)]
            ),
            _boj_workbook_bytes(
                [(None, date(2026, 5, 31), None, 17), (None, date(2026, 6, 30), None, 18)]
            ),
        ]
    )
    monkeypatch.setattr(boj, "fetch_bytes", lambda *args, **kwargs: next(replies))
    window = IndicatorWindow(path, series, first, second)
    assert isinstance(window.refresh(), acquisition.SourceRefreshSuccess)
    assert window.values() == [
        (first, 350000.0),
        (second, 360000.0),
    ]
    assert isinstance(window.refresh(), acquisition.SourceRefreshSuccess)
    assert window.values() == [(second, 360000.0)]
    with closing(db.open_read_only_connection(path)) as connection:
        reader = build_store_observation_reader(connection, series=load_definitions().series)
        assert reader(series.series_id, first, first) == ()
        snapshot = next(read_snapshots(connection, first, first, source_id=series.source_id))
        row = snapshot.records[0]
        assert row["row"][:4] == [None, "2026-05-31T00:00:00", None, 17]
        assert row["preamble"][0][2] == "Monetary Base"
        assert row["preamble"][1][7] == "Unit: 100 million yen"
        assert row["sheet"] == "Sheet"
    assert isinstance(window.refresh(), acquisition.SourceRefreshSuccess)
    assert window.values() == []


_RERI_UNIT = "s.a., CY 2020=100, 2020 prices"
_RERI_MONTHS = (date(2026, 9, 1), date(2026, 10, 1), date(2026, 11, 1))
_RERI_LABELS = (
    "United States",
    "EU",
    "China",
    "NIEs, ASEAN, etc.",
    "Other economies",
    None,
    "Intermediate goods",
    "Motor vehicles and related goods",
    "IT-related goods",
    "Capital goods",
    "Other goods",
    "Except other goods",
)


def _reri_workbook_bytes(detail_rows=None):
    workbook = openpyxl.Workbook()
    headline = workbook.active
    assert headline is not None
    headline.title = "Data1"
    headline.append(["Monthly", "Real exports", "Real imports"])
    headline.append([None, _RERI_UNIT, _RERI_UNIT])
    headline.append([date(2026, 8, 1), 102, 92])
    for index, day in enumerate(_RERI_MONTHS):
        headline.append([day, 105 + index, 95 + index])
    if detail_rows is not None:
        detail = workbook.create_sheet("Data2")
        detail.append([None, *("Real exports" if label else None for label in _RERI_LABELS)])
        detail.append([None, *_RERI_LABELS])
        detail.append([None, *(_RERI_UNIT if label else None for label in _RERI_LABELS)])
        for row in detail_rows:
            detail.append(row)
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def _detail_row(day, *, motor=110, capital=120):
    return [day, 112, 113, 114, 115, 116, None, 117, motor, 118, capital, 119, 121]


def test_reri_detail_is_stored_in_same_receipt_without_changing_headline(tmp_path, monkeypatch):
    series = load_definitions().by_id()["jp.real_exports"]
    source = require_source(series.source_id)
    first, second, third = _RERI_MONTHS
    replies = iter(
        [
            _reri_workbook_bytes(),
            _reri_workbook_bytes(
                [_detail_row(date(2026, 8, 1)), _detail_row(second), _detail_row(third)]
            ),
            _reri_workbook_bytes([_detail_row(second), _detail_row(third, motor=None, capital=0)]),
            _reri_workbook_bytes(),
        ]
    )
    calls = []

    def fetch(_session, url, **kwargs):
        calls.append(url)
        return next(replies)

    monkeypatch.setattr(boj, "fetch_bytes", fetch)
    path = tmp_path / "reri.sqlite"
    window = IndicatorWindow(path, series, first, third)
    expected_values = [(first, 105.0), (second, 106.0), (third, 107.0)]

    def snapshot(day):
        with closing(db.open_read_only_connection(path)) as connection:
            return next(read_snapshots(connection, day, day, source_id=series.source_id))

    assert isinstance(window.refresh(), acquisition.SourceRefreshSuccess)
    assert window.values() == expected_values
    original = snapshot(third)
    assert "detail" not in original.records[0]

    assert isinstance(window.refresh(), acquisition.SourceRefreshSuccess)
    assert window.values() == expected_values
    retained = snapshot(third)
    assert retained.fetched_at > original.fetched_at
    assert len(retained.records) == 1
    headline = dict(retained.records[0])
    detail = headline.pop("detail")
    assert headline == original.records[0]
    assert "detail" not in snapshot(first).records[0]
    assert detail["sheet"] == "Data2"
    assert detail["preamble"][-2][8] == "Motor vehicles and related goods"
    assert detail["preamble"][-1][10] == _RERI_UNIT
    assert detail["row"] == _detail_row("2026-11-01T00:00:00")
    assert snapshot(second).records[0]["detail"]["row"][0] == "2026-10-01T00:00:00"

    assert isinstance(window.refresh(), acquisition.SourceRefreshSuccess)
    assert window.values() == expected_values
    revised = snapshot(third)
    assert revised.fetched_at > retained.fetched_at
    assert revised.records[0]["detail"]["row"] == _detail_row(
        "2026-11-01T00:00:00", motor=None, capital=0
    )
    with closing(db.open_read_only_connection(path)) as connection:
        previous = next(
            read_receipt_snapshots(
                connection,
                third,
                third,
                source_id=series.source_id,
                fetched_at=retained.fetched_at,
            )
        )
        assert previous.records == retained.records

    assert isinstance(window.refresh(), acquisition.SourceRefreshSuccess)
    assert window.values() == expected_values
    assert "detail" not in snapshot(third).records[0]
    assert calls == [source.source_url] * 4


def test_reri_only_pairs_unique_rows_with_exact_date():
    first, second, third = _RERI_MONTHS
    content = _reri_workbook_bytes(
        [
            _detail_row(first),
            _detail_row(first),
            _detail_row(second.replace(day=31)),
            _detail_row(third),
        ]
    )
    rows = boj.parse_boj_xlsx(require_source("boj-reri"), content, start=first, end=third)
    assert set(rows) == set(_RERI_MONTHS)
    assert "detail" not in rows[first][0]
    assert "detail" not in rows[second][0]
    assert rows[third][0]["detail"]["row"][0] == "2026-11-01T00:00:00"
    unrelated = boj.parse_boj_xlsx(require_source("boj-cai"), content, start=first, end=third)
    assert all("detail" not in row[0] for row in unrelated.values())


def test_reri_invalid_optional_detail_does_not_discard_headline(monkeypatch, caplog):
    first, _, third = _RERI_MONTHS
    content = _reri_workbook_bytes([_detail_row(third)])
    original = boj._sheet_records

    def read(sheet_name, rows, **kwargs):
        if sheet_name == "Data2":
            raise ValueError("synthetic damaged detail")
        return original(sheet_name, rows, **kwargs)

    monkeypatch.setattr(boj, "_sheet_records", read)
    rows = boj.parse_boj_xlsx(require_source("boj-reri"), content, start=first, end=third)
    assert all("detail" not in row[0] for row in rows.values())
    assert rows[third][0]["row"][1] == 107
    assert "BOJ RERI Data2 could not be read" in caplog.text
