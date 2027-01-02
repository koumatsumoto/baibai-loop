"""Country-specific GDP formats retain levels and published nonannual growth."""

import json
from datetime import UTC, date, datetime
from hashlib import sha256

import pytest

from baibai_engine.data_collection.providers.world_macro import accepted_document
from baibai_engine.data_collection.providers.world_macro_document import request_url
from baibai_engine.data_collection.providers.world_national_gdp_document import (
    HK_GDP,
    MY_GDP,
    SG_GDP,
    TW_GDP,
    national_expenditure_rows,
)
from baibai_engine.machine_analysis.observations.world_economy.macro import parse_macro_document

_END = date(2024, 7, 1)
_RECEIVED = datetime(2027, 1, 2, 7, 2, tzinfo=UTC)


def _read(source_id, body):
    document = accepted_document(
        source_id,
        body,
        url=request_url(source_id, _END),
        received_at=_RECEIVED,
        completed_through=_END,
    )
    rows = parse_macro_document(document)
    assert all(row.receipt.body_sha256 == sha256(body).hexdigest() for row in rows)
    return rows


def test_dosm_yoy_from_same_sa_level_not_rounded_qoq():
    body = b"series,date,value\nabs,2023-04-01,100\nabs,2024-01-01,108\nabs,2024-04-01,110\ngrowth_qoq,2024-01-01,1.3\ngrowth_qoq,2024-04-01,1.9\n"
    rows = _read(MY_GDP, body)
    latest = {row.metric: row for row in rows if row.period_end == date(2024, 6, 30)}
    assert latest["real_gdp_qoq"].value == 1.9
    assert latest["real_gdp_yoy"].value == pytest.approx(10)
    assert latest["real_gdp_acceleration_pp"].value == pytest.approx(0.6)
    assert "same-edition" in latest["real_gdp_yoy"].definition
    assert not any(
        row.metric == "real_gdp_yoy" and row.period_start == date(2024, 1, 1) for row in rows
    )


def test_dgbas_uses_real_saqr_and_reported_yoy_not_saar_or_nominal():
    real = "連鎖實質值(2021為參考年)_1.國內生產毛額:2__3合計"
    levels = "金額(新臺幣百萬元)、" + real
    qoq = "對上季增率(saqr,%)、" + real
    saar = "對上季增率折成年率(saar,%)、" + real

    def obs(item, period, kind, value):
        return f"<Obs><Item>{item}</Item><TIME_PERIOD>{period}</TIME_PERIOD><FREQ>Q</FREQ><TYPE>{kind}</TYPE><Item_VALUE>{value}</Item_VALUE></Obs>"

    body = (
        '<DataSet Sender_NAME="行政院主計總處" Tab_NAME="經季節調整之國內生產毛額依支出分-季">'
        + obs(levels, "2023Q2", "原始值", 100)
        + obs(levels, "2024Q1", "原始值", 108)
        + obs(qoq, "2024Q1", "原始值", 1.2)
        + obs(levels, "2024Q2", "原始值", 114.7)
        + obs(levels, "2024Q2", "年增率(%)", 14.72)
        + obs(qoq, "2024Q2", "原始值", 2.86)
        + obs(saar, "2024Q2", "原始值", 11.94)
        + "</DataSet>"
    ).encode()
    latest = {
        row.metric: row.value for row in _read(TW_GDP, body) if row.period_end == date(2024, 6, 30)
    }
    assert latest == pytest.approx(
        {"real_gdp_qoq": 2.86, "real_gdp_yoy": 14.72, "real_gdp_acceleration_pp": 1.66}
    )


