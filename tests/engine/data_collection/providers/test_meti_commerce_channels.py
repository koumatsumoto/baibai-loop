import hashlib
import json
from contextlib import closing
from dataclasses import replace
from datetime import date, timedelta
from io import BytesIO

import pytest
from openpyxl import Workbook

from baibai_engine.data_collection.acquisition.policy import (
    acquisition_groups,
    retains_all_returned_periods,
)
from baibai_engine.data_collection.catalog import require_source
from baibai_engine.data_collection.providers import meti_commerce_channels as provider
from baibai_engine.data_collection.receipts.native_sources.documents import store_document
from baibai_engine.data_collection.receipts.native_sources.store import initialize_database
from baibai_engine.data_collection.transport.context import IndicatorsProviderError
from baibai_jobs.acquisition.economic_cli import main as economic_main

_SOURCE = "meti-commerce-retail-channels"
_MONTH = date(2026, 11, 1)
_PUBLICATION = date(2026, 12, 28)
_INFID = "000040558884"
_URL = f"https://www.e-stat.go.jp/stat-search/file-download?statInfId={_INFID}&fileKind=0"
_AMOUNTS = "Sales value & Number of establishments"
_RATES = (
    "The percentage change from the same month/term of the previous year "
    "which is calculated using the linked coefficient to adjust for discrepancies.(%)"
)


def _article(month, publication, infid):
    return f"""
      <article>
        <li><span>調査年月</span>2026年{month}月</li>
        <li><span>公開（更新）日</span>{publication}</li>
        <a href="/stat-search/file-download?statInfId={infid}&amp;fileKind=0">EXCEL</a>
        <a href="/stat-search/file-download?statInfId={infid}&amp;fileKind=2">PDF</a>
        <a data-value="{infid}"><span>商業動態統計速報(2026年{month}月分)</span></a>
      </article>
    """


_LISTING = _article(11, "2026-12-28", _INFID) + _article(10, "2026-11-30", "000040537621")

# Exact columns and selected monthly/quarter figures from the 2026-11 official
# advance edition (Tables 12, 15 and 18), reduced surrounding period rows.
_TABLE_CASES = (
    (
        "DB_Table15",
        "第15表ドラッグストア商品別販売額等及び前年（度、同期、同月）比増減率",
        (
            "商品販売額",
            "調剤医薬品",
            "ＯＴＣ医薬品",
            "ヘルスケア用品（衛生用品）・介護・ベビー",
            "健康食品",
            "ビューティケア（化粧品・小物）",
            "トイレタリー",
            "家庭用品・日用消耗品・ペット用品",
            "食品",
            "その他",
            "店舗数",
        ),
        (2469869, 268506, 250859, 126673, 77915, 330820, 202224, 337186, 842746, 32940, 20847),
        (3.1, 9.4, -1.8, 0.2, 0.7, 2.6, 4.1, 3.7, 3.1, 0.6, 3.1),
        (814822, 89087, 84995, 43326, 24149, 109026, 67430, 111623, 273718, 11468, 20900),
        (2.4, 8.5, -4.3, -1.8, -1, 4.1, 5.5, 5.1, 1.3, 5.3, 2.8),
    ),
    (
        "DB_Table18",
        "第18表 ホームセンター商品別販売額等及び前年（度、同期、同月）比増減率",
        (
            "商品販売額",
            "ＤＩＹ用具・素材",
            "電気",
            "インテリア",
            "家庭用品・日用品",
            "園芸・エクステリア",
            "ペット・ペット用品",
            "カー用品・アウトドア",
            "オフィス・カルチャー",
            "その他",
            "店舗数",
        ),
        (853130, 194282, 57018, 43059, 192670, 129772, 75621, 48389, 36768, 75551, 4584),
        (1.2, 2.9, 6.5, -2.2, 0.6, 0.7, 0.8, -2, 6.5, -2.7, 0.7),
        (285849, 68105, 24787, 16045, 61065, 35421, 25251, 13163, 13844, 28168, 4593),
        (-0.1, 0.9, 8, -4.3, -0.6, -6, 1.9, 3.3, -0.9, -0.8, 0.7),
    ),
    (
        "DB_Table12",
        "第12表 家電大型専門店商品別販売額等及び前年（度、同期、同月）比増減率",
        (
            "商品販売額",
            "ＡＶ家電",
            "ビジュアル家電",
            "オーディオ家電",
            "情報家電",
            "情報家電本体",
            "情報家電周辺機器",
            "通信家電",
            "カメラ類",
            "生活家電",
            "家事家電",
            "調理家電",
            "理美容家電",
            "季節家電",
            "その他",
            "住宅設備家電",
            "その他",
            "店舗数",
        ),
        (
            1278674,
            133417,
            99063,
            34354,
            206186,
            104025,
            102161,
            142834,
            37256,
            593339,
            147114,
            169943,
            58111,
            218171,
            165642,
            30644,
            134998,
            2644,
        ),
        (
            3.2,
            3,
            4.2,
            -0.5,
            -18.4,
            -30.4,
            -1.2,
            22.7,
            5.2,
            6.9,
            2.3,
            1.3,
            8.3,
            14.7,
            10.4,
            6.1,
            11.5,
            -0.2,
        ),
        (
            408478,
            44546,
            33561,
            10985,
            72683,
            37724,
            34959,
            51523,
            11342,
            170231,
            45754,
            51440,
            17855,
            55182,
            58153,
            11542,
            46611,
            2644,
        ),
        (
            -0.9,
            -4.5,
            -2.3,
            -10.6,
            -19.4,
            -26.4,
            -10.1,
            16.4,
            -1.6,
            2.8,
            -2,
            -0.7,
            -1,
            12.6,
            7.5,
            7.5,
            7.5,
            -0.4,
        ),
    ),
)


