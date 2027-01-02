"""Exact public OECD QNA and BIS bulk editions for the independent world profile."""

from __future__ import annotations

import calendar
import csv
import io
import math
import re
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Literal
from urllib.parse import urlencode

from baibai_engine.data_collection.providers.world_industrial_production_document import (
    CONTENT_TYPE as INDUSTRIAL_CONTENT_TYPE,
)
from baibai_engine.data_collection.providers.world_industrial_production_document import (
    EDITION as INDUSTRIAL_EDITION,
)
from baibai_engine.data_collection.providers.world_industrial_production_document import (
    SOURCE_ID as INDUSTRIAL_PRODUCTION,
)
from baibai_engine.data_collection.providers.world_industrial_production_document import (
    SOURCE_URL as INDUSTRIAL_URL,
)
from baibai_engine.data_collection.providers.world_industrial_production_document import (
    request_url as industrial_request_url,
)
from baibai_engine.data_collection.providers.world_national_gdp_document import (
    HK_GDP,
    MY_GDP,
    NATIONAL_GDP_IDS,
    SG_GDP,
    TW_GDP,
    national_gdp_rows,
)
from baibai_engine.data_collection.providers.world_retail_volume_document import (
    CONTENT_TYPE as RETAIL_CONTENT_TYPE,
)
from baibai_engine.data_collection.providers.world_retail_volume_document import (
    EDITION as RETAIL_EDITION,
)
from baibai_engine.data_collection.providers.world_retail_volume_document import (
    SOURCE_ID as RETAIL_VOLUME,
)
from baibai_engine.data_collection.providers.world_retail_volume_document import (
    SOURCE_URL as RETAIL_URL,
)
from baibai_engine.data_collection.providers.world_retail_volume_document import (
    request_url as retail_request_url,
)
from baibai_engine.primitives.time import JST

GDP_G20 = "world_oecd_g20_gdp"
GDP_EXTRA = "world_oecd_extra_gdp"
OECD_GDP_IDS = frozenset((GDP_G20, GDP_EXTRA))
OECD_TRADE_VOLUME = "world_oecd_g20_trade_volume"
OECD_HOUSEHOLD_CONSUMPTION = "world_oecd_g20_household_consumption"
OECD_GROWTH_IDS = OECD_GDP_IDS | {OECD_TRADE_VOLUME, OECD_HOUSEHOLD_CONSUMPTION}
BIS_CPI = "world_bis_headline_cpi"
BIS_RATE = "world_bis_policy_rate"
REQUEST_KEY = "current"
FIRST_DAY = date(2024, 1, 1)
_BIS_DAILY_FIRST = date(2026, 1, 1)
OECD_LONG_HISTORY_START = date(2017, 1, 1)
OECD_TERMS = "https://www.oecd.org/en/about/terms-conditions.html"
BIS_TERMS = "https://data.bis.org/help/legal"

_G20 = "AUS+BRA+CAN+CHN+DEU+FRA+GBR+IDN+IND+ITA+JPN+KOR+MEX+SAU+USA+ZAF+EA"
_EXTRA = "CHE+IRL+NLD"
_OECD_ROOT = "https://sdmx.oecd.org/public/rest/data/OECD.SDD.NAD,DSD_NAMAIN1@"
_OECD_KEY = ".{sector}.S1.{transaction}._Z._Z.{expenditure}.PC.L.G1+GY.T0102"
_TRADE_MEASURES = frozenset(("P6_G1", "P6_GY", "P7_G1", "P7_GY"))
_CONSUMPTION_MEASURES = frozenset(("P3_G1", "P3_GY"))
# The core pilot economies in this source must support a same-quarter comparison.
_EXPENDITURE_PILOT_AREAS = frozenset(("JP", "US", "CN", "IN", "ID", "DE"))
_BIS_ROOT = "https://data.bis.org/static/bulk/"
_OECD_AREAS = dict(
    zip(
        (_G20 + "+" + _EXTRA).split("+"),
        [
            "AU",
            "BR",
            "CA",
            "CN",
            "DE",
            "FR",
            "GB",
            "ID",
            "IN",
            "IT",
            "JP",
            "KR",
            "MX",
            "SA",
            "US",
            "ZA",
            "EA",
            "CH",
            "IE",
            "NL",
        ],
        strict=True,
    )
)
_BIS_AREAS = frozenset(
    [
        "AE",
        "AU",
        "BR",
        "CA",
        "CH",
        "CN",
        "DE",
        "FR",
        "GB",
        "HK",
        "ID",
        "IE",
        "IN",
        "IT",
        "JP",
        "KR",
        "MX",
        "MY",
        "NL",
        "PH",
        "SA",
        "SG",
        "TH",
        "TW",
        "US",
        "VN",
        "XM",
        "ZA",
    ]
)


