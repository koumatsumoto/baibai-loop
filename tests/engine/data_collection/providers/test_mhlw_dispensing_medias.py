import hashlib
import json
from contextlib import closing
from dataclasses import replace
from datetime import date, timedelta
from io import BytesIO

import pytest
from openpyxl import Workbook
from openpyxl.utils.cell import get_column_letter

from baibai_engine.data_collection.acquisition.policy import (
    acquisition_groups,
    retains_all_returned_periods,
)
from baibai_engine.data_collection.catalog import require_source
from baibai_engine.data_collection.providers import mhlw_dispensing_medias as provider
from baibai_engine.data_collection.receipts.native_sources.documents import store_document
from baibai_engine.data_collection.receipts.native_sources.store import initialize_database
from baibai_engine.data_collection.transport.context import IndicatorsProviderError
from baibai_jobs.acquisition.economic_cli import main as economic_main

_SOURCE = "mhlw-dispensing-medias"
_MONTH = date(2026, 8, 1)
_PUBLICATION = date(2026, 12, 25)
_INFID = "000040559031"
_URL = f"https://www.e-stat.go.jp/stat-search/file-download?statInfId={_INFID}&fileKind=4"


def _article(fy, month, publication, infid, part="上"):
    return f"""
      <article>
        <div>調剤医療費（電算処理分）の動向（月次版）</div>
        <li><span>調査年月</span>{fy}年度{month}月</li>
        <li><span>公開（更新）日</span>{publication}</li>
        <a href="/stat-search/file-download?statInfId={infid}&amp;fileKind=4">EXCEL</a>
        <a href="/stat-search/file-download?statInfId={infid}&amp;fileKind=2">PDF</a>
        <a data-value="{infid}"><span>1</span>
          <span>調剤医療費（電算処理分）の動向({part})</span></a>
      </article>
    """


_LISTING = (
    _article(2026, 8, "2026-12-25", _INFID)
    + _article(2026, 8, "2026-12-25", "000040559032", part="下")
    + _article(2026, 7, "2026-11-27", "000040536811")
)


def _workbook(latest=_MONTH, *, wrong=None, revised=False):
    book = Workbook()
    receipts = book.active
    assert receipts is not None
    receipts.title = "1-2"
    fees = book.create_sheet("4")
    receipts["E3"] = (
        "【表Ⅰ-1】調剤医療費総額、処方箋枚数(受付回数)、処方箋１枚当たり調剤医療費（年齢階級別）"
    )
    receipts["H33"] = "処方箋枚数（万枚）"
    receipts["H9"] = "処方箋枚数（万枚）"
    for row, char in zip((20, 33, 41, 54, 62), "電算処理分", strict=True):
        receipts.cell(row, 7, char)
    receipts["E26"] = "総"
    receipts["E48"] = "数"
    fees["E3"] = "【表Ⅰ-3】調剤報酬別の内訳（総額）(全年齢)"
    fees["G9"] = "技術料"
    fees["G17"] = "薬剤料"
    last_fy = latest.year - int(latest.month < 4)
    last_month_col = None
    for fy in range(2018, last_fy + 1):
        base = 213 + 15 * (fy - 2018)
        year_label = (
            "平成30年度" if fy == 2018 else ("令和元年度" if fy == 2019 else f"令和{fy - 2018}年度")
        )
        for sheet in (receipts, fees):
            sheet.cell(5, base, year_label)
            sheet.cell(6, base, f"4月～{latest.month if fy == last_fy else 3}月")
            sheet.cell(6, base + 1, "上半期")
            sheet.cell(6, base + 8, "下半期")
        # Annual/half-year values are intentionally not monthly observations.
        for col in (base, base + 1, base + 8):
            for sheet, row in ((receipts, 33), (fees, 9), (fees, 17)):
                sheet.cell(row, col, 999999)
        for month in (4, 5, 6, 7, 8, 9, 10, 11, 12, 1, 2, 3):
            offset = month - 2 if 4 <= month <= 9 else (month - 1 if month >= 10 else month + 11)
            col = base + offset
            observed = date(fy + int(month < 4), month, 1)
            for sheet in (receipts, fees):
                sheet.cell(7, col, f"{month}月")
            values = (7000, 1800, 5000) if observed <= latest else (0, 0, 0)
            if observed == date(2018, 4, 1):
                values = (6865.579900000001, 1574.538516, 4513.8767383)
            elif observed == date(2025, 8, 1):
                values = (6861.3497, 1840.7953781, 5066.1869055)
            elif observed == date(2026, 6, 1):
                values = (0, None, "－")
            elif observed == date(2026, 7, 1):
                values = (7538.7782, 2022.4097158, 5537.8551093)
            elif observed == date(2026, 8, 1):
                values = (6842.9674 + int(revised), 1850.2130046, 5158.1128807)
            for (sheet, row), value in zip(
                ((receipts, 33), (fees, 9), (fees, 17)), values, strict=True
            ):
                sheet.cell(row, col, value)
            receipts.cell(9, col, 999999)
            if observed == latest:
                last_month_col = col
    assert last_month_col is not None
    fees.cell(4, last_month_col + 10, "（単位：億円）")
    if wrong == "scope":
        receipts["G33"] = "紙"
    elif wrong == "unit":
        fees.cell(4, last_month_col + 10, "（単位：万円）")
    elif wrong == "missing_month":
        receipts.cell(7, last_month_col).value = None
    elif wrong == "duplicate_month":
        receipts.cell(7, last_month_col - 1).value = f"{latest.month}月"
    elif wrong == "different_axis":
        fees.cell(7, last_month_col).value = "9月"
    elif wrong == "amount":
        fees.cell(9, last_month_col).value = -1
    output = BytesIO()
    book.save(output)
    return output.getvalue()