def _workbook(*, wrong=None, revised=False):
    book = Workbook()
    book.remove(book.active)
    for name, title, labels, q_amounts, q_rates, nov_amounts, nov_rates in _TABLE_CASES:
        sheet = book.create_sheet(name)
        sheet["A1"] = title
        last_column = 6 + len(labels)
        padding = (None,) * (len(labels) - 11)
        for column, label in enumerate(labels, 7):
            sheet.cell(3, column, label)
            sheet.cell(4, column, "店" if column == last_column else "百万円")
            sheet.cell(6, column, "establishments" if column == last_column else "million yen")
        for row, values in enumerate(
            (
                ("2025000000", "2025年", "C.Y.", "2025", (1,) * len(labels), (2,) * len(labels)),
                ("2025100000", "2025年度", "F.Y.", "2025", (1,) * len(labels), (2,) * len(labels)),
                ("2026000709", "2026年7～9月", "Q3", "2026", q_amounts, q_rates),
                (
                    "2026000909",
                    "2026年9月",
                    "Sep",
                    "2026",
                    (100, "X", "***", 0, None, 1, 2, 3, 4, 5, 6, *padding),
                    (0, "X", "***", None, 0, 1, -2, 3, 4, 5, 6, *padding),
                ),
                ("2026001010", "2026年10月", "Oct", "2026", (1,) * len(labels), (2,) * len(labels)),
                ("2026001111", "2026年11月", "Nov", "2026", nov_amounts, nov_rates),
            ),
            7,
        ):
            code, period_label, term, year, amounts, rates = values
            for offset, measure, heading, cells in (
                (0, "販売額等", _AMOUNTS, amounts),
                (6, "増減率(%)", _RATES, rates),
            ):
                for col, value in enumerate(
                    (code, period_label, term, year, measure, heading, *cells), 1
                ):
                    sheet.cell(row + offset, col, value)
    selected = book["DB_Table15"]
    appliances = book["DB_Table12"]
    appliances["V10"] = 0
    appliances["V16"] = "***"
    appliances["T16"] = 0
    if revised:
        selected["G12"] = 814823
    if wrong == "unit":
        selected["I4"] = "千円"
    elif wrong == "category":
        selected["I3"] = "食品"
    elif wrong == "amount":
        selected["H10"] = "unknown"
    elif wrong == "appliance_unit":
        appliances["V4"] = "千円"
    elif wrong == "appliance_category":
        appliances["K3"] = "通信家電"
    elif wrong == "rate_heading":
        selected["F18"] = "Independent year-over-year ratio"
    elif wrong == "period":
        selected["C18"] = "Oct"
    elif wrong == "missing_rate":
        selected.delete_rows(18)
    elif wrong == "duplicate":
        selected.append([selected.cell(12, col).value for col in range(1, 18)])
    output = BytesIO()
    book.save(output)
    return output.getvalue()