@dataclass(frozen=True, slots=True)
class MacroSource:
    url: str
    edition: str
    frequency: Literal["quarterly", "monthly", "daily"]
    content_type: str
    terms: str


def _oecd_growth_source(group: str, areas: str, *, transaction: str = "B1GQ") -> MacroSource:
    flow = "DF_QNA_EXPENDITURE_GROWTH_" + group
    key = _OECD_KEY.format(
        transaction=transaction,
        sector="S1M" if transaction == "P3" else "S1",
        expenditure="_T" if transaction == "P3" else "_Z",
    )
    return MacroSource(
        f"{_OECD_ROOT}{flow},1.1/Q.Y.{areas}{key}",
        f"OECD.SDD.NAD:DSD_NAMAIN1@{flow}(1.1)",
        "quarterly",
        "application/vnd.sdmx.data+csv",
        OECD_TERMS,
    )


SOURCES = {
    INDUSTRIAL_PRODUCTION: MacroSource(
        INDUSTRIAL_URL, INDUSTRIAL_EDITION, "monthly", INDUSTRIAL_CONTENT_TYPE, OECD_TERMS
    ),
    RETAIL_VOLUME: MacroSource(
        RETAIL_URL, RETAIL_EDITION, "monthly", RETAIL_CONTENT_TYPE, OECD_TERMS
    ),
    GDP_G20: _oecd_growth_source("G20", _G20),
    GDP_EXTRA: _oecd_growth_source("OECD", _EXTRA),
    OECD_TRADE_VOLUME: _oecd_growth_source("G20", _G20, transaction="P6+P7"),
    OECD_HOUSEHOLD_CONSUMPTION: _oecd_growth_source("G20", _G20, transaction="P3"),
    BIS_CPI: MacroSource(
        _BIS_ROOT + "WS_LONG_CPI_csv_flat.zip",
        "BIS:WS_LONG_CPI(1.0)",
        "monthly",
        "application/zip",
        BIS_TERMS,
    ),
    MY_GDP: MacroSource(
        "https://storage.dosm.gov.my/gdp/gdp_qtr_real_sa.csv",
        "DOSM gdp_qtr_real_sa (constant 2015 prices)",
        "quarterly",
        "text/csv",
        "https://open.dosm.gov.my/data-catalogue/gdp_qtr_real_sa",
    ),
    TW_GDP: MacroSource(
        "https://ws.dgbas.gov.tw/001/Upload/461/relfile/11525/230514/na8102a3q.xml",
        "DGBAS dataset 6689 (chained 2021)",
        "quarterly",
        "application/xml",
        "https://data.gov.tw/license",
    ),
    HK_GDP: MacroSource(
        "https://www.censtatd.gov.hk/api/get.php?id=310-31007&lang=en&full_series=1",
        "C&SD Table 310-31007 (chained 2024)",
        "quarterly",
        "application/json",
        "https://data.gov.hk/en/terms-and-conditions",
    ),
    SG_GDP: MacroSource(
        "https://tablebuilder.singstat.gov.sg/api/table/tabledata/M015662",
        "SingStat M015662 (chained 2015, seasonally adjusted)",
        "quarterly",
        "application/json",
        "https://data.gov.sg/open-data-licence",
    ),
    BIS_RATE: MacroSource(
        _BIS_ROOT + "WS_CBPOL_csv_col.zip",
        "BIS:WS_CBPOL(1.0)",
        "daily",
        "application/zip",
        BIS_TERMS,
    ),
}


