"""The two bounded volume slices of OECD INDSERV 4.3 share one CSV/receipt reader."""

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

from baibai_engine.data_collection.receipts.native_sources.documents import (
    SourceDocument,
    SourceDocumentMetadata,
)
from baibai_engine.primitives.time import JST

EDITION = "OECD.SDD.STES:DSD_STES@DF_INDSERV(4.3)"
CONTENT_TYPE = "application/vnd.sdmx.data+csv"
TERMS_URL = "https://www.oecd.org/en/about/terms-conditions.html"
_HISTORY_MONTHS = 72
_PREVIOUS_HISTORY_MONTHS = 24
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
_FIXED = {
    "STRUCTURE": "DATAFLOW",
    "STRUCTURE_ID": EDITION,
    "ACTION": "I",
    "FREQ": "M",
    "UNIT_MEASURE": "IX",
    "ADJUSTMENT": "Y",
    "TRANSFORMATION": "_Z",
    "TIME_HORIZ": "_Z",
    "METHODOLOGY": "N",
    "UNIT_MULT": "0",
    "BASE_PER": "2015",
}


@dataclass(frozen=True, slots=True)
class VolumeLevel:
    source_area: str
    area_id: str
    activity: str
    period_start: date
    period_end: date
    level: Decimal | None
    status: str


def _completed_month_window(as_of: date, months: int) -> tuple[date, date]:
    end = as_of.replace(day=1) - timedelta(days=1)
    year, month = divmod(end.year * 12 + end.month - months, 12)
    return date(year, month + 1, 1), end


def requested_window(as_of: date) -> tuple[date, date]:
    """72 completed months of levels, the first 12 for same-edition YoY denominators."""
    return _completed_month_window(as_of, _HISTORY_MONTHS)


