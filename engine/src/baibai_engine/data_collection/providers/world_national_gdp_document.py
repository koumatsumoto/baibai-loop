"""Native seasonally adjusted real GDP levels and reported growth in three official files."""

from __future__ import annotations

import calendar
import csv
import io
import json
import math
import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date
from typing import cast

from defusedxml import ElementTree as ET  # type: ignore[import-untyped]

from baibai_engine.primitives.json import unique_json_object

MY_GDP = "world_my_dosm_gdp"
TW_GDP = "world_tw_dgbas_gdp"
HK_GDP = "world_hk_csd_gdp"
SG_GDP = "world_sg_singstat_gdp"
NATIONAL_GDP_IDS = frozenset((MY_GDP, TW_GDP, HK_GDP, SG_GDP))


@dataclass(frozen=True, slots=True)
class NationalGDPRow:
    period_start: date
    measure: str
    value: float | None
    status: str
    definition: str


def _quarter_start(year: int, month: int) -> date:
    if month not in (1, 4, 7, 10):
        raise ValueError("national GDP coordinate is not a calendar quarter")
    return date(year, month, 1)


def _number(raw: str | int | float | None) -> float | None:
    if raw in (None, ""):
        return None
    if isinstance(raw, bool):
        raise ValueError("national GDP value is not a number")
    value = float(raw)
    if not math.isfinite(value):
        raise ValueError("national GDP value is not finite")
    return value


def _dosm_rows(payload: bytes) -> Iterator[NationalGDPRow]:
    reader = csv.DictReader(io.StringIO(payload.decode("utf-8-sig")), strict=True)
    if reader.fieldnames != ["series", "date", "value"]:
        raise ValueError("DOSM GDP source columns differ")
    definition = "DOSM quarterly real GDP, constant 2015 prices, seasonally adjusted with SEAM"
    for row in reader:
        if None in row or None in row.values() or row["series"] not in ("abs", "growth_qoq"):
            raise ValueError("DOSM GDP row differs from its source series")
        first = date.fromisoformat(row["date"])
        if first.day != 1 or first != _quarter_start(first.year, first.month):
            raise ValueError("DOSM GDP period is not a quarter start")
        if first < date(2023, 1, 1):
            continue
        measure = "level" if row["series"] == "abs" else "G1"
        yield NationalGDPRow(first, measure, _number(row["value"]), "reported", definition)


_GDP_FIRST_PERIOD = date(2023, 1, 1)
_TW_REAL = "連鎖實質值(2021為參考年)_1.國內生產毛額:2__3合計"
_TW_EXPENDITURE = {
    "private_consumption": ("連鎖實質值(2021為參考年)_2.1民間消費", "private consumption"),
    "gross_capital_formation": (
        "連鎖實質值(2021為參考年)_2.3資本形成",
        "gross capital formation (not gross fixed capital formation)",
    ),
    "exports_goods_services": (
        "連鎖實質值(2021為參考年)_3.1商品與服務輸出",
        "exports of goods and services",
    ),
    "imports_goods_services": (
        "連鎖實質值(2021為參考年)_3.2商品與服務輸入",
        "imports of goods and services",
    ),
}


def _dgbas_rows(
    payload: bytes, *, component: str = "gdp", first_period: date = _GDP_FIRST_PERIOD
) -> Iterator[NationalGDPRow]:
    root = ET.fromstring(payload)
    if (
        root.tag != "DataSet"
        or root.get("Sender_NAME") != "行政院主計總處"
        or root.get("Tab_NAME") != "經季節調整之國內生產毛額依支出分-季"
    ):
        raise ValueError("DGBAS GDP source identity differs")
    if component == "gdp":
        real, label = _TW_REAL, "GDP"
    else:
        real, label = _TW_EXPENDITURE[component]
    level = "金額(新臺幣百萬元)、" + real
    qoq = "對上季增率(saqr,%)、" + real
    definition = (
        f"Taiwan DGBAS seasonally adjusted real {label}, chained volume reference year 2021"
    )
    for row in root.findall("Obs"):
        item = row.findtext("Item")
        if item not in (level, qoq):
            continue
        kind = row.findtext("TYPE")
        if kind not in ("原始值", "年增率(%)") or row.findtext("FREQ") != "Q":
            raise ValueError("DGBAS GDP series dimension differs")
        if item == qoq and kind == "年增率(%)":
            continue  # No yearly change of the growth rate itself.
        period = re.fullmatch(r"(\d{4})Q([1-4])", row.findtext("TIME_PERIOD", ""))
        if period is None:
            raise ValueError("DGBAS GDP quarter differs")
        first = _quarter_start(int(period[1]), int(period[2]) * 3 - 2)
        if first < first_period:
            continue
        measure = "G1" if item == qoq else "GY" if kind == "年增率(%)" else "level"
        yield NationalGDPRow(
            first, measure, _number(row.findtext("Item_VALUE")), "reported", definition
        )


