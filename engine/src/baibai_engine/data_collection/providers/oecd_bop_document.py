"""Exact quarterly OECD BPM6 financial-transaction observations, before L2 orientation."""

from __future__ import annotations

import csv
import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from io import StringIO
from urllib.parse import urlencode

from baibai_engine.data_collection.receipts.native_sources.documents import SourceDocument

SOURCE_ID = "world_oecd_bop"
FLOW_ID = "OECD.SDD.TPS:DSD_BOP@DF_BOP(1.1)"
_DATAFLOW_URL = "https://sdmx.oecd.org/public/rest/data/OECD.SDD.TPS,DSD_BOP@DF_BOP,1.1/"
_PRIOR_AREA_KEY = "JPN+USA+CHN+IND+IDN+EA"
_AREA_KEY = _PRIOR_AREA_KEY + "+GBR+KOR+AUS+CAN"
_TRANSACTION_KEY = ".WXD.FA_D_F+FA_P_F+FA_O_F.A+L+N.T.Q.USD_EXC.N"
PRIOR_SOURCE_URL = _DATAFLOW_URL + _PRIOR_AREA_KEY + _TRANSACTION_KEY
SOURCE_URL = _DATAFLOW_URL + _AREA_KEY + _TRANSACTION_KEY
REQUEST_KEY = "current"
CONTENT_TYPE = "application/vnd.sdmx.data+csv"
_PRIOR_AREAS = frozenset(_PRIOR_AREA_KEY.split("+"))
AREAS = frozenset(_AREA_KEY.split("+"))
MEASURES = frozenset({"FA_D_F", "FA_P_F", "FA_O_F"})
ENTRIES = frozenset({"A", "L", "N"})
ACTUAL_STATUS = frozenset({"A", "P", "E"})
_REQUIRED = frozenset(
    {
        "STRUCTURE",
        "STRUCTURE_ID",
        "ACTION",
        "REF_AREA",
        "COUNTERPART_AREA",
        "MEASURE",
        "ACCOUNTING_ENTRY",
        "FS_ENTRY",
        "FREQ",
        "UNIT_MEASURE",
        "ADJUSTMENT",
        "TIME_PERIOD",
        "OBS_VALUE",
        "OBS_STATUS",
        "UNIT_MULT",
        "CURRENCY",
        "DECIMALS",
    }
)


def quarter_index(period: str) -> int:
    match = re.fullmatch(r"([0-9]{4})-Q([1-4])", period)
    if match is None or int(match[1]) == 0:
        raise ValueError("OECD BOP requires a calendar quarter")
    return int(match[1]) * 4 + int(match[2]) - 1


def _period(index: int) -> str:
    year, quarter = divmod(index, 4)
    return f"{year:04d}-Q{quarter + 1}"


def query_periods(end: date) -> tuple[str, str]:
    # Five years of completed quarters, not a request for historical vintages.
    last = end.year * 4 + (end.month - 1) // 3 - 1
    return _period(last - 19), _period(last)


def query_params(first: str, last: str) -> dict[str, str]:
    span = quarter_index(last) - quarter_index(first)
    if not 0 <= span <= 19:
        raise ValueError("OECD BOP request must cover at most twenty quarters")
    return {
        "startPeriod": first,
        "endPeriod": last,
        "dimensionAtObservation": "AllDimensions",
        "format": "csvfilewithlabels",
    }


def document_url(first: str, last: str) -> str:
    return SOURCE_URL + "?" + urlencode(query_params(first, last))


@dataclass(frozen=True, slots=True)
class ReportedBopRow:
    area: str
    quarter: str
    measure: str
    entry: str
    value: Decimal | None
    status: str
    multiplier: int
    decimals: int


def _number(raw: str) -> Decimal | None:
    if not raw.strip():
        return None
    try:
        value = Decimal(raw)
    except InvalidOperation as error:
        raise ValueError("invalid OECD BOP observation amount") from error
    if not value.is_finite():
        raise ValueError("invalid OECD BOP observation amount")
    return value


def read_reported_bop_rows(
    payload: bytes, *, first: str, last: str, areas: frozenset[str] = AREAS
) -> tuple[ReportedBopRow, ...]:
    """Do not fill absent rows or confuse financial stocks with transactions."""
    query_params(first, last)
    reader = csv.DictReader(StringIO(payload.decode("utf-8-sig"), newline=""), strict=True)
    rows = []
    seen: set[tuple[str, str, str, str]] = set()
    try:
        headers = reader.fieldnames
        if headers is None or len(headers) != len(set(headers)) or not set(headers) >= _REQUIRED:
            raise ValueError("invalid OECD BOP CSV structure")
        for row in reader:
            if None in row or any(row.get(key) is None for key in _REQUIRED):
                raise ValueError("incomplete OECD BOP CSV row")
            area, period, measure, entry = (
                row["REF_AREA"],
                row["TIME_PERIOD"],
                row["MEASURE"],
                row["ACCOUNTING_ENTRY"],
            )
            identity = area, period, measure, entry
            if (
                row["STRUCTURE"] != "DATAFLOW"
                or row["STRUCTURE_ID"] != FLOW_ID
                or row["ACTION"] != "I"
                or area not in areas
                or row["COUNTERPART_AREA"] != "WXD"
                or measure not in MEASURES
                or entry not in ENTRIES
                or row["FS_ENTRY"] != "T"
                or row["FREQ"] != "Q"
                or row["UNIT_MEASURE"] != "USD_EXC"
                or row["ADJUSTMENT"] != "N"
                or row["CURRENCY"] != "_Z"
                or row["UNIT_MULT"] != "6"
                or not quarter_index(first) <= quarter_index(period) <= quarter_index(last)
                or identity in seen
            ):
                raise ValueError("OECD BOP observation differs from requested transaction scope")
            decimals = int(row["DECIMALS"])
            if not 0 <= decimals <= 15 or not row["OBS_STATUS"]:
                raise ValueError("invalid OECD BOP observation attributes")
            value = _number(row["OBS_VALUE"])
            seen.add(identity)
            rows.append(
                ReportedBopRow(area, period, measure, entry, value, row["OBS_STATUS"], 6, decimals)
            )
    except csv.Error as error:
        raise ValueError("invalid OECD BOP CSV rows") from error
    if not rows:
        raise ValueError("OECD BOP returned no transaction observations")
    return tuple(rows)


def read_bop_document(document: SourceDocument) -> tuple[ReportedBopRow, ...]:
    first, last = document.metadata.get("period_start"), document.metadata.get("period_end")
    if (
        document.source_id != SOURCE_ID
        or document.request_key != REQUEST_KEY
        or document.content_type != CONTENT_TYPE
        or document.metadata.get("edition") != FLOW_ID
        or not isinstance(first, str)
        or not isinstance(last, str)
        or document.fetched_at.utcoffset() is None
    ):
        raise ValueError("retained OECD BOP document identity differs")
    query = "?" + urlencode(query_params(first, last))
    if document.source_url == SOURCE_URL + query:
        areas = AREAS
    elif quarter_index(last) - quarter_index(first) <= 3 and (
        document.source_url == PRIOR_SOURCE_URL + query
    ):
        # The earlier six-area original remains evidence under its own exact URL
        # and original four-quarter bound; it is not an acquisition fallback.
        areas = _PRIOR_AREAS
    else:
        raise ValueError("retained OECD BOP document identity differs")
    received = document.fetched_at.date()
    if quarter_index(last) >= received.year * 4 + (received.month - 1) // 3:
        raise ValueError("retained OECD BOP request extends beyond completed quarters")
    return read_reported_bop_rows(document.payload, first=first, last=last, areas=areas)
