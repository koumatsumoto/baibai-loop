import hashlib
import json
from contextlib import closing
from dataclasses import replace
from datetime import date, timedelta
from io import BytesIO

import pytest
from openpyxl import Workbook

from baibai_engine.data_collection.acquisition.policy import acquisition_groups
from baibai_engine.data_collection.catalog import require_source
from baibai_engine.data_collection.providers import meti_plastic_film as provider
from baibai_engine.data_collection.receipts.native_sources.documents import (
    store_document,
)
from baibai_engine.data_collection.receipts.native_sources.store import (
    initialize_database,
)
from baibai_engine.data_collection.transport.context import IndicatorsProviderError
from baibai_jobs.acquisition.economic_cli import main as economic_main

_SOURCE = "meti-plastic-film-production"
_MONTH = date(2026, 10, 1)
_PUBLICATION = date(2026, 12, 14)
_INFID = "000040550108"
_URL = f"https://www.e-stat.go.jp/stat-search/file-download?statInfId={_INFID}&fileKind=0"


def _article(month, publication, infid):
    return f"""
      <article>
        <li><span>調査年月</span>2026年{month}月</li>
        <li><span>公開（更新）日</span>{publication}</li>
        <a href="/stat-search/file-download?statInfId={infid}&amp;fileKind=0">EXCEL</a>
        <a data-value="{infid}">
          <span>経済産業省生産動態統計（令和8年{month}月）</span>
          <span>共通集計表</span>
        </a>
      </article>
    """


_LISTING = _article(10, "2026-12-14", _INFID) + _article(9, "2026-11-16", "000040000001")


def _workbook(*, change_header=False, latest_sales=82_690, bad_axis=False, bad_amount=False):
    book = Workbook()
    sheet = book.active
    sheet.title = "6210"
    # Actual 2026-10 edition sheet 6210, reduced columns and actual labels.
    for label, first in (
        ("プラスチック製包装用フィルム(軟質製品)", 7),
        ("プラスチック製ラミネートフィルム(軟質製品)", 11),
    ):
        for column, heading, unit in zip(
            range(first, first + 4),
            ("生産数量", "販売数量", "販売金額", "月末在庫数量"),
            ("t", "t", "千円", "t"),
            strict=True,
        ):
            sheet.cell(3, column, label)
            sheet.cell(5, column, heading)
            sheet.cell(7, column, unit)
    if change_header:
        sheet["I7"] = "百万円"
    sheet["A8"] = "時間軸コード"
    for row, year in enumerate(range(2021, 2026), 9):
        sheet.cell(row, 1, f"{year}000000")
        sheet.cell(row, 2, f"{year}年（C.Y.{year}）")
        for column in range(7, 15):
            sheet.cell(row, column, 10)
    # Actual annual 2025 published same edition (inventory is year-end, not sum).
    for column, value in enumerate(
        (
            1_011_413,
            991_347,
            512_866_350,
            139_905,
            102_611,
            111_746,
            98_241_259,
            24_373,
        ),
        7,
    ):
        sheet.cell(13, column, value)
    month = date(2024, 10, 1)
    for row in range(14, 39):
        sheet.cell(row, 1, f"{month:%Y}00{month:%m}{month:%m}")
        sheet.cell(row, 2, f"{month.year}年{month.month:02d}月（{month:%b.%Y}）")
        for column in range(7, 15):
            sheet.cell(row, column, 20)
        month = date(month.year + (month.month == 12), month.month % 12 + 1, 1)
    # Synthetic missing/censored values; original October values below.
    sheet["G14"] = "X"
    sheet["H14"] = "***"
    sheet["I14"] = 0
    sheet["J14"] = None
    if bad_amount:
        sheet["G14"] = "unknown"
    for row, values in (
        (20, (87608, 89030, 46319458, 135431, 8466, 10448, 9202749, 23099)),
        (32, (88384, 97427, 51807291, 132275, 8414, 10837, 9526673, 23168)),
        (38, (85716, latest_sales, 51497045, 138967, 8985, 9628, 9970409, 24589)),
    ):
        for column, value in enumerate(values, 7):
            sheet.cell(row, column, value)
    if bad_axis:
        sheet["A38"] = "2026000909"
    body = BytesIO()
    book.save(body)
    return body.getvalue()


def test_exact_product_rows_keep_units_time_axis_and_missing_markers():
    result = provider._read(_workbook(), _MONTH)
    assert result["sheet"] == "6210"
    assert result["products"]["0103"]["columns"]["sales_t"] == "L"
    assert result["units"]["inventory_t"] == "t"
    assert result["units"]["sales_thousand_yen"] == "千円"
    assert len(result["annual"]) == 5
    assert len(result["monthly"]) == 25
    annual = result["annual"][-1]
    assert annual["calendar_year"] == 2025
    assert "observed_month" not in annual
    assert annual["products"]["0102"]["inventory_t"] == 139905
    first = result["monthly"][0]
    assert first["observed_month"] == "2024-10-01"
    assert "calendar_year" not in first
    assert first["products"]["0102"] == {
        "production_t": "X",
        "sales_t": "***",
        "sales_thousand_yen": 0,
        "inventory_t": None,
    }
    last = result["monthly"][-1]
    assert last["observed_month"] == "2026-10-01"
    assert last["time_code"] == "2026001010"
    assert last["sheet_row"] == 38
    assert last["products"]["0102"]["sales_t"] == 82690
    assert last["products"]["0103"] == {
        "production_t": 8985,
        "sales_t": 9628,
        "sales_thousand_yen": 9970409,
        "inventory_t": 24589,
    }
    assert result["monthly"][6]["products"]["0103"]["sales_t"] == 10448
    assert result["monthly"][18]["products"]["0103"]["sales_t"] == 10837