_HK_TITLE = (
    "Seasonally adjusted Gross Domestic Product (GDP) and its major expenditure components "
    "in chained (2024) dollars, and implicit price deflator (IPD) of GDP"
)
_HK_EXPENDITURE = {
    "private_consumption": ("PCE", "Private consumption expenditure"),
    "exports_goods": ("XG", "Exports of goods (f.o.b.)"),
    "exports_services": ("XS", "Exports of services"),
    "imports_goods": ("MG", "Imports of goods (f.o.b.)"),
    "imports_services": ("MS", "Imports of services"),
}


def _hk_rows(
    payload: bytes, *, component: str = "gdp", first_period: date = _GDP_FIRST_PERIOD
) -> Iterator[NationalGDPRow]:
    data = json.loads(payload, object_pairs_hook=unique_json_object)
    if not isinstance(data, dict):
        raise ValueError("Hong Kong GDP source is not an object")
    header = data.get("header")
    rows = data.get("dataSet")
    if not isinstance(header, dict) or not isinstance(rows, list):
        raise ValueError("Hong Kong GDP source shape differs")
    status, count = header.get("status"), header.get("count")
    if (
        header.get("title") != _HK_TITLE
        or not isinstance(status, dict)
        or status.get("code") != 0
        or not isinstance(count, dict)
        or count.get("noOfRecords") != len(rows)
    ):
        raise ValueError("Hong Kong GDP source identity or completeness differs")
    if component == "gdp":
        code, label, subject = "", "Total", "GDP"
    else:
        code, label = _HK_EXPENDITURE[component]
        subject = label.lower()
    definition = (
        f"Hong Kong Census and Statistics Department real {subject}, "
        "chained 2024 dollars, seasonally adjusted"
    )
    for item in rows:
        if not isinstance(item, dict):
            raise ValueError("Hong Kong GDP data row is not an object")
        row = cast(dict[str, object], item)
        if (
            row.get("GDP_COMPONENT") != code
            or row.get("GDP_COMPONENTDesc") != label
            or row.get("sv") != "SA1"
        ):
            continue
        desc = row.get("svDesc")
        if desc not in ("HK$ million", "Quarter-to-quarter % change") or row.get("freq") != "Q":
            raise ValueError("Hong Kong total real GDP measure differs")
        period = row.get("period")
        if not isinstance(period, str) or not re.fullmatch(r"\d{4}(03|06|09|12)", period):
            raise ValueError("Hong Kong GDP period differs")
        first = _quarter_start(int(period[:4]), int(period[4:]) - 2)
        if first < first_period:
            continue
        value, note = row.get("figure"), row.get("sd_value")
        if (value is not None and not isinstance(value, (int, float))) or not isinstance(note, str):
            raise ValueError("Hong Kong GDP observation differs")
        measure = "level" if desc == "HK$ million" else "G1"
        row_definition = definition
        if component != "gdp" and "[φ3]" in note:
            notes = header.get("tablenote")
            if (
                not isinstance(notes, list)
                or "[φ3] Figure denotes increase or decrease of less than 0.05%." not in notes
            ):
                raise ValueError("Hong Kong rounded observation definition differs")
            row_definition += "; published figure denotes increase or decrease of less than 0.05%"
        yield NationalGDPRow(first, measure, _number(value), note or "reported", row_definition)


_SG_TITLE = (
    "Gross Domestic Product In Chained (2015) Dollars, By Industry (SSIC 2020), "
    "Quarterly, Seasonally Adjusted"
)