@dataclass(frozen=True, slots=True)
class NativeMacroRow:
    """One source-native coordinate and its explicitly reported value/status."""

    area_id: str
    measure: str
    period_start: date
    period_end: date
    value: float | None
    native_status: str
    native_definition: str


def completed_quarter(end: date) -> date:
    current_start = end.replace(month=((end.month - 1) // 3) * 3 + 1, day=1)
    return current_start - timedelta(days=1)


def _history_starts(source_id: str) -> tuple[date, ...]:
    # Both ranges are actual supported OECD requests. The original URL binds
    # the retained shorter edition; subsequent acquisitions use the longer one.
    if source_id in {GDP_G20, OECD_TRADE_VOLUME}:
        return OECD_LONG_HISTORY_START, FIRST_DAY
    if source_id == OECD_HOUSEHOLD_CONSUMPTION:
        return (OECD_LONG_HISTORY_START,)
    return (FIRST_DAY,)


def request_url(source_id: str, end: date, *, history_start: date | None = None) -> str:
    source = SOURCES[source_id]
    starts = _history_starts(source_id)
    start = starts[0] if history_start is None else history_start
    if start not in starts:
        raise ValueError("world macro request history is not supported")
    if end < FIRST_DAY:
        raise ValueError("world macro acquisition precedes its fixed history floor")
    if source_id == INDUSTRIAL_PRODUCTION:
        return industrial_request_url(end)
    if source_id == RETAIL_VOLUME:
        return retail_request_url(end)
    if source_id not in OECD_GROWTH_IDS:
        return source.url  # Complete native bulk edition, not a day-by-day request.
    completed = completed_quarter(end)
    if completed < FIRST_DAY:
        raise ValueError("world GDP acquisition has no completed quarter")
    params = {
        "startPeriod": f"{start.year}-Q1",
        "endPeriod": f"{completed.year}-Q{(completed.month - 1) // 3 + 1}",
        "dimensionAtObservation": "AllDimensions",
        "format": "csvfilewithlabels",
    }
    return source.url + "?" + urlencode(params)


def request_history_start(source_id: str, end: date, url: str) -> date:
    for start in _history_starts(source_id):
        if url == request_url(source_id, end, history_start=start):
            return start
    raise ValueError("world macro original URL differs from the fixed source request")


def _quarter(token: str) -> tuple[date, date]:
    match = re.fullmatch(r"(\d{4})-Q([1-4])", token)
    if match is None:
        raise ValueError("GDP period is not a calendar quarter")
    first = date(int(match[1]), int(match[2]) * 3 - 2, 1)
    last_month = first.month + 2
    return first, date(first.year, last_month, calendar.monthrange(first.year, last_month)[1])


def _month(token: str) -> tuple[date, date]:
    if not re.fullmatch(r"\d{4}-(?:0[1-9]|1[0-2])", token):
        raise ValueError("BIS period is not a calendar month")
    first = date.fromisoformat(token + "-01")
    return first, first.replace(day=calendar.monthrange(first.year, first.month)[1])


def _csv_rows(reader: csv.DictReader[str], required: set[str]) -> Iterator[dict[str, str]]:
    fields = reader.fieldnames or []
    if not required <= set(fields) or len(fields) != len(set(fields)):
        raise ValueError("world macro CSV dimensions differ from the registered flow")
    for row in reader:
        if None in row or None in row.values():
            raise ValueError("world macro CSV row does not match its columns")
        yield row


def _value(raw: str, status: str) -> float | None:
    if raw in {"", "NaN"} and status in {"M", "L", "O"}:
        return None
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError("world macro observation value is invalid") from exc
    if not math.isfinite(value) or status not in {"A", "P", "E", "B", "R"}:
        raise ValueError("world macro observation value/status is not supported")
    return value


def _oecd_rows(source_id: str, payload: bytes, *, history_start: date) -> Iterator[NativeMacroRow]:
    source = SOURCES[source_id]
    trade = source_id == OECD_TRADE_VOLUME
    consumption = source_id == OECD_HOUSEHOLD_CONSUMPTION
    label = (
        "OECD household consumption"
        if consumption
        else "OECD trade volume"
        if trade
        else "OECD GDP"
    )
    wanted = set((_EXTRA if source_id == GDP_EXTRA else _G20).split("+"))
    transactions = {"P3"} if consumption else {"P6", "P7"} if trade else {"B1GQ"}
    fixed = {
        "STRUCTURE": "DATAFLOW",
        "STRUCTURE_ID": source.edition,
        "ACTION": "I",
        "FREQ": "Q",
        "ADJUSTMENT": "Y",
        "SECTOR": "S1M" if consumption else "S1",
        "COUNTERPART_SECTOR": "S1",
        "INSTR_ASSET": "_Z",
        "ACTIVITY": "_Z",
        "EXPENDITURE": "_T" if consumption else "_Z",
        "UNIT_MEASURE": "PC",
        "PRICE_BASE": "L",
        "TABLE_IDENTIFIER": "T0102",
        "UNIT_MULT": "0",
        "CURRENCY": "_Z",
        "CONF_STATUS": "F",
    }
    required = set(fixed) | {
        "REF_AREA",
        "TRANSACTION",
        "TRANSFORMATION",
        "TIME_PERIOD",
        "OBS_VALUE",
        "OBS_STATUS",
    }
    reader = csv.DictReader(io.StringIO(payload.decode("utf-8-sig")), strict=True)
    for row in _csv_rows(reader, required):
        transaction = row["TRANSACTION"]
        if transaction not in transactions or any(
            row[name] != code for name, code in fixed.items()
        ):
            raise ValueError(f"{label} identity, adjustment, unit, edition or reuse status differs")
        area, transform = row["REF_AREA"], row["TRANSFORMATION"]
        if area not in wanted or transform not in {"G1", "GY"}:
            raise ValueError(f"{label} observation is outside the requested dimensions")
        first, last = _quarter(row["TIME_PERIOD"])
        if first < history_start:
            raise ValueError(f"{label} period is outside the requested history")
        status = row["OBS_STATUS"]
        if (trade or consumption) and status not in {"A", "P", "E", "M", "L", "O"}:
            raise ValueError(
                f"{label} status is not an actual/provisional, estimated or missing row"
            )
        subject = (
            "real exports of goods and services"
            if transaction == "P6"
            else "real imports of goods and services"
            if transaction == "P7"
            else "real final consumption expenditure of households and NPISH"
            if transaction == "P3"
            else "real GDP"
        )
        definition = f"OECD {subject}, chained volume, calendar and seasonally adjusted; " + (
            "period-on-period growth, not annualized"
            if transform == "G1"
            else "growth over one year"
        )
        if area == "CHN":
            definition += "; China's underlying national constant-price methodology may differ"
        elif area == "EA":
            definition += "; OECD euro-area aggregate (21-country edition)"
        value = _value(row["OBS_VALUE"], status)
        if (trade or consumption) and status == "E":
            # The original retains the estimated number, not an observed growth rate.
            value = None
            definition += "; source-estimated value excluded from observed comparison"
        yield NativeMacroRow(
            _OECD_AREAS[area],
            f"{transaction}_{transform}" if trade or consumption else transform,
            first,
            last,
            value,
            status,
            definition,
        )


def _code(label: str) -> str:
    return label.partition(":")[0].strip()


def _bis_flat_rows(
    source_id: str,
    payload: bytes,
    *,
    history_start: date = FIRST_DAY,
    history_end: date | None = None,
    native_area: str | None = None,
) -> Iterator[NativeMacroRow]:
    # BIS publishes the entire original as one compressed CSV file. Read the
    # bounded member as a stream; the receipt keeps the original ZIP bytes.
    source = SOURCES[source_id]
    expected = "WS_LONG_CPI_csv_flat.csv"
    try:
        archive = zipfile.ZipFile(io.BytesIO(payload))
    except zipfile.BadZipFile as exc:
        raise ValueError("BIS world macro response is not a ZIP") from exc
    with archive:
        members = archive.infolist()
        if (
            len(members) != 1
            or members[0].filename != expected
            or members[0].file_size > 64 * 1024 * 1024
        ):
            raise ValueError("BIS bulk original has an unexpected or oversized member")
        with (
            archive.open(members[0]) as member,
            io.TextIOWrapper(member, encoding="utf-8-sig", newline="") as text,
        ):
            required = {
                "STRUCTURE",
                "STRUCTURE_ID",
                "ACTION",
                "FREQ:Frequency",
                "REF_AREA:Reference area",
                "UNIT_MEASURE:Unit of measure",
                "TIME_PERIOD:Time period or range",
                "OBS_VALUE:Observation Value",
                "UNIT_MULT:Unit Multiplier",
                "OBS_CONF:Observation confidentiality",
                "OBS_STATUS:Observation Status",
            }
            for row in _csv_rows(csv.DictReader(text, strict=True), required):
                if (
                    row["STRUCTURE"] != "dataflow"
                    or not row["STRUCTURE_ID"].startswith(source.edition + ":")
                    or row["ACTION"] != "I"
                ):
                    raise ValueError("BIS CPI bulk dataflow identity differs")
                area = _code(row["REF_AREA:Reference area"])
                if (
                    area not in _BIS_AREAS
                    or (native_area is not None and area != native_area)
                    or _code(row["FREQ:Frequency"]) != "M"
                    or _code(row["UNIT_MEASURE:Unit of measure"]) != "771"
                ):
                    continue
                first, last = _month(row["TIME_PERIOD:Time period or range"])
                if first < history_start or (history_end is not None and last > history_end):
                    continue
                if (
                    _code(row["UNIT_MULT:Unit Multiplier"]) != "0"
                    or _code(row["OBS_CONF:Observation confidentiality"]) != "F"
                ):
                    raise ValueError("BIS CPI observation unit or reuse status differs")
                status = _code(row["OBS_STATUS:Observation Status"])
                definition = "BIS national consumer price indicator, year-on-year change, percent"
                if area == "XM":
                    definition = (
                        "BIS euro-area aggregate consumer prices, year-on-year change, percent"
                    )
                coverage = row.get("COVERAGE:Coverage", "").strip()
                if coverage:
                    definition += "; " + coverage
                yield NativeMacroRow(
                    "EA" if area == "XM" else area,
                    "771",
                    first,
                    last,
                    _value(row["OBS_VALUE:Observation Value"], status),
                    status,
                    definition,
                )


def _bis_rate_rows(
    payload: bytes,
    *,
    monthly: bool = False,
    history_start: date = _BIS_DAILY_FIRST,
    history_end: date | None = None,
    native_area: str | None = None,
) -> Iterator[NativeMacroRow]:
    try:
        archive = zipfile.ZipFile(io.BytesIO(payload))
    except zipfile.BadZipFile as exc:
        raise ValueError("BIS policy rate response is not a ZIP") from exc
    with archive:
        members = archive.infolist()
        if (
            len(members) != 1
            or members[0].filename != "WS_CBPOL_csv_col.csv"
            or members[0].file_size > 64 * 1024 * 1024
        ):
            raise ValueError("BIS policy rate original has an unexpected or oversized member")
        with (
            archive.open(members[0]) as member,
            io.TextIOWrapper(member, encoding="utf-8-sig", newline="") as text,
        ):
            reader = csv.reader(text, strict=True)
            fields = next(reader, [])
            fixed = [
                "FREQ",
                "Frequency",
                "REF_AREA",
                "Reference area",
                "TIME_FORMAT",
                "Time Format",
                "COMPILATION",
                "DECIMALS",
                "Decimals",
                "SOURCE_REF",
                "SUPP_INFO_BREAKS",
                "TITLE",
                "Series",
            ]
            if fields[: len(fixed)] != fixed or len(fields) != len(set(fields)):
                raise ValueError("BIS policy rate CSV dimensions differ")
            # The original contains both monthly and daily observations. Keep
            # only actual daily dates for the existing World projection. The
            # explicit research reader can select the separate native monthly series.
            frequency_code = "M" if monthly else "D"
            frequency_label = "Monthly" if monthly else "Daily"
            period_pattern = r"\d{4}-\d{2}" if monthly else r"\d{4}-\d{2}-\d{2}"
            floor = history_start.isoformat()[:7] if monthly else history_start.isoformat()
            periods: dict[int, tuple[date, date]] = {}
            has_period_columns = False
            for index, field in enumerate(fields[len(fixed) :], start=len(fixed)):
                if not re.fullmatch(period_pattern, field):
                    continue
                has_period_columns = True
                if field < floor:
                    continue
                if monthly:
                    first, last = _month(field)
                else:
                    first = last = date.fromisoformat(field)
                if history_end is None or last <= history_end:
                    periods[index] = first, last
            if not has_period_columns or (not monthly and not periods):
                raise ValueError(
                    f"BIS policy rate original lacks {frequency_label.lower()} observation dates"
                )
            seen: set[str] = set()
            for row in reader:
                if len(row) != len(fields):
                    raise ValueError("BIS policy rate row does not match its columns")
                frequency, area = row[0], row[2]
                if (
                    frequency != frequency_code
                    or area not in _BIS_AREAS
                    or area == "SG"
                    or (native_area is not None and area != native_area)
                ):
                    continue
                if (
                    row[1] != frequency_label
                    or row[12] != frequency_code + ":" + area
                    or "Central bank policy rates" not in row[11]
                    or frequency_label + " - End of period" not in row[11]
                    or not row[6]
                    or not row[9]
                    or area in seen
                ):
                    raise ValueError(
                        "BIS policy rate series identity or instrument definition differs"
                    )
                seen.add(area)
                definition = (
                    "BIS policy rate reference series, percent per year; "
                    f"actual {frequency_label.lower()} end-of-period value; "
                    f"source: {row[9]}; compilation: {row[6]}"
                )
                if row[10]:
                    definition += "; series breaks: " + row[10]
                for index, (first, last) in periods.items():
                    raw = row[index].strip()
                    if not raw:
                        continue  # Blank wide cells are not reported observations.
                    if raw == "NaN":
                        value, status = None, "missing (native NaN)"
                    else:
                        value, status = _value(raw, "A"), "reported (no status field in wide CSV)"
                    yield NativeMacroRow(
                        "EA" if area == "XM" else area,
                        "policy",
                        first,
                        last,
                        value,
                        status,
                        definition,
                    )


def read_bis_monthly_history(
    source_id: str,
    payload: bytes,
    *,
    area_id: str,
    start: date,
    end: date,
) -> tuple[tuple[NativeMacroRow, ...], tuple[date, ...]]:
    """Read one area's fixed original; absent periods are distinct from native null rows."""
    count = (end.year - start.year) * 12 + end.month - start.month + 1
    if (
        start.day != 1
        or end.day != calendar.monthrange(end.year, end.month)[1]
        or not 1 <= count <= 60
    ):
        raise ValueError("BIS history requires one to sixty complete calendar months")
    native_area = "XM" if area_id == "EA" else area_id
    if area_id == "XM" or native_area not in _BIS_AREAS:
        raise ValueError("unsupported BIS history area")
    if source_id == BIS_CPI:
        iterator = _bis_flat_rows(
            source_id, payload, history_start=start, history_end=end, native_area=native_area
        )
    elif source_id == BIS_RATE:
        iterator = _bis_rate_rows(
            payload, monthly=True, history_start=start, history_end=end, native_area=native_area
        )
    else:
        raise ValueError("unsupported BIS monthly history source")
    rows: dict[date, NativeMacroRow] = {}
    for row in iterator:
        if row.period_start in rows:
            raise ValueError("duplicate BIS monthly observation coordinate")
        rows[row.period_start] = row
    first_month = start.year * 12 + start.month - 1
    requested = tuple(
        date(month // 12, month % 12 + 1, 1) for month in range(first_month, first_month + count)
    )
    return (
        tuple(rows[day] for day in sorted(rows)),
        tuple(day for day in requested if day not in rows),
    )


def _require_expenditure_coverage(
    rows: dict[tuple[str, str, date], NativeMacroRow],
    *,
    completed_through: date,
    history_start: date,
    measures: frozenset[str],
    label: str,
) -> None:
    # The newest requested quarter may be unpublished. Do not accept a
    # successful-looking edition that has lost one or more older quarters.
    if max(row.period_end for row in rows.values()) < completed_quarter(completed_through):
        raise ValueError(f"{label} edition lacks the preceding requested quarter")
    latest = max(day for _, _, day in rows)
    first_seen: dict[str, date] = {}
    for area, _, day in rows:
        first_seen[area] = min(first_seen.get(area, day), day)
    period = history_start
    while period <= latest:
        coords = {(area, measure) for area, measure, day in rows if day == period}
        if period < latest:
            expected = {
                (area, measure)
                for area, first in first_seen.items()
                if first <= period
                for measure in measures
            }
            if coords != expected:
                raise ValueError(f"{label} edition has incomplete earlier quarterly history")
        actual = {
            (area, measure)
            for (area, measure, day), row in rows.items()
            if day == period and row.value is not None
        }
        covered = {
            area
            for area in _EXPENDITURE_PILOT_AREAS
            if {(area, measure) for measure in measures} <= actual
        }
        if len(covered) < 4:
            raise ValueError(f"{label} edition lacks four comparable core economies")
        month = period.month + 3
        period = date(period.year + int(month > 12), (month - 1) % 12 + 1, 1)


def read_macro_rows(
    source_id: str,
    payload: bytes,
    *,
    completed_through: date,
    history_start: date = FIRST_DAY,
    received_at: datetime | None = None,
) -> tuple[NativeMacroRow, ...]:
    if source_id not in SOURCES:
        raise ValueError("unknown world macro source")
    if source_id == INDUSTRIAL_PRODUCTION:
        raise ValueError("production levels use their native document reader")
    if source_id == RETAIL_VOLUME:
        raise ValueError("retail volume levels use their native document reader")
    if (
        not payload
        or completed_through < FIRST_DAY
        or history_start not in _history_starts(source_id)
    ):
        raise ValueError("world macro source has no requested edition")
    bulk_received_through = None
    if received_at is not None and (
        source_id in NATIONAL_GDP_IDS or source_id in (BIS_CPI, BIS_RATE)
    ):
        # A complete bulk request is independent of the requested historical
        # range. A current receipt must not hide periods already completed
        # when it was actually received. Unbound historical reads stay valid.
        if received_at.utcoffset() is None:
            raise ValueError("world current bulk requires an actual aware receipt")
        received_day = received_at.astimezone(JST).date()
        bulk_received_through = (
            completed_quarter(received_day)
            if SOURCES[source_id].frequency == "quarterly"
            else received_day
        )
        if completed_through > bulk_received_through:
            raise ValueError("world current bulk cutoff follows its actual receipt")
    if source_id in OECD_GROWTH_IDS:
        iterator = _oecd_rows(source_id, payload, history_start=history_start)
    elif source_id in NATIONAL_GDP_IDS:
        area = {MY_GDP: "MY", TW_GDP: "TW", HK_GDP: "HK", SG_GDP: "SG"}[source_id]
        iterator = (
            NativeMacroRow(
                area,
                row.measure,
                row.period_start,
                _quarter(f"{row.period_start.year}-Q{(row.period_start.month - 1) // 3 + 1}")[1],
                row.value,
                row.status,
                row.definition,
            )
            for row in national_gdp_rows(source_id, payload)
        )
    elif source_id == BIS_RATE:
        iterator = _bis_rate_rows(payload)
    else:
        iterator = _bis_flat_rows(source_id, payload)
    rows: dict[tuple[str, str, date], NativeMacroRow] = {}
    for row in iterator:
        if row.period_end > completed_through:
            # A complete BIS file can include a still-open month; never turn it
            # into an observation on a completed period. OECD was range filtered.
            if source_id in OECD_GROWTH_IDS:
                label = (
                    "OECD household consumption"
                    if source_id == OECD_HOUSEHOLD_CONSUMPTION
                    else "OECD trade volume"
                    if source_id == OECD_TRADE_VOLUME
                    else "OECD GDP"
                )
                raise ValueError(f"{label} returned an unrequested future quarter")
            if bulk_received_through is not None and row.period_end <= bulk_received_through:
                raise ValueError("world current bulk cutoff would discard completed observations")
            continue
        key = (row.area_id, row.measure, row.period_start)
        if key in rows:
            raise ValueError("duplicate world macro observation coordinate")
        rows[key] = row
    if not rows:
        raise ValueError("world macro edition contains no selected observations")
    if source_id in OECD_GDP_IDS:
        areas = (_G20 if source_id == GDP_G20 else _EXTRA).split("+")
        expected = {(_OECD_AREAS[area], metric) for area in areas for metric in ("G1", "GY")}
        if {(area, metric) for area, metric, _ in rows} != expected:
            raise ValueError("OECD GDP edition lacks a requested series")
        # The newest requested quarter can legitimately be only partly published.
        # Earlier requested quarters are the complete history, not a silently
        # truncated successful response. Explicit missing rows still count.
        required_through = completed_quarter(completed_through)
        period = history_start
        while period <= required_through:
            if {(area, metric) for area, metric, day in rows if day == period} != expected:
                raise ValueError("OECD GDP edition has incomplete earlier quarterly history")
            month = period.month + 3
            period = date(period.year + int(month > 12), (month - 1) % 12 + 1, 1)
    if source_id in {OECD_TRADE_VOLUME, OECD_HOUSEHOLD_CONSUMPTION}:
        trade = source_id == OECD_TRADE_VOLUME
        _require_expenditure_coverage(
            rows,
            completed_through=completed_through,
            history_start=history_start,
            measures=_TRADE_MEASURES if trade else _CONSUMPTION_MEASURES,
            label="OECD trade volume" if trade else "OECD household consumption",
        )
    if source_id in NATIONAL_GDP_IDS:
        measures = {row.measure for row in rows.values()}
        expected_measures = {"level"} if source_id == SG_GDP else {"level", "G1"}
        if not expected_measures <= measures:
            raise ValueError(
                "national GDP source lacks its required real level or nonannual growth series"
            )
        # The newest requested quarter may not yet be published, but earlier
        # quarter coordinates must survive a full native dataset response.
        # Explicit null observations count; absence is not a valid replacement.
        period = FIRST_DAY
        while period <= completed_quarter(completed_through):
            if not expected_measures <= {measure for _, measure, day in rows if day == period}:
                raise ValueError("national GDP edition has incomplete earlier quarterly history")
            month = period.month + 3
            period = date(period.year + int(month > 12), (month - 1) % 12 + 1, 1)
        if any(
            row.measure == "level" and row.value is not None and row.value <= 0
            for row in rows.values()
        ):
            raise ValueError("national GDP source level must be positive")
    return tuple(rows[key] for key in sorted(rows))