@pytest.mark.parametrize("wrong", ["change_header", "bad_axis", "bad_amount"])
def test_reject_wrong_product_units_period_or_amount(wrong):
    with pytest.raises(IndicatorsProviderError, match="invalid METI"):
        provider._read(_workbook(**{wrong: True}), _MONTH)
    with pytest.raises(IndicatorsProviderError, match="invalid METI"):
        provider._read(_workbook(), date(2026, 9, 1))


def test_single_acquisition_and_native_fixed_publication_read(tmp_path, monkeypatch, capsys):
    source = require_source(_SOURCE)
    assert source.acquisition == "on_demand"
    assert source.provider not in acquisition_groups()
    archive = _workbook()
    calls = []

    def fake_fetch(session, url, **kwargs):
        calls.append(url)
        return {provider.LANDING: _LISTING.encode(), _URL: archive}[url]

    monkeypatch.setattr(provider, "fetch_bytes", fake_fetch)
    owner = provider.MetiPlasticFilmSource()
    doc = owner.fetch_document(source, end=date(2026, 12, 30), session=object())
    assert calls == [provider.LANDING, _URL]
    assert doc.request_key == _PUBLICATION.isoformat()
    assert doc.payload == archive
    assert doc.metadata["latest_observed_month"] == _MONTH.isoformat()
    db = tmp_path / "film.sqlite"
    receipt = doc.fetched_at
    revised = receipt + timedelta(hours=1)
    with closing(initialize_database(db)) as con, con:
        store_document(con, doc)
        store_document(con, replace(doc, fetched_at=revised, payload=_workbook(latest_sales=82691)))
        with pytest.raises(ValueError, match="no retained"):
            provider.read_saved_plastic_film(
                con,
                source_id=_SOURCE,
                published_on=_PUBLICATION,
                cutoff=receipt - timedelta(microseconds=1),
            )
        current = provider.read_saved_plastic_film(
            con, source_id=_SOURCE, published_on=_PUBLICATION, cutoff=receipt
        )
        assert current["body_sha256"] == hashlib.sha256(archive).hexdigest()
        assert current["received_at"] == receipt.isoformat()
        assert current["monthly"][-1]["products"]["0102"]["sales_t"] == 82690
        correction = provider.read_saved_plastic_film(
            con, source_id=_SOURCE, published_on=_PUBLICATION, cutoff=revised
        )
        assert correction["monthly"][-1]["products"]["0102"]["sales_t"] == 82691
    before = db.read_bytes()
    common = ["--db", str(db), "--cutoff", receipt.isoformat()]
    assert economic_main(["read", _SOURCE, "--latest-retained", *common]) == 0
    actual = json.loads(capsys.readouterr().out)
    assert (
        economic_main(["read", _SOURCE, "--published-on", _PUBLICATION.isoformat(), *common]) == 0
    )
    assert json.loads(capsys.readouterr().out) == actual == current
    assert db.read_bytes() == before
    assert calls == [provider.LANDING, _URL]


def test_past_request_cannot_reconstruct_current_edition(monkeypatch):
    calls = []

    def fake_fetch(session, url, **kwargs):
        calls.append(url)
        return _LISTING.encode()

    monkeypatch.setattr(provider, "fetch_bytes", fake_fetch)
    with pytest.raises(IndicatorsProviderError, match="outside requested publication"):
        provider.MetiPlasticFilmSource().fetch_document(
            require_source(_SOURCE), end=date(2026, 12, 13), session=object()
        )
    assert calls == [provider.LANDING]


@pytest.mark.parametrize(
    "listing",
    [
        _LISTING.replace(f'data-value="{_INFID}"', 'data-value="000040000099"'),
        _LISTING.replace("令和8年10月", "令和8年9月"),
        _LISTING + _article(10, "2026-12-14", "000040000099"),
    ],
)
def test_listing_identity_or_edition_ambiguity_fails_before_workbook(monkeypatch, listing):
    calls = []

    def fake_fetch(session, url, **kwargs):
        calls.append(url)
        return listing.encode()

    monkeypatch.setattr(provider, "fetch_bytes", fake_fetch)
    with pytest.raises(IndicatorsProviderError, match="METI production"):
        provider.MetiPlasticFilmSource().fetch_document(
            require_source(_SOURCE), end=date(2026, 12, 30), session=object()
        )
    assert calls == [provider.LANDING]