def test_hong_kong_uses_sa_total_levels_and_rejects_partial_json():
    title = "Seasonally adjusted Gross Domestic Product (GDP) and its major expenditure components in chained (2024) dollars, and implicit price deflator (IPD) of GDP"
    rows = [
        {
            "GDP_COMPONENT": "",
            "GDP_COMPONENTDesc": "Total",
            "freq": "Q",
            "period": p,
            "sv": "SA1",
            "svDesc": desc,
            "figure": v,
            "sd_value": "r",
        }
        for p, desc, v in [
            ("202306", "HK$ million", 100),
            ("202403", "HK$ million", 108),
            ("202403", "Quarter-to-quarter % change", 1.3),
            ("202406", "HK$ million", 110),
            ("202406", "Quarter-to-quarter % change", 1.9),
        ]
    ]
    rows.append({**rows[-1], "sv": "SA_DEF", "figure": 99})
    payload = {
        "header": {"title": title, "status": {"code": 0}, "count": {"noOfRecords": len(rows)}},
        "dataSet": rows,
    }
    body = json.dumps(payload).encode()
    latest = {
        row.metric: row.value for row in _read(HK_GDP, body) if row.period_end == date(2024, 6, 30)
    }
    assert latest == pytest.approx(
        {"real_gdp_qoq": 1.9, "real_gdp_yoy": 10, "real_gdp_acceleration_pp": 0.6}
    )
    payload["header"]["count"]["noOfRecords"] = len(rows) + 1
    with pytest.raises(ValueError, match="completeness"):
        _read(HK_GDP, json.dumps(payload).encode())


def test_truncated_national_edition_does_not_replace_prior_complete_history():
    body = b"series,date,value\nabs,2023-04-01,100\nabs,2024-04-01,110\ngrowth_qoq,2024-04-01,1.9\n"
    with pytest.raises(ValueError, match="incomplete earlier quarterly history"):
        _read(MY_GDP, body)


def test_singstat_uses_one_sa_level_edition_for_both_growth_rates():
    payload = {
        "StatusCode": 200,
        "DataCount": 1,
        "Data": {
            "id": "M015662",
            "title": "Gross Domestic Product In Chained (2015) Dollars, By Industry (SSIC 2020), Quarterly, Seasonally Adjusted",
            "frequency": "Quarterly",
            "adjustmentType": "Seasonally Adjusted",
            "datasource": "SINGAPORE DEPARTMENT OF STATISTICS",
            "dataLastUpdated": "01/07/2024",
            "row": [
                {
                    "seriesNo": "1",
                    "rowText": "GDP In Chained (2015) Dollars",
                    "uoM": "Million Dollars",
                    "columns": [
                        {"key": period, "value": value}
                        for period, value in (
                            ("2023 2Q", "100"),
                            ("2023 4Q", "106"),
                            ("2024 1Q", "108"),
                            ("2024 2Q", "110"),
                        )
                    ],
                }
            ],
        },
    }
    latest = {
        row.metric: row.value
        for row in _read(SG_GDP, json.dumps(payload).encode())
        if row.period_end == date(2024, 6, 30)
    }
    assert latest == pytest.approx(
        {
            "real_gdp_qoq": 100 * (110 / 108 - 1),
            "real_gdp_yoy": 10,
            "real_gdp_acceleration_pp": 100 * (110 / 108 - 108 / 106),
        }
    )
    payload["Data"]["adjustmentType"] = "Original"
    with pytest.raises(ValueError, match="definition"):
        _read(SG_GDP, json.dumps(payload).encode())


def test_complete_current_bulk_cannot_discard_later_closed_quarter():
    from dataclasses import replace

    from baibai_engine.data_collection.providers.world_macro_document import read_macro_rows

    body = (
        b"series,date,value\n"
        b"abs,2023-04-01,100\n"
        b"abs,2024-01-01,108\n"
        b"abs,2024-04-01,110\n"
        b"abs,2024-07-01,112\n"
        b"growth_qoq,2024-01-01,1.3\n"
        b"growth_qoq,2024-04-01,1.9\n"
        b"growth_qoq,2024-07-01,1.8\n"
    )
    # A fixed old-period reading from the same raw dataset is still permitted.
    historical = read_macro_rows(MY_GDP, body, completed_through=date(2024, 6, 30))
    assert max(row.period_end for row in historical) == date(2024, 6, 30)
    with pytest.raises(ValueError, match="current bulk"):
        _read(MY_GDP, body)
    # An open quarter at the actual receipt is not a completed observation.
    earlier_receipt = accepted_document(
        MY_GDP,
        body,
        url=request_url(MY_GDP, _END),
        received_at=datetime(2024, 8, 1, tzinfo=UTC),
        completed_through=_END,
    )
    assert earlier_receipt.metadata["last_period"] == "2024-06-30"
    current_end = date(2024, 10, 1)
    current = accepted_document(
        MY_GDP,
        body,
        url=request_url(MY_GDP, current_end),
        received_at=_RECEIVED,
        completed_through=current_end,
    )
    assert current.metadata["last_period"] == "2024-09-30"
    assert max(row.period_end for row in parse_macro_document(current)) == date(2024, 9, 30)
    # A previously stored current body with a falsely narrowed metadata cutoff
    # must not hide already completed rows on the serving/strategy path either.
    narrowed = replace(
        current,
        metadata={
            **current.metadata,
            "completed_through": "2024-06-30",
            "last_period": "2024-06-30",
        },
    )
    with pytest.raises(ValueError, match="current bulk"):
        parse_macro_document(narrowed)