def test_national_electronic_original_count_and_two_fees():
    rows = provider._read(_workbook(), _MONTH)
    assert len(rows) == 101
    assert rows[0] == {
        "observed_month": "2018-04-01",
        "source_column": "HG",
        "prescription_receipts_10k": 6865.579900000001,
        "technical_fee_100m_yen": 1574.538516,
        "drug_fee_100m_yen": 4513.8767383,
    }
    assert rows[-13] == {
        "observed_month": "2025-08-01",
        "source_column": "LL",
        "prescription_receipts_10k": 6861.3497,
        "technical_fee_100m_yen": 1840.7953781,
        "drug_fee_100m_yen": 5066.1869055,
    }
    assert rows[-3] == {
        "observed_month": "2026-06-01",
        "source_column": "LY",
        "prescription_receipts_10k": 0,
        "technical_fee_100m_yen": None,
        "drug_fee_100m_yen": "－",
    }
    assert rows[-1] == {
        "observed_month": "2026-08-01",
        "source_column": "MA",
        "prescription_receipts_10k": 6842.9674,
        "technical_fee_100m_yen": 1850.2130046,
        "drug_fee_100m_yen": 5158.1128807,
    }
    assert not any(row["source_column"] == "MB" for row in rows)


@pytest.mark.parametrize(
    "wrong", ["scope", "unit", "missing_month", "duplicate_month", "different_axis", "amount"]
)
def test_reject_other_scope_unit_axis_or_amount(wrong):
    with pytest.raises(IndicatorsProviderError, match="invalid MEDIAS"):
        provider._read(_workbook(wrong=wrong), _MONTH)


def test_require_edition_month_and_fiscal_rollover():
    with pytest.raises(IndicatorsProviderError, match="invalid MEDIAS"):
        provider._read(_workbook(), date(2026, 7, 1))
    january = date(2027, 1, 1)
    rows = provider._read(_workbook(january), january)
    assert len(rows) == 106
    assert rows[-2]["observed_month"] == "2026-12-01"
    assert rows[-1]["observed_month"] == january.isoformat()
    assert rows[-1]["source_column"] == get_column_letter(333 + 12)
    assert provider._latest(_article(2026, 1, "2027-05-28", _INFID).encode())[:2] == (
        january,
        date(2027, 5, 28),
    )


def test_one_original_workbook_fixed_receipt_and_native_cli(tmp_path, monkeypatch, capsys):
    source = require_source(_SOURCE)
    assert source.acquisition == "on_demand"
    assert source.provider not in acquisition_groups()
    assert retains_all_returned_periods(source)
    archive = _workbook()
    calls = []

    def fake_fetch(session, url, **kwargs):
        calls.append(url)
        return {provider.LANDING: _LISTING.encode(), _URL: archive}[url]

    monkeypatch.setattr(provider, "fetch_bytes", fake_fetch)
    owner = provider.MhlwDispensingMediasSource()
    with pytest.raises(IndicatorsProviderError, match="outside requested publication"):
        owner.fetch_document(source, end=date(2026, 11, 30), session=object())
    assert calls == [provider.LANDING]
    calls.clear()
    doc = owner.fetch_document(source, end=date(2026, 12, 30), session=object())
    assert calls == [provider.LANDING, _URL]
    assert doc.request_key == _PUBLICATION.isoformat()
    assert doc.payload == archive
    assert doc.metadata["latest_observed_month"] == _MONTH.isoformat()
    assert doc.metadata["listing_sha256"] == hashlib.sha256(_LISTING.encode()).hexdigest()
    db = tmp_path / "medias.sqlite"
    receipt = doc.fetched_at
    revised = receipt + timedelta(hours=1)
    revision = _workbook(revised=True)
    with closing(initialize_database(db)) as con, con:
        store_document(con, doc)
        store_document(con, replace(doc, fetched_at=revised, payload=revision))
        with pytest.raises(ValueError, match="no retained"):
            provider.read_saved_dispensing_medias(
                con,
                source_id=_SOURCE,
                published_on=_PUBLICATION,
                cutoff=receipt - timedelta(microseconds=1),
            )
    fixed_before = db.read_bytes()
    command = ["read", _SOURCE, "--db", str(db), "--cutoff", receipt.isoformat()]
    assert economic_main([*command, "--published-on", _PUBLICATION.isoformat()]) == 0
    fixed = json.loads(capsys.readouterr().out)
    assert fixed["body_sha256"] == hashlib.sha256(archive).hexdigest()
    assert fixed["received_at"] == receipt.isoformat()
    assert fixed["monthly"][-1]["prescription_receipts_10k"] == 6842.9674
    assert economic_main([*command, "--latest-retained"]) == 0
    assert json.loads(capsys.readouterr().out) == fixed
    assert (
        economic_main(
            ["read", _SOURCE, "--db", str(db), "--latest-retained", "--cutoff", revised.isoformat()]
        )
        == 0
    )
    latest = json.loads(capsys.readouterr().out)
    assert latest["body_sha256"] == hashlib.sha256(revision).hexdigest()
    assert latest["received_at"] == revised.isoformat()
    assert latest["monthly"][-1]["prescription_receipts_10k"] == 6843.9674
    assert db.read_bytes() == fixed_before


def test_reject_ambiguous_catalog_identity():
    with pytest.raises(IndicatorsProviderError, match="ambiguous"):
        provider._latest((_LISTING + _article(2026, 8, "2026-12-25", "000040559099")).encode())
    with pytest.raises(IndicatorsProviderError, match="no dated workbook"):
        provider._latest(_LISTING.replace(_INFID + '"', "different" + '"').encode())
