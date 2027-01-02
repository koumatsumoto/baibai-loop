"""Bounded official OECD industrial and manufacturing volume-index originals."""

from __future__ import annotations

import calendar
import csv
import io
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Literal
from urllib.parse import urlencode

from baibai_engine.data_collection.receipts.native_sources.documents import SourceDocument
from baibai_engine.primitives.time import JST

SOURCE_ID = "world_oecd_industrial_production"
EDITION = "OECD.SDD.STES:DSD_STES@DF_INDSERV(4.3)"
CONTENT_TYPE = "application/vnd.sdmx.data+csv"
TERMS_URL = "https://www.oecd.org/en/about/terms-conditions.html"
# EA20 is this source's explicit 20-member aggregate, not QNA's EA21.
_AREAS = {
    "AUS": "AU",
    "BRA": "BR",
    "CAN": "CA",
    "CHN": "CN",
    "DEU": "DE",
    "FRA": "FR",
    "GBR": "GB",
    "IDN": "ID",
    "IND": "IN",
    "ITA": "IT",
    "JPN": "JP",
    "KOR": "KR",
    "MEX": "MX",
    "USA": "US",
    "ZAF": "ZA",
    "EA20": "EA",
    "CHE": "CH",
    "IRL": "IE",
    "NLD": "NL",
}
SOURCE_URL = (
    "https://sdmx.oecd.org/public/rest/data/OECD.SDD.STES,DSD_STES@DF_INDSERV,4.3/"
    + "+".join(_AREAS)
    + ".M.PRVM.IX.BTE+C.Y._Z._Z.N"
)
type Activity = Literal["BTE", "C"]


@dataclass(frozen=True, slots=True)
class ProductionLevel:
    source_area: str
    area_id: str
    activity: Activity
    period_start: date
    period_end: date
    level: Decimal | None
    status: str


def requested_window(as_of: date) -> tuple[date, date]:
    """Only completed calendar months, at most the most recent 24."""
    end = as_of.replace(day=1) - timedelta(days=1)
    year, month = divmod(end.year * 12 + end.month - 1 - 23, 12)
    return date(year, month + 1, 1), end


def request_url(as_of: date) -> str:
    start, end = requested_window(as_of)
    return (
        SOURCE_URL
        + "?"
        + urlencode(
            {
                "startPeriod": start.isoformat()[:7],
                "endPeriod": end.isoformat()[:7],
                "dimensionAtObservation": "AllDimensions",
                "format": "csvfilewithlabels",
            }
        )
    )


_FIXED = {
    "STRUCTURE": "DATAFLOW",
    "STRUCTURE_ID": EDITION,
    "ACTION": "I",
    "FREQ": "M",
    "MEASURE": "PRVM",
    "UNIT_MEASURE": "IX",
    "ADJUSTMENT": "Y",
    "TRANSFORMATION": "_Z",
    "TIME_HORIZ": "_Z",
    "METHODOLOGY": "N",
    "UNIT_MULT": "0",
    "BASE_PER": "2015",
}


def _level(raw: str, status: str) -> Decimal | None:
    if raw in {"", "NaN"} and status in {"M", "L", "O"}:
        return None
    try:
        level = Decimal(raw)
    except InvalidOperation as exc:
        raise ValueError("OECD production index is not a reported number") from exc
    if not level.is_finite() or level <= 0 or status not in {"A", "P"}:
        raise ValueError("OECD production index level or observation status is unsupported")
    return level