def test_taiwan_explicit_expenditure_uses_real_nonannual_rows_only():
    def obs(item, period, kind, value):
        return f"<Obs><Item>{item}</Item><TIME_PERIOD>{period}</TIME_PERIOD><FREQ>Q</FREQ><TYPE>{kind}</TYPE><Item_VALUE>{value}</Item_VALUE></Obs>"

    private = "連鎖實質值(2021為參考年)_2.1民間消費"
    capital = "連鎖實質值(2021為參考年)_2.3資本形成"
    exports = "連鎖實質值(2021為參考年)_3.1商品與服務輸出"
    imports = "連鎖實質值(2021為參考年)_3.2商品與服務輸入"
    payload = (
        '<DataSet Sender_NAME="行政院主計總處" Tab_NAME="經季節調整之國內生產毛額依支出分-季">'
        + obs("金額(新臺幣百萬元)、" + private, "2026Q3", "原始值", 3042923)
        + obs("金額(新臺幣百萬元)、" + private, "2026Q3", "年增率(%)", 5.62)
        + obs("對上季增率(saqr,%)、" + private, "2026Q3", "原始值", 0.91)
        + obs("對上季增率折成年率(saar,%)、" + private, "2026Q3", "原始值", 3.68)
        + obs("金額(新臺幣百萬元)、" + private, "2026Q4", "原始值", 999)
        + obs("對上季增率(saqr,%)、" + capital, "2026Q3", "原始值", 4.99)
        + obs("金額(新臺幣百萬元)、" + exports, "2026Q3", "原始值", 5982286)
        + obs("金額(新臺幣百萬元)、" + exports, "2026Q3", "年增率(%)", 22.17)
        + obs("對上季增率(saqr,%)、" + exports, "2026Q3", "原始值", 3.65)
        + obs("對上季增率折成年率(saar,%)、" + exports, "2026Q3", "原始值", 15.42)
        + obs("金額(新臺幣百萬元)、" + imports, "2026Q3", "原始值", 4526700)
        + obs("金額(新臺幣百萬元)、" + imports, "2026Q3", "年增率(%)", 21.18)
        + obs("對上季增率(saqr,%)、" + imports, "2026Q3", "原始值", 3.3)
        + "</DataSet>"
    ).encode()
    selected = national_expenditure_rows(
        TW_GDP, payload, component="private_consumption", completed_through=date(2026, 9, 30)
    )
    assert {row.measure: row.value for row in selected} == {
        "G1": 0.91,
        "GY": 5.62,
        "level": 3042923,
    }
    assert all(row.period_start == date(2026, 7, 1) for row in selected)
    [capital_row] = national_expenditure_rows(
        TW_GDP, payload, component="gross_capital_formation", completed_through=date(2026, 9, 30)
    )
    assert capital_row.value == 4.99
    assert "not gross fixed capital formation" in capital_row.definition
    for component, expected in (
        ("exports_goods_services", {"G1": 3.65, "GY": 22.17, "level": 5982286}),
        ("imports_goods_services", {"G1": 3.3, "GY": 21.18, "level": 4526700}),
    ):
        rows = national_expenditure_rows(
            TW_GDP, payload, component=component, completed_through=date(2026, 9, 30)
        )
        assert {row.measure: row.value for row in rows} == expected
        assert all("goods and services" in row.definition for row in rows)
    with pytest.raises(ValueError, match="unsupported"):
        national_expenditure_rows(
            TW_GDP, payload, component="exports_goods", completed_through=date(2026, 9, 30)
        )
    with pytest.raises(ValueError, match="unsupported"):
        national_expenditure_rows(
            HK_GDP,
            payload,
            component="gross_capital_formation",
            completed_through=date(2026, 9, 30),
        )
