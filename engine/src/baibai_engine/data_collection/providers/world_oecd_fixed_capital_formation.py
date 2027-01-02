"""A fixed research-only OECD G20 real gross fixed capital formation slice."""

from __future__ import annotations

import calendar
import csv
import io
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import Literal

from baibai_engine.data_collection.catalog import SourceDefinition
from baibai_engine.data_collection.provider_contracts import ProviderSpec
from baibai_engine.data_collection.receipts.native_sources.documents import SourceDocument
from baibai_engine.data_collection.transport.context import (
    FetchContext,
    HttpSession,
    IndicatorsProviderError,
    fetch_bytes,
)

SOURCE_ID = "world_oecd_fixed_capital_formation"
SERIES_ID = "P51G:G1+GY:DEU+EA+IDN+IND+JPN+USA:2017Q1-2026Q3"
SOURCE_URL = (
    "https://sdmx.oecd.org/public/rest/data/"
    "OECD.SDD.NAD,DSD_NAMAIN1@DF_QNA_EXPENDITURE_GROWTH_G20,1.1/"
    "Q.Y.DEU+EA+IDN+IND+JPN+USA.S1.S1.P51G._Z._T._Z.PC.L.G1+GY.T0102"
    "?startPeriod=2017-Q1&endPeriod=2026-Q3"
    "&dimensionAtObservation=AllDimensions&format=csvfilewithlabels"
)
CONTENT_TYPE = "application/vnd.sdmx.data+csv"
EDITION = "OECD.SDD.NAD:DSD_NAMAIN1@DF_QNA_EXPENDITURE_GROWTH_G20(1.1)"
TERMS_URL = "https://www.oecd.org/en/about/terms-conditions.html"
DEFINITION_URL = "https://www.oecd.org/en/data/indicators/investment-gfcf.html"
REQUEST_KEY = "current"
MAX_BYTES = 512 * 1024
_FIRST = date(2017, 1, 1)
_LAST = date(2026, 9, 30)
_AREAS = {"DEU": "DE", "EA": "EA", "IDN": "ID", "IND": "IN", "JPN": "JP", "USA": "US"}
_PERIODS = {
    f"{year}-Q{quarter}": (
        date(year, quarter * 3 - 2, 1),
        date(year, quarter * 3, calendar.monthrange(year, quarter * 3)[1]),
    )
    for year in range(2017, 2027)
    for quarter in range(1, 5)
    if year < 2026 or quarter <= 3
}
_TRANSFORMATIONS = frozenset(("G1", "GY"))
_EXPECTED = frozenset(
    (area, period, transformation)
    for area in _AREAS
    for period in _PERIODS
    for transformation in _TRANSFORMATIONS
)
_FIXED = {
    "STRUCTURE": "DATAFLOW",
    "STRUCTURE_ID": EDITION,
    "ACTION": "I",
    "FREQ": "Q",
    "ADJUSTMENT": "Y",
    "SECTOR": "S1",
    "COUNTERPART_SECTOR": "S1",
    "TRANSACTION": "P51G",
    "INSTR_ASSET": "_Z",
    "ACTIVITY": "_T",
    "EXPENDITURE": "_Z",
    "UNIT_MEASURE": "PC",
    "PRICE_BASE": "L",
    "TABLE_IDENTIFIER": "T0102",
    "UNIT_MULT": "0",
    "CURRENCY": "_Z",
    "CONF_STATUS": "F",
}
_REQUIRED = set(_FIXED) | {
    "REF_AREA",
    "TIME_PERIOD",
    "TRANSFORMATION",
    "OBS_VALUE",
    "OBS_STATUS",
    "DECIMALS",
}
ValueStatus = Literal["observed", "provisional", "estimated", "missing", "unknown_status"]


@dataclass(frozen=True, slots=True)
class FixedCapitalFormationRow:
    source_area: str
    area_id: str
    reporting_quarter: str
    period_start: date
    period_end: date
    transformation: str
    native_value: str
    native_status: str
    native_decimal: int
    confidentiality: str
    value: Decimal | None
    value_status: ValueStatus


def _observation(raw: str, status: str) -> tuple[Decimal | None, ValueStatus]:
    if raw in {"", "NaN"}:
        if status in {"A", "P"}:
            raise ValueError("OECD P51G actual/provisional row lacks a value")
        return None, "missing"
    try:
        value = Decimal(raw)
    except InvalidOperation as exc:
        raise ValueError("OECD P51G observation is not numeric") from exc
    if not value.is_finite():
        raise ValueError("OECD P51G observation is not finite")
    if status == "A":
        return value, "observed"
    if status == "P":
        return value, "provisional"
    # Keep the raw reported number and flag, but never promote a source estimate,
    # missing/withdrawn or unrecognised status into a usable observed comparison.
    if status == "E":
        return None, "estimated"
    if status in {"M", "L", "O"}:
        return None, "missing"
    return None, "unknown_status"