def test_channel_rows_separate_reported_sales_counts_and_linked_rates():
    result = provider._read(_workbook(), _MONTH)
    drug = result["drugstores"]
    home = result["home_centers"]
    appliances = result["large_electronics_retailers"]
    assert drug["columns"]["otc_pharmaceuticals"] == {
        "label": "ＯＴＣ医薬品",
        "column": "I",
        "amount_unit": "million yen",
    }
    assert home["columns"]["establishments"]["amount_unit"] == "establishments"
    for table in (drug, home, appliances):
        assert [row["period"] for row in table["monthly"]] == [
            "2026-09-01",
            "2026-10-01",
            "2026-11-01",
        ]
        assert [row["period"] for row in table["quarterly"]] == ["2026-Q3"]
        assert "annual" not in table
    latest = drug["monthly"][-1]
    assert (latest["time_code"], latest["amount_row"], latest["yoy_row"]) == ("2026001111", 12, 18)
    assert latest["reported_sales_and_stores"]["total_sales"] == 814822
    assert latest["reported_sales_and_stores"]["establishments"] == 20900
    assert latest["reported_sales_and_stores"]["otc_pharmaceuticals"] == 84995
    assert latest["official_yoy_pct"]["otc_pharmaceuticals"] == -4.3
    assert latest["official_yoy_pct"]["establishments"] == 2.8
    assert home["monthly"][-1]["official_yoy_pct"]["gardening_exteriors"] == -6
    assert home["monthly"][-1]["reported_sales_and_stores"]["gardening_exteriors"] == 35421
    assert home["quarterly"][-1]["reported_sales_and_stores"]["establishments"] == 4584
    assert home["quarterly"][-1]["reported_sales_and_stores"]["total_sales"] == 853130
    assert list(appliances["columns"]) == [
        "total_sales",
        "audio_visual_appliances",
        "information_appliances",
        "information_appliances_main_units",
        "information_appliances_peripherals",
        "communication_appliances",
        "home_electric_appliances",
        "seasonal_appliances",
        "housing_equipment_appliances",
        "establishments",
    ]
    assert appliances["columns"]["information_appliances_main_units"] == {
        "label": "情報家電本体",
        "column": "L",
        "amount_unit": "million yen",
    }
    assert appliances["columns"]["establishments"]["column"] == "X"
    appliance_latest = appliances["monthly"][-1]
    assert appliance_latest["reported_sales_and_stores"] == {
        "total_sales": 408478,
        "audio_visual_appliances": 44546,
        "information_appliances": 72683,
        "information_appliances_main_units": 37724,
        "information_appliances_peripherals": 34959,
        "communication_appliances": 51523,
        "home_electric_appliances": 170231,
        "seasonal_appliances": 55182,
        "housing_equipment_appliances": 11542,
        "establishments": 2644,
    }
    assert appliance_latest["official_yoy_pct"] == {
        "total_sales": -0.9,
        "audio_visual_appliances": -4.5,
        "information_appliances": -19.4,
        "information_appliances_main_units": -26.4,
        "information_appliances_peripherals": -10.1,
        "communication_appliances": 16.4,
        "home_electric_appliances": 2.8,
        "seasonal_appliances": 12.6,
        "housing_equipment_appliances": 7.5,
        "establishments": -0.4,
    }
    quarter = appliances["quarterly"][-1]
    assert quarter["official_yoy_pct"]["information_appliances_main_units"] == -30.4
    assert quarter["official_yoy_pct"]["seasonal_appliances"] == 14.7
    assert quarter["reported_sales_and_stores"]["establishments"] == 2644
    assert appliances["monthly"][0]["reported_sales_and_stores"]["seasonal_appliances"] is None
    assert appliances["monthly"][0]["official_yoy_pct"]["seasonal_appliances"] == 0
    assert (
        appliances["monthly"][0]["reported_sales_and_stores"]["housing_equipment_appliances"] == 0
    )
    assert appliances["monthly"][0]["official_yoy_pct"]["housing_equipment_appliances"] == "***"
    low = drug["monthly"][0]
    for key, value in (
        ("dispensing_pharmaceuticals", "X"),
        ("otc_pharmaceuticals", "***"),
        ("health_care_nursing_baby", 0),
        ("health_foods", None),
    ):
        assert low["reported_sales_and_stores"][key] == value
    assert low["official_yoy_pct"]["health_foods"] == 0
    assert low["official_yoy_pct"]["health_care_nursing_baby"] is None