def _singstat_rows(payload: bytes) -> Iterator[NationalGDPRow]:
    result = json.loads(payload, object_pairs_hook=unique_json_object)
    if (
        not isinstance(result, dict)
        or result.get("StatusCode") != 200
        or result.get("DataCount") != 1
    ):
        raise ValueError("SingStat real GDP response differs")
    data = result.get("Data")
    if (
        not isinstance(data, dict)
        or data.get("id") != "M015662"
        or data.get("title") != _SG_TITLE
        or data.get("frequency") != "Quarterly"
        or data.get("adjustmentType") != "Seasonally Adjusted"
        or data.get("datasource") != "SINGAPORE DEPARTMENT OF STATISTICS"
        or data.get("isMore") is True
        or result.get("isMore") is True
    ):
        raise ValueError("SingStat GDP definition or edition is incomplete")
    edition = data.get("dataLastUpdated")
    rows = data.get("row")
    if not isinstance(edition, str) or not isinstance(rows, list):
        raise ValueError("SingStat GDP edition date or rows missing")
    update = date.strptime(edition, "%d/%m/%Y")
    selected = [row for row in rows if isinstance(row, dict) and row.get("seriesNo") == "1"]
    if (
        len(selected) != 1
        or selected[0].get("rowText") != "GDP In Chained (2015) Dollars"
        or selected[0].get("uoM") != "Million Dollars"
        or not isinstance(columns := selected[0].get("columns"), list)
    ):
        raise ValueError("SingStat total seasonally adjusted real GDP level differs")
    definition = (
        "Singapore Department of Statistics M015662, seasonally adjusted real GDP "
        f"in chained 2015 dollars, edition updated {update.isoformat()}"
    )
    for column in columns:
        if not isinstance(column, dict):
            raise ValueError("SingStat GDP column differs")
        period, value = column.get("key"), column.get("value")
        if not isinstance(period, str) or not isinstance(value, str):
            raise ValueError("SingStat GDP period or value differs")
        match = re.fullmatch(r"(\d{4}) ([1-4])Q", period)
        if match is None:
            raise ValueError("SingStat GDP period is not a calendar quarter")
        first = _quarter_start(int(match[1]), int(match[2]) * 3 - 2)
        if first < date(2023, 1, 1):
            continue
        yield NationalGDPRow(
            first, "level", _number(None if value == "na" else value), "reported", definition
        )


def national_gdp_rows(source_id: str, payload: bytes) -> Iterator[NationalGDPRow]:
    if source_id == MY_GDP:
        yield from _dosm_rows(payload)
    elif source_id == TW_GDP:
        yield from _dgbas_rows(payload)
    elif source_id == HK_GDP:
        yield from _hk_rows(payload)
    elif source_id == SG_GDP:
        yield from _singstat_rows(payload)
    else:
        raise ValueError("unknown national GDP source")


def national_expenditure_rows(
    source_id: str, payload: bytes, *, component: str, completed_through: date
) -> tuple[NationalGDPRow, ...]:
    """Select one named component of the same retained national-account document, not GDP."""
    if not (
        (source_id == HK_GDP and component in _HK_EXPENDITURE)
        or (source_id == TW_GDP and component in _TW_EXPENDITURE)
    ):
        raise ValueError("unsupported retained national expenditure component")
    # Anchor the last twenty calendar quarters to the retained edition boundary.
    month = (completed_through.month - 1) // 3 * 3 + 1
    last = date(completed_through.year, month, 1)
    if completed_through != date(
        last.year, month + 2, calendar.monthrange(last.year, month + 2)[1]
    ):
        raise ValueError("national expenditure receipt lacks a completed calendar quarter")
    index = last.year * 12 + last.month - 1 - 57
    first = date(index // 12, index % 12 + 1, 1)
    rows = (
        _hk_rows(payload, component=component, first_period=first)
        if source_id == HK_GDP
        else _dgbas_rows(payload, component=component, first_period=first)
    )
    selected: dict[tuple[date, str], NationalGDPRow] = {}
    for row in rows:
        if row.period_start > last:
            continue
        key = (row.period_start, row.measure)
        if key in selected:
            raise ValueError("duplicate national expenditure observation coordinate")
        selected[key] = row
    if not selected:
        raise ValueError("retained national expenditure component is unavailable")
    return tuple(selected[key] for key in sorted(selected))
