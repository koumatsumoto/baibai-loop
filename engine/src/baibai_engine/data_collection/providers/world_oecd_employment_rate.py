"""One bounded OECD quarterly employment-rate document, for retained research only."""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation

from baibai_engine.data_collection.catalog import SourceDefinition
from baibai_engine.data_collection.provider_contracts import ProviderSpec
from baibai_engine.data_collection.receipts.native_sources.documents import SourceDocument
from baibai_engine.data_collection.transport.context import (
    FetchContext,
    HttpSession,
    IndicatorsProviderError,
    fetch_bytes,
)

SOURCE_ID = "world_oecd_employment_rate"
EDITION = "OECD.SDD.TPS:DSD_LFS@DF_IALFS_EMP_WAP_Q(1.0)"
SERIES_ID = "EMP_WAP:PT_WAP_SUB:DEU+KOR+CAN:Y15T64"
SOURCE_URL = (
    "https://sdmx.oecd.org/public/rest/data/"
    "OECD.SDD.TPS,DSD_LFS@DF_IALFS_EMP_WAP_Q,1.0/"
    "DEU+KOR+CAN.EMP_WAP.PT_WAP_SUB._Z.Y._T.Y15T64._Z.Q"
    "?startPeriod=2021-Q3&endPeriod=2026-Q3"
    "&dimensionAtObservation=AllDimensions&format=csvfilewithlabels"
)
TERMS_URL = "https://www.oecd.org/en/about/terms-conditions.html"
DEFINITION_URL = "https://www.oecd.org/en/data/indicators/employment-rate.html"
CONTENT_TYPE = "application/vnd.sdmx.data+csv"
REQUEST_KEY = "current"
MAX_BYTES = 256 * 1024
_FIRST_QUARTER = "2021-Q3"
_LAST_QUARTER = "2026-Q3"
_LAST_DAY = date(2026, 9, 30)
_COUNTRIES = {"CAN": ("CA", "Canada"), "DEU": ("DE", "Germany"), "KOR": ("KR", "Korea")}
_QUARTERS = tuple(
    f"{year}-Q{quarter}"
    for year in range(2021, 2027)
    for quarter in range(1, 5)
    if (2021, 3) <= (year, quarter) <= (2026, 3)
)
_EXPECTED = frozenset((country, quarter) for country in _COUNTRIES for quarter in _QUARTERS)
_FIXED = {
    "STRUCTURE": "DATAFLOW",
    "STRUCTURE_ID": EDITION,
    "STRUCTURE_NAME": "Employment rate",
    "ACTION": "I",
    "MEASURE": "EMP_WAP",
    "Measure": "Employment rate",
    "UNIT_MEASURE": "PT_WAP_SUB",
    "Unit of measure": "Percentage of working age population in the same subgroup",
    "TRANSFORMATION": "_Z",
    "Transformation": "Not applicable",
    "ADJUSTMENT": "Y",
    "Adjustment": "Calendar and seasonally adjusted",
    "SEX": "_T",
    "Sex": "Total",
    "AGE": "Y15T64",
    "Age": "From 15 to 64 years",
    "ACTIVITY": "_Z",
    "Economic activity": "Not applicable",
    "FREQ": "Q",
    "Frequency of observation": "Quarterly",
    "Time period": "",
    "Observation value": "",
    "BASE_PER": "",
    "Base period": "",
    "UNIT_MULT": "0",
    "Unit multiplier": "Units",
    "DECIMALS": "1",
    "Decimals": "One",
}
_VARIABLE = frozenset(
    ("REF_AREA", "Reference area", "TIME_PERIOD", "OBS_VALUE", "OBS_STATUS", "Observation status")
)
_STATUS_LABELS = {"A": "Normal value", "E": "Estimated value"}


@dataclass(frozen=True, slots=True)
class EmploymentRateRow:
    countryiso3code: str
    area_id: str
    country_name: str
    reporting_quarter: str
    native_value: Decimal
    native_status: str

    @property
    def usable_value(self) -> Decimal | None:
        # The source's E is an estimate, not an ordinary observed comparison.
        return self.native_value if self.native_status == "A" else None


