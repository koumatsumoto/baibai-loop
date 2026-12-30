from contextlib import closing
from dataclasses import replace
from datetime import date, timedelta
from io import BytesIO

import pytest
from openpyxl import Workbook

from baibai_engine.data_collection.acquisition.policy import acquisition_groups
from baibai_engine.data_collection.catalog import require_source
from baibai_engine.data_collection.providers import cic_installment as provider
from baibai_engine.data_collection.receipts.native_sources.documents import store_document
from baibai_engine.data_collection.receipts.native_sources.store import initialize_database
from baibai_engine.data_collection.transport.context import IndicatorsProviderError

_SOURCE = "cic-installment-credit-statistics"
_LATEST = date(2026, 11, 20)
_LISTING = """
  <section><h2>登録状況</h2><p class="c-table__caption">（2026年11月20日時点）</p></section>
  <section><h2>加入クレジット業者数</h2><p class="c-table__caption">（2026年12月20日時点）</p></section>
  <a href="/uploads/kappu2024.xlsx">2024年度</a>
  <a href="/uploads/kappu2025.xlsx">2025年度</a>
  <a href="/uploads/kappu2026.xlsx">2026年度</a>
  <a href="https://example.com/uploads/kappu2026.xlsx">unrelated</a>
"""


def _workbook(year, observed_months, definition=provider._DEFINITION, overdue=200):
    wb = Workbook()
    ws = wb.active
    ws.title = "割賦登録状況"
    for address, val in {
        "B2": "【割賦登録状況】",
        "F4": f"{year}年",
        "O4": f"{year + 1}年",
        "C6": "包括ｸﾚｼﾞｯﾄ登録情報件数",
        "E6": "万件",
        "D7": "割賦残債額有り件数",
        "D8": "異動情報件数",
        "C9": "個別ｸﾚｼﾞｯﾄ登録情報件数",
        "D10": "割賦残債額有り件数",
        "D11": "異動情報件数",
        "B31": "＊毎月20日時点のデータとなります。",
        "B32": f"＊異動情報とは、{definition}支払が延滞している件数の合計を指します。",
    }.items():
        ws[address] = val
    for index, column in enumerate(range(6, 18)):
        observed = provider._month(year, index)
        ws.cell(5, column, f"{observed.month}月度")
        if index >= observed_months:
            continue
        for row, value in [(7, 3000 + index), (8, overdue), (10, 7000 + index), (11, 550)]:
            ws.cell(row, column, value)
        ws.cell(6, column, 39000)  # Total registered records, not the active denominator.
    out = BytesIO()
    wb.save(out)
    wb.close()
    return out.getvalue()


def test_official_fiscal_files_and_explicit_observation_clock():
    observed, urls = provider._listing(_LISTING.encode())
    assert observed == _LATEST
    assert urls[2026] == "https://www.cic.co.jp/uploads/kappu2026.xlsx"
    source = require_source(_SOURCE)
    assert source.acquisition == "on_demand"
    assert source.provider not in acquisition_groups()


def test_actual_workbook_shape_counts_and_future_blanks():
    points = provider._read(_workbook(2026, 8), 2026, _LATEST)
    assert len(points) == 8
    assert points[-1] == {
        "observed_at": "2026-11-20",
        "comprehensive_active": 3007,
        "comprehensive_overdue": 200,
        "individual_active": 7007,
        "individual_overdue": 550,
    }
    previous = provider._read(_workbook(2025, 12), 2025, date(2026, 3, 20))
    assert previous[-1]["observed_at"] == "2026-03-20"


@pytest.mark.parametrize(
    ("year", "n", "latest", "definition"),
    [
        (2024, 12, date(2025, 3, 20), "3ヶ月以上"),
        (2026, 9, _LATEST, provider._DEFINITION),
        (2026, 7, _LATEST, provider._DEFINITION),
        (2026, 8, _LATEST, "3ヶ月以上"),
    ],
)
def test_old_definition_or_mismatched_edition_rejected(year, n, latest, definition):
    with pytest.raises(IndicatorsProviderError, match="invalid CIC"):
        provider._read(_workbook(year, n, definition), year, latest)


def test_acquire_only_same_definition_fiscal_years_and_read_receipt_cutoff(tmp_path, monkeypatch):
    current = _workbook(2026, 8)
    previous = _workbook(2025, 12)
    payloads = {
        provider.LANDING: _LISTING.encode(),
        "https://www.cic.co.jp/uploads/kappu2025.xlsx": previous,
        "https://www.cic.co.jp/uploads/kappu2026.xlsx": current,
    }
    calls = []

    def fake_fetch(session, url, **kwargs):
        calls.append(url)
        return payloads[url]

    monkeypatch.setattr(provider, "fetch_bytes", fake_fetch)
    source = require_source(_SOURCE)
    docs = list(
        provider.CicInstallmentSource().fetch_documents(
            source, end=date(2026, 12, 30), session=object()
        )
    )
    assert [doc.request_key for doc in docs] == ["FY2025", "FY2026"]
    assert calls == list(payloads)
    assert [doc.payload for doc in docs] == [previous, current]
    with closing(initialize_database(tmp_path / "cic.sqlite")) as con:
        for doc in docs:
            store_document(con, doc)
        current_doc = docs[-1]
        receipt = current_doc.fetched_at
        correction_time = receipt + timedelta(hours=1)
        correction = replace(
            current_doc, fetched_at=correction_time, payload=_workbook(2026, 8, overdue=201)
        )
        store_document(con, correction)
        with pytest.raises(ValueError, match="no retained"):
            provider.read_saved_installment(
                con, source_id=_SOURCE, fiscal_year=2026, cutoff=receipt - timedelta(microseconds=1)
            )
        readback = provider.read_saved_installment(
            con, source_id=_SOURCE, fiscal_year=2026, cutoff=receipt
        )
        assert readback["latest_observed_at"] == _LATEST.isoformat()
        assert readback["received_at"] == receipt.isoformat()
        assert len(readback["points"]) == 8
        assert readback["points"][-1]["comprehensive_overdue"] == 200
        corrected = provider.read_saved_installment(
            con, source_id=_SOURCE, fiscal_year=2026, cutoff=correction_time
        )
        assert corrected["points"][-1]["comprehensive_overdue"] == 201
