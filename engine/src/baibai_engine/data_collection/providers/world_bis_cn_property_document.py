"""BIS selected China residential price original, scoped to existing dwellings in 70 cities."""

from __future__ import annotations

import calendar
import csv
import io
import re
import zipfile
from dataclasses import dataclass
from datetime import UTC, date
from decimal import Decimal
from typing import Literal

from baibai_engine.data_collection.receipts.native_sources.documents import SourceDocument

SOURCE_ID = "world_bis_cn_property_prices"
SOURCE_URL = "https://data.bis.org/static/bulk/WS_SPP_csv_flat.zip"
SERIES_ID = "BIS:WS_SPP(1.0):CN"
TERMS_URL = "https://data.bis.org/help/legal"
METHOD_URL = "https://www.bis.org/pages/statistics/pp-documentation.pdf"
CONTENT_TYPE = "application/zip"
MAX_BYTES = 1_000_000
_FIRST_PERIOD = date(2016, 1, 1)
_REQUEST_KEY = "current"
_EDITION = "BIS:WS_SPP(1.0): Selected residential property prices"
_FIELDS = (
    "STRUCTURE",
    "STRUCTURE_ID",
    "ACTION",
    "FREQ:Frequency",
    "REF_AREA:Reference area",
    "VALUE:Value",
    "UNIT_MEASURE:Unit of measure",
    "TIME_PERIOD:Time period or range",
    "OBS_VALUE:Observation Value",
    "UNIT_MULT:Unit Multiplier",
    "BREAKS:Breaks",
    "COVERAGE:Coverage",
    "TITLE_TS:Title (tseries level)",
    "OBS_STATUS:Observation Status",
    "OBS_CONF:Observation confidentiality",
    "OBS_PRE_BREAK:Pre-Break Observation",
)
Measure = Literal["nominal_index", "real_index", "nominal_yoy", "real_yoy"]
_MEASURES: dict[tuple[str, str], Measure] = {
    ("N: Nominal", "628: Index, 2010 = 100"): "nominal_index",
    ("R: Real", "628: Index, 2010 = 100"): "real_index",
    ("N: Nominal", "771: Year-on-year changes, in per cent"): "nominal_yoy",
    ("R: Real", "771: Year-on-year changes, in per cent"): "real_yoy",
}


@dataclass(frozen=True, slots=True)
class ChinaPriceRow:
    period_start: date
    period_end: date
    measure: Measure
    value: Decimal
    comparison_eligible: bool


def _quarter(token: str) -> tuple[date, date]:
    match = re.fullmatch(r"(\d{4})-Q([1-4])", token)
    if match is None:
        raise ValueError("BIS property period is not a calendar quarter")
    year, last = int(match[1]), int(match[2]) * 3
    return date(year, last - 2, 1), date(year, last, calendar.monthrange(year, last)[1])


def read_price_rows(body: bytes, *, completed_through: date) -> tuple[ChinaPriceRow, ...]:
    if not body or len(body) > MAX_BYTES:
        raise ValueError("BIS property original is empty or oversized")
    try:
        with zipfile.ZipFile(io.BytesIO(body)) as archive:
            members = archive.infolist()
            if (
                len(members) != 1
                or members[0].filename != "WS_SPP_csv_flat.csv"
                or members[0].file_size > 16 * 1024 * 1024
            ):
                raise ValueError("BIS property ZIP has an unexpected or oversized member")
            with (
                archive.open(members[0]) as member,
                io.TextIOWrapper(member, encoding="utf-8-sig", newline="") as text,
            ):
                reader = csv.reader(text, strict=True)
                if tuple(next(reader, [])) != _FIELDS:
                    raise ValueError("BIS property flat original columns differ")
                found: dict[tuple[date, Measure], ChinaPriceRow] = {}
                for raw in reader:
                    if len(raw) != len(_FIELDS) or tuple(raw[:3]) != ("dataflow", _EDITION, "I"):
                        raise ValueError("BIS property original dimensions differ")
                    if raw[4] != "CN: China" or raw[3] != "Q: Quarterly":
                        continue
                    first, last = _quarter(raw[7])
                    if first < _FIRST_PERIOD or last > completed_through:
                        continue
                    measure = _MEASURES.get((raw[5], raw[6]))
                    if (
                        measure is None
                        or raw[9] != "0: Units"
                        or raw[13:15] != ["A: Normal value", "F: Free"]
                    ):
                        raise ValueError("BIS China selected price unit, status or reuse differs")
                    # The current native series has no additional break markers; the
                    # separate BIS method document identifies the 2016 scope break.
                    if raw[10] or raw[15]:
                        raise ValueError("BIS China price scope has a new reported break")
                    if not re.fullmatch(r"[+-]?[0-9]+(?:\.[0-9]+)?", raw[8]):
                        raise ValueError("BIS China price value is not numeric")
                    value = Decimal(raw[8])
                    if (measure.endswith("index") and value <= 0) or (
                        measure.endswith("yoy") and value < -100
                    ):
                        raise ValueError("BIS China price observation is outside its native unit")
                    key = (first, measure)
                    if key in found:
                        raise ValueError("duplicate BIS China price coordinate")
                    # Preserve official transition-year YoY, but its prior-year
                    # selected scope was newly built residential property, not existing.
                    comparable = not (measure.endswith("yoy") and first.year == 2016)
                    found[key] = ChinaPriceRow(first, last, measure, value, comparable)
    except (zipfile.BadZipFile, csv.Error) as exc:
        raise ValueError("invalid BIS selected property original") from exc
    if {measure for _, measure in found} != set(_MEASURES.values()):
        raise ValueError("BIS China selected price original lacks its scoped measures")
    return tuple(found[key] for key in sorted(found))


def document_metadata(rows: tuple[ChinaPriceRow, ...]) -> dict[str, object]:
    return {
        "edition": _EDITION,
        "period_start": _FIRST_PERIOD.isoformat(),
        "period_end": max(row.period_end for row in rows).isoformat(),
        "coverage": (
            "China existing residential buildings in 70 cities from 2016Q1; "
            "prior selected scope was newly constructed residential buildings"
        ),
        "method_url": METHOD_URL,
        "terms_url": TERMS_URL,
        "point_in_time_guaranteed": False,
    }


def read_price_document(document: SourceDocument) -> tuple[ChinaPriceRow, ...]:
    if (
        document.source_id != SOURCE_ID
        or document.request_key != _REQUEST_KEY
        or document.source_url != SOURCE_URL
        or document.content_type != CONTENT_TYPE
        or document.fetched_at.utcoffset() is None
    ):
        raise ValueError("BIS China property receipt identity differs")
    end = document.metadata.get("period_end")
    if not isinstance(end, str):
        raise ValueError("BIS China property receipt period missing")
    completed = date.fromisoformat(end)
    if completed > document.fetched_at.astimezone(UTC).date():
        raise ValueError("BIS China property period follows receipt")
    # Current bulk retains all completed periods; metadata cannot hide newer observations.
    rows = read_price_rows(
        document.payload, completed_through=document.fetched_at.astimezone(UTC).date()
    )
    if document.metadata != document_metadata(rows):
        raise ValueError("BIS China property metadata differs from original scope")
    return rows