def read_levels(payload: bytes, *, start: date, end: date) -> tuple[ProductionLevel, ...]:
    """Check source dimensions and unique raw coordinates; absent periods stay absent."""
    reader = csv.DictReader(io.StringIO(payload.decode("utf-8-sig")))
    fields = reader.fieldnames or []
    required = set(_FIXED) | {"REF_AREA", "ACTIVITY", "TIME_PERIOD", "OBS_VALUE", "OBS_STATUS"}
    if not required <= set(fields) or len(fields) != len(set(fields)):
        raise ValueError("OECD production CSV differs from the registered dimensions")
    levels: dict[tuple[str, Activity, date], ProductionLevel] = {}
    for row in reader:
        if (
            None in row
            or None in row.values()
            or any(row.get(key) != value for key, value in _FIXED.items())
            # This public flow currently lacks CONF_STATUS. Never invent F.
            or ("CONF_STATUS" in fields and row.get("CONF_STATUS") != "F")
        ):
            raise ValueError("OECD production CSV has unexpected row dimensions")
        if row["REF_AREA"] not in _AREAS or row["ACTIVITY"] not in ("BTE", "C"):
            raise ValueError("OECD production CSV contains unrequested area or activity")
        activity: Activity = "BTE" if row["ACTIVITY"] == "BTE" else "C"
        if not re.fullmatch(r"\d{4}-(?:0[1-9]|1[0-2])", row["TIME_PERIOD"]):
            raise ValueError("OECD production period must be a calendar month")
        first = date.fromisoformat(row["TIME_PERIOD"] + "-01")
        last = first.replace(day=calendar.monthrange(first.year, first.month)[1])
        if first < start or last > end:
            raise ValueError("OECD production returned an unrequested period")
        coordinate = (row["REF_AREA"], activity, first)
        if coordinate in levels:
            raise ValueError("duplicate OECD production coordinate")
        levels[coordinate] = ProductionLevel(
            source_area=row["REF_AREA"],
            area_id=_AREAS[row["REF_AREA"]],
            activity=activity,
            period_start=first,
            period_end=last,
            level=_level(row["OBS_VALUE"], row["OBS_STATUS"]),
            status=row["OBS_STATUS"],
        )
    if not levels:
        raise ValueError("OECD production edition contains no selected observations")
    return tuple(levels[key] for key in sorted(levels))


def accepted_document(
    payload: bytes, *, url: str, received_at: datetime, as_of: date
) -> SourceDocument:
    start, end = requested_window(as_of)
    if url != request_url(as_of):
        raise ValueError("OECD production original URL differs from the bounded request")
    if received_at.utcoffset() is None or received_at.astimezone(JST).date() < as_of:
        raise ValueError("OECD production receipt time precedes the requested cutoff")
    rows = read_levels(payload, start=start, end=end)
    return SourceDocument(
        source_id=SOURCE_ID,
        request_key="current",
        source_url=url,
        content_type=CONTENT_TYPE,
        fetched_at=received_at,
        payload=payload,
        metadata={
            "edition": EDITION,
            "terms_url": TERMS_URL,
            "query_start": start.isoformat(),
            "completed_through": end.isoformat(),
            "first_period": min(row.period_start for row in rows).isoformat(),
            "last_period": max(row.period_end for row in rows).isoformat(),
            "point_in_time_guaranteed": False,
        },
    )


def document_levels(document: SourceDocument) -> tuple[date, tuple[ProductionLevel, ...]]:
    try:
        start_value, end_value = (
            document.metadata["query_start"],
            document.metadata["completed_through"],
        )
        if not isinstance(start_value, str) or not isinstance(end_value, str):
            raise ValueError("invalid requested dates")
        start, end = date.fromisoformat(start_value), date.fromisoformat(end_value)
    except (KeyError, ValueError) as exc:
        raise ValueError("OECD production receipt lacks its requested month window") from exc
    as_of = end + timedelta(days=1)
    if (
        document.source_id != SOURCE_ID
        or document.request_key != "current"
        or document.content_type != CONTENT_TYPE
        or document.metadata.get("edition") != EDITION
        or (start, end) != requested_window(as_of)
        or document.source_url != request_url(as_of)
        or document.fetched_at.utcoffset() is None
        or document.fetched_at.astimezone(JST).date() < as_of
    ):
        raise ValueError("OECD production receipt differs from the fixed source edition")
    rows = read_levels(document.payload, start=start, end=end)
    if (
        document.metadata.get("first_period") != min(row.period_start for row in rows).isoformat()
        or document.metadata.get("last_period") != max(row.period_end for row in rows).isoformat()
    ):
        raise ValueError("OECD production receipt differs from observed raw periods")
    return start, rows
