from __future__ import annotations

import io
import zipfile
from datetime import date
from html.parser import HTMLParser
from typing import IO

from defusedxml import ElementTree as ET  # type: ignore[import-untyped]

from baibai_engine.data_collection.catalog import SourceDefinition
from baibai_engine.data_collection.provider_contracts import ProviderSpec
from baibai_engine.data_collection.receipts.native_sources.records import NativeRecords
from baibai_engine.data_collection.transport.context import (
    MAX_ZIP_RESPONSE_BYTES,
    FetchContext,
    HttpSession,
    IndicatorsProviderError,
    ProviderFetchStoppedError,
    fetch_bytes,
)

_MAX_XML_BYTES = 96_000_000
_H15 = "{http://www.federalreserve.gov/structure/compact/H15_H15}"
_FRB = "{http://www.federalreserve.gov/structure/compact/common}"
_COMMON = "{http://www.SDMX.org/resources/SDMXML/schemas/v1_0/common}"


class FrbH15Source:
    """Federal Reserve H.15 source yields, without local spread calculations."""

    spec = ProviderSpec(name="frb_h15", all_history_start=date(1962, 1, 1))

    def fetch_records(
        self,
        series: SourceDefinition,
        *,
        start: date,
        end: date,
        session: HttpSession,
        context: FetchContext | None = None,
    ) -> NativeRecords:
        payload = fetch_bytes(
            session,
            series.source_url,
            params=None,
            max_bytes=MAX_ZIP_RESPONSE_BYTES,
            context=context,
            allow_redirects=False,
        )
        return parse_h15_package(payload, start=start, end=end)


class _ResponseTitle(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self.in_title = False
        self.found_title = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "title" and not self.found_title:
            self.in_title = True
            self.found_title = True

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self.in_title = False

    def handle_data(self, data: str) -> None:
        if self.in_title:
            self.parts.append(data)


def snippet(text: str) -> str:
    """What the source sent, flattened to one bounded line for a batch log."""

    return " ".join(text.split())[:160]


def parse_h15_package(payload: bytes, *, start: date, end: date) -> NativeRecords:
    try:
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            files = [item for item in archive.infolist() if item.filename == "H15_data.xml"]
            if len(files) != 1 or files[0].file_size > _MAX_XML_BYTES:
                raise ProviderFetchStoppedError("FRB H.15 requires one bounded H15_data.xml")
            with archive.open(files[0]) as stream:
                return _read_yields(stream, start=start, end=end)
    except zipfile.BadZipFile as exc:
        if payload.lstrip().startswith(b"<"):
            text = payload[:4096].decode("utf-8", errors="replace")
            title = _ResponseTitle()
            title.feed(text)
            if " ".join("".join(title.parts).split()).casefold() == "access denied":
                raise ProviderFetchStoppedError(
                    f"FRB H.15 successful response explicitly denies access: {snippet(text)!r}"
                ) from None
        raise IndicatorsProviderError("FRB H.15 response is not a valid ZIP") from exc
    except (ET.ParseError, KeyError, ValueError) as exc:
        raise ProviderFetchStoppedError("FRB H.15 invalid XML data") from exc


def _read_yields(stream: IO[bytes], *, start: date, end: date) -> NativeRecords:
    # Only one series needs to exist at once. The publication's Prepared timestamp
    # is not an observation and would make unchanged days appear revised.
    metadata: dict[str, object] = {}
    rows: dict[date, dict[str, str]] = {}
    missing: dict[date, dict[str, str]] = {}
    has_observations = False
    for _, series in ET.iterparse(stream, forbid_dtd=True):
        if not series.tag.endswith("}Series"):
            continue
        attrs = series.attrib
        name = attrs.get("SERIES_NAME", "")
        # Exclude discontinued H0.* series even when their maturity is identical.
        if (
            series.tag != _H15 + "Series"
            or attrs.get("FREQ") != "9"
            or attrs.get("INSTRUMENT") != "TCMNOM"
            or not name.startswith("RIFLGFC")
        ):
            series.clear()
            continue
        if name in metadata or attrs["UNIT"] != "Percent:_Per_Year" or attrs["UNIT_MULT"] != "1":
            raise ProviderFetchStoppedError(f"FRB H.15 unexpected yield series: {name}")
        metadata[name] = {
            "attributes": dict(attrs),
            "annotations": {
                ann.findtext(_COMMON + "AnnotationType"): ann.findtext(_COMMON + "AnnotationText")
                for ann in series.iter(_COMMON + "Annotation")
            },
        }
        for obs in series.iterfind(_FRB + "Obs"):
            day = date.fromisoformat(obs.attrib["TIME_PERIOD"])
            has_observations = True
            if not start <= day <= end:
                continue
            row = rows.setdefault(day, {})
            if name in row:
                raise ProviderFetchStoppedError(f"FRB H.15 duplicate {name} on {day}")
            status, value = obs.attrib["OBS_STATUS"], obs.attrib["OBS_VALUE"]
            if status == "ND":
                missing.setdefault(day, {})[name] = value
                row[name] = "ND"
            elif status == "A" and value != "-9999":
                row[name] = value
            else:
                raise ProviderFetchStoppedError(f"FRB H.15 invalid status or value on {day}")
        series.clear()
    if not has_observations:
        raise ProviderFetchStoppedError("FRB H.15 full package contains no observations")
    # Empty cells lack an observation; ND carries the Board's explicit missing marker.
    return {
        day: [
            {
                "row": {"Time Period": day.isoformat(), **dict.fromkeys(metadata, ""), **row},
                "xml_series": metadata,
                "nd_values": missing.get(day, {}),
            }
        ]
        for day, row in rows.items()
    }