def read_employment_edition(body: bytes, *, url: str) -> tuple[EmploymentRateRow, ...]:
    if url != SOURCE_URL or not 0 < len(body) <= MAX_BYTES:
        raise ValueError("OECD employment request scope or body size differs")
    try:
        reader = csv.DictReader(io.StringIO(body.decode("utf-8-sig")), strict=True)
        header = reader.fieldnames or []
        expected_fields = _FIXED.keys() | _VARIABLE
        if len(header) != len(expected_fields) or set(header) != expected_fields:
            # The actual source has no CONF_STATUS or separate break attribute.
            # A changed response contract needs review, not a fabricated F flag.
            raise ValueError("OECD employment response fields differ")
        rows: dict[tuple[str, str], EmploymentRateRow] = {}
        for raw in reader:
            if None in raw or any(value is None for value in raw.values()):
                raise ValueError("OECD employment response row shape differs")
            if any(raw[key] != value for key, value in _FIXED.items()):
                raise ValueError("OECD employment source definition differs")
            coordinate = (raw["REF_AREA"], raw["TIME_PERIOD"])
            if coordinate not in _EXPECTED or coordinate in rows:
                raise ValueError("unexpected or duplicate OECD employment coordinate")
            iso3, quarter = coordinate
            area_id, country_name = _COUNTRIES[iso3]
            status = raw["OBS_STATUS"]
            if (
                raw["Reference area"] != country_name
                or status not in _STATUS_LABELS
                or raw["Observation status"] != _STATUS_LABELS[status]
            ):
                raise ValueError("OECD employment area or observation status differs")
            value = Decimal(raw["OBS_VALUE"])
            if not value.is_finite() or not 0 <= value <= 100:
                raise ValueError("invalid OECD employment percentage")
            rows[coordinate] = EmploymentRateRow(
                iso3, area_id, country_name, quarter, value, status
            )
    except (UnicodeDecodeError, csv.Error, InvalidOperation) as exc:
        raise ValueError("invalid OECD employment CSV") from exc
    if rows.keys() != _EXPECTED:
        raise ValueError("OECD employment coverage differs")
    return tuple(rows[key] for key in sorted(rows))


def document_metadata() -> dict[str, object]:
    return {
        "edition": EDITION,
        "requested_first_quarter": _FIRST_QUARTER,
        "requested_last_quarter": _LAST_QUARTER,
        "requested_areas": sorted(_COUNTRIES),
        "definition": (
            "Employment as percent of working-age population aged 15-64, all sexes, "
            "calendar and seasonally adjusted, quarterly LFS"
        ),
        "unit": "percent",
        "native_unit": "PT_WAP_SUB",
        "native_unit_multiplier": 0,
        "native_decimals": 1,
        "native_conf_status_returned": False,
        "native_break_attribute_returned": False,
        "source_published_at": None,
        "point_in_time_guaranteed": False,
        "terms_url": TERMS_URL,
        "definition_url": DEFINITION_URL,
        "attribution": "OECD: Infra-annual Labour Statistics, national LFS and Eurostat",
    }


def accepted_document(body: bytes, *, received_at: datetime) -> SourceDocument:
    read_employment_edition(body, url=SOURCE_URL)
    if received_at.utcoffset() is None or received_at.astimezone(UTC).date() < _LAST_DAY:
        raise ValueError("OECD employment receipt clock precedes the completed quarter")
    return SourceDocument(
        source_id=SOURCE_ID,
        request_key=REQUEST_KEY,
        source_url=SOURCE_URL,
        content_type=CONTENT_TYPE,
        fetched_at=received_at,
        payload=body,
        metadata=document_metadata(),
    )


def read_employment_document(document: SourceDocument) -> tuple[EmploymentRateRow, ...]:
    if (
        document.source_id != SOURCE_ID
        or document.request_key != REQUEST_KEY
        or document.source_url != SOURCE_URL
        or document.content_type != CONTENT_TYPE
    ):
        raise ValueError("OECD employment source receipt identity differs")
    if (
        document.fetched_at.utcoffset() is None
        or document.fetched_at.astimezone(UTC).date() < _LAST_DAY
        or document.metadata != document_metadata()
    ):
        raise ValueError("OECD employment receipt metadata or clock differs")
    return read_employment_edition(document.payload, url=document.source_url)


class WorldOecdEmploymentRateSource:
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
            raise IndicatorsProviderError("unknown OECD employment source")
        try:
            if end < _LAST_DAY:
                raise ValueError("OECD employment fixed scope is later than requested end")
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
