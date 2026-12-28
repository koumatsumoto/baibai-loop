from datetime import date
from io import BytesIO

import openpyxl
import pytest

from baibai_engine.data_collection.providers.mlit_existing_housing import (
    FIRST_MONTH,
    INDEX_HEADER,
    SAMPLE_HEADER,
    Release,
    parse_latest_release,
    read_volume_series,
)
from baibai_engine.data_collection.transport.context import IndicatorsProviderError

XLSX = "https://www.mlit.go.jp/totikensangyo/content/002048197.xlsx"
RELEASE = date(2026, 12, 25)
LATEST = date(2026, 9, 1)
# Synthetic minimal layout equivalent to the actual public release page.
LISTING = (
    "<h3>最新データ</h3><table><tr><td>公表資料名</td><td>公表資料</td></tr>"
    '<tr><td>既存住宅販売量指数</td><td><a href="/totikensangyo/content/002048197.xlsx">Excel</a></td></tr></table>'
    "<h3>更新情報</h3><table><tr><td>公表日</td><td>対象期間</td><td>公表資料</td></tr>"
    '<tr><td>令和８年12月25日</td><td>令和８年９月分</td><td><a href="/totikensangyo/content/002052057.pdf">PDF</a></td></tr>'
    "<tr><td>令和8年11月30日</td><td>令和8年8月分</td><td>PDF</td></tr></table>"
).encode()


def workbook_bytes(latest: date, *, alteration: str = "") -> bytes:
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    for sheet_name in ("全国", "南関東圏"):
        ws = wb.create_sheet(sheet_name)
        ws["P3"] = "各数値は確報値である"
        for col, sample, label in (
            ("B", "D", "Gross"),
            ("N", "P", "Condominiums\r\nexcept under 30㎡"),
        ):
            ws[f"{col}5"] = label
            ws[f"{col}8"] = INDEX_HEADER
            ws[f"{sample}8"] = SAMPLE_HEADER
        day = FIRST_MONTH
        row = 9
        while day <= latest:
            ws[f"A{row}"] = day.year * 100 + day.month
            ws[f"B{row}"] = 100.5
            ws[f"D{row}"] = 4200
            ws[f"N{row}"] = 81.3
            ws[f"P{row}"] = 2000
            day = date(day.year + (day.month == 12), day.month % 12 + 1, 1)
            row += 1
        ws[f"A{row + 2}"] = "年次ネンジ"
        ws[f"A{row + 3}"] = 2008
        ws[f"B{row + 3}"] = 999
        if sheet_name == "全国":
            if alteration == "header":
                ws["N5"] = "Condominiums"
            elif alteration == "provisional":
                ws["P3"] = "速報値"
            elif alteration == "formula":
                ws["N9"] = "=1+2"
            elif alteration == "duplicate":
                ws["A10"] = 200801
            elif alteration == "missing":
                ws["N9"] = None
                ws["P9"] = None
            elif alteration == "zero":
                ws["N9"] = 0
                ws["P9"] = 0
    content = BytesIO()
    wb.save(content)
    wb.close()
    return content.getvalue()


def test_current_link_date_scope_and_source_identity():
    assert parse_latest_release(LISTING) == Release(XLSX, RELEASE, LATEST)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (b"/totikensangyo/content/002048197.xlsx", b"https://example.org/002048197.xlsx"),
        (b"/totikensangyo/content/002048197.xlsx", b"/report/press/content/002052060.xlsx"),
        (b"/totikensangyo/content/002048197.xlsx", b"/totikensangyo/content/002048197.xlsx?x=1"),
        ("令和８年９月分".encode(), "令和８年12月分".encode()),
        ("令和８年12月25日".encode(), "不明".encode()),
        (b"Excel</a>", b'Excel</a><a href="/totikensangyo/content/9999999.xlsx">Excel</a>'),
    ],
)
def test_malformed_or_incompatible_release_stops(old, new):
    with pytest.raises(IndicatorsProviderError):
        parse_latest_release(LISTING.replace(old, new))


def test_three_monthly_series_not_annual_and_missing_distinct_from_zero():
    last = date(2008, 2, 1)
    data = read_volume_series(workbook_bytes(last, alteration="missing"), latest_month=last)
    assert len(data) == 6
    assert {p.series_id for p in data} == {
        "national_total",
        "national_condominium_ge30",
        "south_kanto_condominium_ge30",
    }
    row = next(
        p
        for p in data
        if p.series_id == "national_condominium_ge30" and p.observed_month == FIRST_MONTH
    )
    assert (row.index, row.sample_count, row.sheet, row.index_cell, row.sample_cell) == (
        None,
        None,
        "全国",
        "N9",
        "P9",
    )
    zero = next(
        p
        for p in read_volume_series(workbook_bytes(last, alteration="zero"), latest_month=last)
        if p.series_id == row.series_id and p.observed_month == FIRST_MONTH
    )
    assert (zero.index, zero.sample_count) == (0, 0)
    assert all(p.index != 999 and p.observed_month <= last for p in data)


@pytest.mark.parametrize("alteration", ["header", "provisional", "formula", "duplicate"])
def test_wrong_scope_or_incomplete_monthly_workbook_stops(alteration):
    last = date(2008, 2, 1)
    with pytest.raises(IndicatorsProviderError):
        read_volume_series(workbook_bytes(last, alteration=alteration), latest_month=last)
    with pytest.raises(IndicatorsProviderError):
        read_volume_series(workbook_bytes(FIRST_MONTH), latest_month=last)