def read_fixed_capital_rows(body: bytes, *, url: str) -> tuple[FixedCapitalFormationRow, ...]:
    if url != SOURCE_URL or not 0 < len(body) <= MAX_BYTES:
        raise ValueError("OECD P51G original request scope or body size differs")
    rows: dict[tuple[str, str, str], FixedCapitalFormationRow] = {}
    try:
        reader = csv.DictReader(io.StringIO(body.decode("utf-8-sig")), strict=True)
        fields = reader.fieldnames or []
        if not _REQUIRED.issubset(fields) or len(fields) != len(set(fields)):
            raise ValueError("OECD P51G original columns differ")
        for raw in reader:
            if (
                None in raw
                or None in raw.values()
                or any(raw[name] != value for name, value in _FIXED.items())
            ):
                raise ValueError("OECD P51G original dimensions or reuse status differ")
            area, period, transform = raw["REF_AREA"], raw["TIME_PERIOD"], raw["TRANSFORMATION"]
            coordinate = (area, period, transform)
            if coordinate not in _EXPECTED or coordinate in rows:
                raise ValueError("OECD P51G unexpected or duplicate coordinate")
            if not raw["DECIMALS"].isascii() or not raw["DECIMALS"].isdigit():
                raise ValueError("OECD P51G invalid native decimal metadata")
            value, value_status = _observation(raw["OBS_VALUE"], raw["OBS_STATUS"])
            first, last = _PERIODS[period]
            rows[coordinate] = FixedCapitalFormationRow(
                area,
                _AREAS[area],
                period,
                first,
                last,
                transform,
                raw["OBS_VALUE"],
                raw["OBS_STATUS"],
                int(raw["DECIMALS"]),
                raw["CONF_STATUS"],
                value,
                value_status,
            )
    except (UnicodeDecodeError, csv.Error) as exc:
        raise ValueError("invalid OECD P51G CSV") from exc
    if rows.keys() != _EXPECTED:
        raise ValueError("OECD P51G original coverage differs")
    return tuple(rows[key] for key in sorted(rows))


def _document_metadata() -> dict[str, object]:
    return {
        "edition": EDITION,
        "requested_first_period": _FIRST.isoformat(),
        "requested_last_period": _LAST.isoformat(),
        "unit": "percent",
        "definition": (
            "Gross fixed capital formation (P51G), total economy, all activities, "
            "chained volume, calendar and seasonally adjusted; acquisition less disposal of "
            "produced fixed assets, not financial transactions, orders, or company capex"
        ),
        "transformations": {"G1": "quarter on quarter, not annualized", "GY": "year on year"},
        "euro_area": "EA (21-member QNA edition)",
        "confidentiality": "F (free for publication)",
        "terms_url": TERMS_URL,
        "definition_url": DEFINITION_URL,
        "point_in_time_guaranteed": False,
    }


def _validate_receipt_clock(received_at: datetime) -> None:
    if received_at.utcoffset() is None or received_at.astimezone(UTC).date() <= _LAST:
        raise ValueError("OECD P51G receipt must be aware and after the last reporting period")


def accepted_document(body: bytes, *, received_at: datetime) -> SourceDocument:
    read_fixed_capital_rows(body, url=SOURCE_URL)
    _validate_receipt_clock(received_at)
    return SourceDocument(
        source_id=SOURCE_ID,
        request_key=REQUEST_KEY,
        source_url=SOURCE_URL,
        content_type=CONTENT_TYPE,
        fetched_at=received_at,
        payload=body,
        metadata=_document_metadata(),
    )


def read_fixed_capital_document(document: SourceDocument) -> tuple[FixedCapitalFormationRow, ...]:
    if (
        document.source_id != SOURCE_ID
        or document.request_key != REQUEST_KEY
        or document.content_type != CONTENT_TYPE
    ):
        raise ValueError("OECD P51G receipt identity differs")
    _validate_receipt_clock(document.fetched_at)
    if document.metadata != _document_metadata():
        raise ValueError("OECD P51G receipt metadata differs")
    return read_fixed_capital_rows(document.payload, url=document.source_url)


class WorldOecdFixedCapitalFormationSource:
    spec = ProviderSpec(name=SOURCE_ID, retains_all_returned_periods=True)

    def fetch_document(
        self,
        source: SourceDefinition,
        *,
        end: date,
        session: HttpSession,
        context: FetchContext | None = None,
    ) -> SourceDocument:
        if (
            source.source_id != SOURCE_ID
            or source.provider != SOURCE_ID
            or source.source_url != SOURCE_URL
            or source.provider_series_id != SERIES_ID
            or source.frequency != "quarterly"
            or source.acquisition != "on_demand"
        ):
            raise IndicatorsProviderError("unknown OECD P51G source")
        try:
            if end < _LAST:
                raise ValueError("OECD P51G fixed scope is later than requested end")
            body = fetch_bytes(
                session,
                SOURCE_URL,
                params=None,
                max_bytes=MAX_BYTES,
                context=context,
                allow_redirects=False,
            )
            return accepted_document(body, received_at=datetime.now(UTC))
        except ValueError as exc:
            raise IndicatorsProviderError(str(exc)) from exc
