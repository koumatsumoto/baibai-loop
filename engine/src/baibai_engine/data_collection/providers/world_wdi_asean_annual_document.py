"""One bounded WDI annual publication, independent of quarterly World observations."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Literal

from baibai_engine.data_collection.receipts.native_sources.documents import SourceDocument

SOURCE_ID = "world_wdi_asean_annual"
SERIES_ID = "WDI:2:ASEAN:annual-real-growth:2017-2025"
SOURCE_URL = (
    "https://api.worldbank.org/v2/country/THA;PHL;VNM/indicator/"
    "NY.GDP.MKTP.KD.ZG;NE.CON.PRVT.KD.ZG"
    "?source=2&date=2017:2025&format=json&per_page=100&page=1&footnote=y&scale=n"
)
TERMS_URL = "https://www.worldbank.org/ext/en/legal/terms-conditions/datasets"
CONTENT_TYPE = "application/json"
REQUEST_KEY = "current"
FIRST_YEAR = 2017
LAST_YEAR = 2025
_YEAR_LABELS = frozenset(str(year) for year in range(FIRST_YEAR, LAST_YEAR + 1))
MAX_BYTES = 256 * 1024
ATTRIBUTION = (
    "The World Bank: World Development Indicators: country official statistics, "
    "OECD National Accounts and World Bank staff estimates"
)
# The indicator metadata explicitly states annual percent growth in constant
# 2015 US$; a blank unit or status in the API response does not establish a
# directly measured value, a publication clock or a country calendar convention.
_DEFINITION_URL = (
    "https://databank.worldbank.org/metadataglossary/world-development-indicators/series/"
)
_COUNTRIES = {
    "THA": ("TH", "Thailand"),
    "PHL": ("PH", "Philippines"),
    "VNM": ("VN", "Viet Nam"),
}
_INDICATORS = {
    "NY.GDP.MKTP.KD.ZG": "GDP growth (annual %)",
    "NE.CON.PRVT.KD.ZG": "Households and NPISHs Final consumption expenditure (annual % growth)",
}
_EXPECTED = frozenset(
    (country, indicator, year)
    for country in _COUNTRIES
    for indicator in _INDICATORS
    for year in range(FIRST_YEAR, LAST_YEAR + 1)
)
_ENVELOPE_FIELDS = frozenset(("page", "pages", "per_page", "total", "sourceid", "lastupdated"))
_ROW_FIELDS = frozenset(
    (
        "indicator",
        "country",
        "countryiso3code",
        "date",
        "value",
        "unit",
        "obs_status",
        "decimal",
        "footnote",
    )
)
ValueStatus = Literal["published_historical", "missing", "forecast", "unknown_status"]


@dataclass(frozen=True, slots=True)
class WdiAnnualRow:
    countryiso3code: str
    area_id: str
    country_name: str
    indicator_id: str
    indicator_name: str
    reporting_year: int
    native_value: Decimal | None
    native_unit: str
    native_status: str
    native_decimal: int
    footnote: str
    value_status: ValueStatus

    @property
    def usable_value(self) -> Decimal | None:
        """Historical published estimates, not necessarily directly measured values."""
        return self.native_value if self.value_status == "published_historical" else None


@dataclass(frozen=True, slots=True)
class WdiAnnualEdition:
    updated_on: date
    native_source_id: int | str | None
    rows: tuple[WdiAnnualRow, ...]


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate WDI JSON field")
        result[key] = value
    return result


def _invalid_constant(value: str) -> None:
    raise ValueError(f"invalid WDI JSON constant: {value}")


def read_annual_edition(body: bytes, *, url: str) -> WdiAnnualEdition:
    if url != SOURCE_URL or not 0 < len(body) <= MAX_BYTES:
        raise ValueError("WDI request scope or body size differs")
    try:
        response = json.loads(
            body.decode("utf-8"),
            parse_float=Decimal,
            parse_constant=_invalid_constant,
            object_pairs_hook=_unique_object,
        )
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("invalid WDI annual JSON") from exc
    if not isinstance(response, list) or len(response) != 2:
        raise ValueError("invalid WDI annual response")
    envelope, records = response
    expected_shape = {"page": 1, "pages": 1, "per_page": 100, "total": len(_EXPECTED)}
    if (
        not isinstance(envelope, dict)
        or envelope.keys() != _ENVELOPE_FIELDS
        or any(
            type(envelope[field]) is not int or envelope[field] != expected
            for field, expected in expected_shape.items()
        )
        or not isinstance(records, list)
        or len(records) != len(_EXPECTED)
    ):
        raise ValueError("WDI annual response is incomplete or paginated")
    native_source_id = envelope["sourceid"]
    if native_source_id is not None and not (
        (type(native_source_id) is int and native_source_id == 2) or native_source_id == "2"
    ):
        raise ValueError("WDI source identity differs")
    # The actual multi-indicator envelope may return null, even with source=2.
    # Preserve it; the pinned URL selects source=2, not an inferred response ID.
    raw_updated = envelope["lastupdated"]
    if not isinstance(raw_updated, str):
        raise ValueError("WDI database update date is absent")
    updated_on = date.fromisoformat(raw_updated)
    if updated_on.isoformat() != raw_updated:
        raise ValueError("WDI database update date differs")
    rows: dict[tuple[str, str, int], WdiAnnualRow] = {}
    for record in records:
        if not isinstance(record, dict) or record.keys() != _ROW_FIELDS:
            raise ValueError("unexpected WDI annual row fields")
        country, indicator = record["country"], record["indicator"]
        iso3, raw_year = record["countryiso3code"], record["date"]
        if (
            not isinstance(iso3, str)
            or iso3 not in _COUNTRIES
            or not isinstance(indicator, dict)
            or not isinstance(indicator.get("id"), str)
            or indicator["id"] not in _INDICATORS
            or not isinstance(raw_year, str)
            or raw_year not in _YEAR_LABELS
        ):
            raise ValueError("unexpected WDI annual coordinate")
        indicator_id = indicator["id"]
        area_id, name = _COUNTRIES[iso3]
        if country != {"id": area_id, "value": name} or indicator != {
            "id": indicator_id,
            "value": _INDICATORS[indicator_id],
        }:
            raise ValueError("WDI country or indicator definition differs")
        year = int(raw_year)
        coordinate = (iso3, indicator_id, year)
        if coordinate in rows:
            raise ValueError("duplicate WDI annual coordinate")

        raw_value = record["value"]
        if raw_value is None:
            value = None
        elif type(raw_value) is int or isinstance(raw_value, Decimal):
            value = Decimal(raw_value)
            if not value.is_finite():
                raise ValueError("nonfinite WDI annual value")
        else:
            raise ValueError("invalid WDI annual value")
        unit, status, decimal, footnote = (
            record["unit"],
            record["obs_status"],
            record["decimal"],
            record["footnote"],
        )
        if (
            unit not in ("", "%")
            or not isinstance(status, str)
            or type(decimal) is not int
            or decimal < 0
            or not isinstance(footnote, str)
        ):
            raise ValueError("invalid WDI annual unit or observation metadata")
        value_status: ValueStatus
        if status == "F":
            value_status = "forecast"
        elif status != "":
            value_status = "unknown_status"
        elif value is None:
            value_status = "missing"
        else:
            value_status = "published_historical"
        rows[coordinate] = WdiAnnualRow(
            iso3,
            area_id,
            name,
            indicator_id,
            _INDICATORS[indicator_id],
            year,
            value,
            unit,
            status,
            decimal,
            footnote,
            value_status,
        )
    if rows.keys() != _EXPECTED:
        raise ValueError("WDI annual coverage differs")
    return WdiAnnualEdition(updated_on, native_source_id, tuple(rows[key] for key in sorted(rows)))


def document_metadata(edition: WdiAnnualEdition) -> dict[str, object]:
    return {
        "edition": f"WDI current database {edition.updated_on.isoformat()}",
        "database_last_updated": edition.updated_on.isoformat(),
        "requested_source_id": 2,
        "native_source_id": edition.native_source_id,
        "requested_first_year": FIRST_YEAR,
        "requested_last_year": LAST_YEAR,
        "period_basis": "annual_reporting_year_label",
        "unit": "percent",
        "definition": "Annual real growth; WDI constant 2015 US dollar series",
        "indicator_metadata": {indicator: _DEFINITION_URL + indicator for indicator in _INDICATORS},
        "terms_url": TERMS_URL,
        "license": "CC BY-4.0",
        "attribution": ATTRIBUTION,
        "point_in_time_guaranteed": False,
    }


def validate_receipt_clock(edition: WdiAnnualEdition, received_at: datetime) -> None:
    if received_at.utcoffset() is None:
        raise ValueError("WDI receipt clock must be timezone aware")
    received_on = received_at.astimezone(UTC).date()
    if not date(LAST_YEAR, 12, 31) <= edition.updated_on <= received_on:
        raise ValueError("WDI annual edition is later than actual receipt")


def read_annual_document(document: SourceDocument) -> WdiAnnualEdition:
    if (
        document.source_id != SOURCE_ID
        or document.request_key != REQUEST_KEY
        or document.content_type != CONTENT_TYPE
    ):
        raise ValueError("WDI annual source receipt identity differs")
    edition = read_annual_edition(document.payload, url=document.source_url)
    validate_receipt_clock(edition, document.fetched_at)
    if document.metadata != document_metadata(edition):
        raise ValueError("WDI annual receipt metadata differs")
    return edition