@dataclass(frozen=True, slots=True)
class VolumeQuery:
    """An explicitly selected source slice, not an arbitrary OECD dataflow."""

    source_id: str
    measure: Literal["PRVM", "TOVM"]
    activities: tuple[str, ...]
    numeric_statuses: frozenset[str]

    @property
    def source_url(self) -> str:
        return (
            "https://sdmx.oecd.org/public/rest/data/OECD.SDD.STES,DSD_STES@DF_INDSERV,4.3/"
            + "+".join(_AREAS)
            + f".M.{self.measure}.IX."
            + "+".join(self.activities)
            + ".Y._Z._Z.N"
        )

    def request_url(self, as_of: date) -> str:
        return self._request_url(*requested_window(as_of))

    def _request_url(self, start: date, end: date) -> str:
        return (
            self.source_url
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

    def _level(self, raw: str, status: str) -> Decimal | None:
        if raw in {"", "NaN"} and status in {"M", "L", "O"}:
            return None
        try:
            level = Decimal(raw)
        except InvalidOperation as exc:
            raise ValueError("OECD volume index is not a reported number") from exc
        if not level.is_finite() or level <= 0 or status not in self.numeric_statuses:
            raise ValueError("OECD volume index level or observation status is unsupported")
        return level

    def read_levels(self, payload: bytes, *, start: date, end: date) -> tuple[VolumeLevel, ...]:
        """Check source dimensions and unique raw coordinates; absent periods stay absent."""
        reader = csv.DictReader(io.StringIO(payload.decode("utf-8-sig")))
        fields = reader.fieldnames or []
        fixed = {**_FIXED, "MEASURE": self.measure}
        required = set(fixed) | {"REF_AREA", "ACTIVITY", "TIME_PERIOD", "OBS_VALUE", "OBS_STATUS"}
        if not required <= set(fields) or len(fields) != len(set(fields)):
            raise ValueError("OECD volume CSV differs from the registered dimensions")
        levels: dict[tuple[str, str, date], VolumeLevel] = {}
        for row in reader:
            if (
                None in row
                or None in row.values()
                or any(row.get(key) != value for key, value in fixed.items())
                # This public flow currently lacks CONF_STATUS. Never invent F.
                or ("CONF_STATUS" in fields and row.get("CONF_STATUS") != "F")
            ):
                raise ValueError("OECD volume CSV has unexpected row dimensions")
            if row["REF_AREA"] not in _AREAS or row["ACTIVITY"] not in self.activities:
                raise ValueError("OECD volume CSV contains unrequested area or activity")
            activity = row["ACTIVITY"]
            if not re.fullmatch(r"\d{4}-(?:0[1-9]|1[0-2])", row["TIME_PERIOD"]):
                raise ValueError("OECD volume period must be a calendar month")
            first = date.fromisoformat(row["TIME_PERIOD"] + "-01")
            last = first.replace(day=calendar.monthrange(first.year, first.month)[1])
            if first < start or last > end:
                raise ValueError("OECD volume returned an unrequested period")
            coordinate = (row["REF_AREA"], activity, first)
            if coordinate in levels:
                raise ValueError("duplicate OECD volume coordinate")
            levels[coordinate] = VolumeLevel(
                source_area=row["REF_AREA"],
                area_id=_AREAS[row["REF_AREA"]],
                activity=activity,
                period_start=first,
                period_end=last,
                level=self._level(row["OBS_VALUE"], row["OBS_STATUS"]),
                status=row["OBS_STATUS"],
            )
        if not levels:
            raise ValueError("OECD volume edition contains no selected observations")
        return tuple(levels[key] for key in sorted(levels))

    def accepted_document(
        self, payload: bytes, *, url: str, received_at: datetime, as_of: date
    ) -> SourceDocument:
        start, end = requested_window(as_of)
        if url != self.request_url(as_of):
            raise ValueError("OECD volume original URL differs from the bounded request")
        if received_at.utcoffset() is None or received_at.astimezone(JST).date() < as_of:
            raise ValueError("OECD volume receipt time precedes the requested cutoff")
        rows = self.read_levels(payload, start=start, end=end)
        return SourceDocument(
            source_id=self.source_id,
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

    def document_window(self, document: SourceDocumentMetadata) -> tuple[date, date]:
        """Validate the retained request window without reading its levels."""
        try:
            start_value, end_value = (
                document.metadata["query_start"],
                document.metadata["completed_through"],
            )
            if not isinstance(start_value, str) or not isinstance(end_value, str):
                raise ValueError("invalid requested dates")
            start, end = date.fromisoformat(start_value), date.fromisoformat(end_value)
        except (KeyError, ValueError) as exc:
            raise ValueError("OECD volume receipt lacks its requested month window") from exc
        as_of = end + timedelta(days=1)
        if (
            document.source_id != self.source_id
            or document.request_key != "current"
            or document.content_type != CONTENT_TYPE
            or document.metadata.get("edition") != EDITION
            # A retained older receipt has the exact previous 24-month request;
            # no new acquisition or arbitrary-range concatenation uses that window.
            or (start, end)
            not in (
                requested_window(as_of),
                _completed_month_window(as_of, _PREVIOUS_HISTORY_MONTHS),
            )
            or document.source_url != self._request_url(start, end)
            or document.fetched_at.utcoffset() is None
            or document.fetched_at.astimezone(JST).date() < as_of
        ):
            raise ValueError("OECD volume receipt differs from the fixed source edition")
        return start, end

    def document_levels(self, document: SourceDocument) -> tuple[date, tuple[VolumeLevel, ...]]:
        start, end = self.document_window(document)
        rows = self.read_levels(document.payload, start=start, end=end)
        if (
            document.metadata.get("first_period")
            != min(row.period_start for row in rows).isoformat()
            or document.metadata.get("last_period")
            != max(row.period_end for row in rows).isoformat()
        ):
            raise ValueError("OECD volume receipt differs from observed raw periods")
        return start, rows