@pytest.mark.parametrize(
    "wrong",
    [
        "unit",
        "category",
        "appliance_unit",
        "appliance_category",
        "amount",
        "rate_heading",
        "period",
        "missing_rate",
        "duplicate",
    ],
)
def test_reject_other_table_or_unmatched_published_period(wrong):
    with pytest.raises(IndicatorsProviderError, match="invalid METI"):
        provider._read(_workbook(wrong=wrong), _MONTH)
    with pytest.raises(IndicatorsProviderError, match="invalid METI"):
        provider._read(_workbook(), date(2026, 10, 1))


def test_same_document_received_revision_and_native_read_are_exact(tmp_path, monkeypatch, capsys):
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
    owner = provider.MetiCommerceChannelsSource()
    doc = owner.fetch_document(source, end=date(2026, 12, 30), session=object())
    assert doc.request_key == _PUBLICATION.isoformat()
    assert doc.payload == archive
    assert doc.metadata["edition"] == "advance"
    assert doc.metadata["latest_observed_month"] == _MONTH.isoformat()
    db = tmp_path / "commerce.sqlite"
    receipt = doc.fetched_at
    revised = receipt + timedelta(hours=1)
    with closing(initialize_database(db)) as con, con:
        store_document(con, doc)
        store_document(con, replace(doc, fetched_at=revised, payload=_workbook(revised=True)))
        with pytest.raises(ValueError, match="no retained"):
            provider.read_saved_commerce_channels(
                con,
                source_id=_SOURCE,
                published_on=_PUBLICATION,
                cutoff=receipt - timedelta(microseconds=1),
            )
        current = provider.read_saved_commerce_channels(
            con, source_id=_SOURCE, published_on=_PUBLICATION, cutoff=receipt
        )
        assert current["body_sha256"] == hashlib.sha256(archive).hexdigest()
        assert current["received_at"] == receipt.isoformat()
        assert (
            current["tables"]["drugstores"]["monthly"][-1]["reported_sales_and_stores"][
                "total_sales"
            ]
            == 814822
        )
        correction = provider.read_saved_commerce_channels(
            con, source_id=_SOURCE, published_on=_PUBLICATION, cutoff=revised
        )
        assert (
            correction["tables"]["drugstores"]["monthly"][-1]["reported_sales_and_stores"][
                "total_sales"
            ]
            == 814823
        )
        # A later edition changes no stored earlier receipt at its fixed cutoff.
        assert (
            current["tables"]["drugstores"]["monthly"][-1]["official_yoy_pct"]["total_sales"] == 2.4
        )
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


def test_past_request_cannot_reconstruct_current_advance_edition(monkeypatch):
    calls = []

    def fake_fetch(session, url, **kwargs):
        calls.append(url)
        return _LISTING.encode()

    monkeypatch.setattr(provider, "fetch_bytes", fake_fetch)
    with pytest.raises(IndicatorsProviderError, match="outside requested publication"):
        provider.MetiCommerceChannelsSource().fetch_document(
            require_source(_SOURCE), end=date(2026, 12, 27), session=object()
        )
    assert calls == [provider.LANDING]


@pytest.mark.parametrize(
    "listing",
    [
        _LISTING.replace(f'data-value="{_INFID}"', 'data-value="000040000099"'),
        _LISTING.replace("(2026年11月分)", "(2026年10月分)"),
        _LISTING + _article(11, "2026-12-28", "000040000099"),
    ],
)
def test_listing_identity_or_edition_ambiguity_fails_before_workbook(monkeypatch, listing):
    calls = []

    def fake_fetch(session, url, **kwargs):
        calls.append(url)
        return listing.encode()

    monkeypatch.setattr(provider, "fetch_bytes", fake_fetch)
    with pytest.raises(IndicatorsProviderError, match="METI commerce"):
        provider.MetiCommerceChannelsSource().fetch_document(
            require_source(_SOURCE), end=date(2026, 12, 30), session=object()
        )
    assert calls == [provider.LANDING]
