"""MLIT existing-housing transaction-volume workbook, acquired only on demand."""

from __future__ import annotations

import hashlib
import io
import re
import sqlite3
import unicodedata
import zipfile
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime
from math import isfinite
from urllib.parse import urljoin, urlsplit
from zoneinfo import ZoneInfo

import openpyxl

from baibai_engine.data_collection.catalog import SourceDefinition
from baibai_engine.data_collection.provider_contracts import ProviderSpec
from baibai_engine.data_collection.providers.articles.html import Node, parse_html
from baibai_engine.data_collection.providers.articles.workbook import MAX_WORKBOOK_XML_BYTES
from baibai_engine.data_collection.receipts.native_sources.documents import (
    SourceDocument,
    read_documents,
)
from baibai_engine.data_collection.transport.context import (
    MAX_CSV_RESPONSE_BYTES,
    MAX_ZIP_RESPONSE_BYTES,
    FetchContext,
    HttpSession,
    IndicatorsProviderError,
    fetch_bytes,
)

LANDING = "https://www.mlit.go.jp/totikensangyo/totikensangyo_tk5_000210.html"
TERMS = "https://www.mlit.go.jp/link.html"
FIRST_MONTH = date(2008, 1, 1)
XLSX_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
REPRESENTATION = "mlit-existing-housing-xlsx-v1"
INDEX_HEADER = "Number of housing transaction Index (average of 2010=100, seasonal adjusted)"
SAMPLE_HEADER = "Number of Samples used for calculation (before seasonal adjustment)"
# MLIT's sheet/column identities, not derived indicator series or investment scores.
SERIES = (
    ("national_total", "全国", "B", "D", "Gross"),
    ("national_condominium_ge30", "全国", "N", "P", "Condominiums except under 30m2"),
    ("south_kanto_condominium_ge30", "南関東圏", "N", "P", "Condominiums except under 30m2"),
)


@dataclass(frozen=True, slots=True)
class Release:
    url: str
    published_on: date
    latest_month: date


@dataclass(frozen=True, slots=True)
class VolumeObservation:
    series_id: str
    observed_month: date
    index: float | int | None
    sample_count: int | None
    sheet: str
    index_cell: str
    sample_cell: str


def _normalized(value: object) -> str:
    return " ".join(unicodedata.normalize("NFKC", str(value)).split())


def _section(nodes: list[Node], heading: str) -> list[Node]:
    headings = {"h2", "h3", "h4"}
    matches = [
        i
        for i, node in enumerate(nodes)
        if node.tag in headings and _normalized(node.text()) == heading
    ]
    if len(matches) != 1:
        raise IndicatorsProviderError("MLIT release section is missing or ambiguous")
    first = matches[0] + 1
    last = next((i for i in range(first, len(nodes)) if nodes[i].tag in headings), len(nodes))
    return nodes[first:last]


def _release_date(value: str, *, month_only: bool) -> date:
    suffix = r"月分" if month_only else r"月(\d{1,2})日"
    match = re.fullmatch(
        r"令和(\d{1,2}|元)年(\d{1,2})" + suffix, re.sub(r"\s+", "", _normalized(value))
    )
    if match is None:
        raise IndicatorsProviderError("MLIT release date label is not explicit")
    year = 2018 + (1 if match[1] == "元" else int(match[1]))
    return date(year, int(match[2]), 1 if month_only else int(match[3]))


def _require_workbook_url(url: str) -> None:
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or parsed.hostname != "www.mlit.go.jp"
        or parsed.netloc != "www.mlit.go.jp"
        or parsed.query
        or parsed.fragment
        or not re.fullmatch(r"/totikensangyo/content/\d+\.xlsx", parsed.path)
    ):
        raise IndicatorsProviderError(
            "MLIT latest workbook URL is outside its official content route"
        )


def parse_latest_release(body: bytes) -> Release:
    """Bind the one latest workbook link to the first official release row."""
    nodes = parse_html(body.decode("utf-8-sig")).walk()
    latest_rows = [
        node
        for node in _section(nodes, "最新データ")
        if node.tag == "tr"
        and any(
            isinstance(child, Node)
            and child.tag == "td"
            and _normalized(child.text()) == "既存住宅販売量指数"
            for child in node.children
        )
    ]
    if len(latest_rows) != 1:
        raise IndicatorsProviderError("MLIT latest workbook row is missing or ambiguous")
    links = [
        urljoin(LANDING, node.attrs["href"])
        for node in latest_rows[0].walk()
        if node.tag == "a" and _normalized(node.text()) == "Excel" and "href" in node.attrs
    ]
    if len(links) != 1:
        raise IndicatorsProviderError("MLIT latest workbook link is missing or ambiguous")
    _require_workbook_url(links[0])
    for node in _section(nodes, "更新情報"):
        if node.tag == "tr":
            cells = [
                child.text()
                for child in node.children
                if isinstance(child, Node) and child.tag == "td"
            ]
            if cells:
                if [_normalized(cell) for cell in cells] == ["公表日", "対象期間", "公表資料"]:
                    continue
                if len(cells) != 3:
                    raise IndicatorsProviderError("MLIT latest release row is not valid")
                published = _release_date(cells[0], month_only=False)
                latest_month = _release_date(cells[1], month_only=True)
                if latest_month >= published.replace(day=1):
                    raise IndicatorsProviderError("MLIT release period is not prior to publication")
                return Release(links[0], published, latest_month)
    raise IndicatorsProviderError("MLIT latest release row is missing")


def _number(value: object) -> float | int | None:
    if value is None or value == "":
        return None
    if (
        isinstance(value, bool)
        or not isinstance(value, (float, int))
        or not isfinite(value)
        or value < 0
    ):
        raise IndicatorsProviderError("MLIT monthly index is not a nonnegative numeric cell")
    return value


def _sample(value: object) -> int | None:
    result = _number(value)
    if result is None:
        return None
    if int(result) != result:
        raise IndicatorsProviderError("MLIT sample count is not an integer")
    return int(result)


def read_volume_series(body: bytes, *, latest_month: date) -> tuple[VolumeObservation, ...]:
    """Read three exact monthly series, not the annual rows or seasonally adjusted sums."""
    try:
        with zipfile.ZipFile(io.BytesIO(body)) as archive:
            if sum(item.file_size for item in archive.infolist()) > MAX_WORKBOOK_XML_BYTES:
                raise ValueError("expanded MLIT workbook exceeds the existing workbook limit")
        workbook = openpyxl.load_workbook(
            io.BytesIO(body), read_only=True, data_only=False, keep_links=False
        )
        try:
            observations: list[VolumeObservation] = []
            for sheet in ("全国", "南関東圏"):
                rows = workbook[sheet].iter_rows(min_col=1, max_col=16, values_only=True)
                headers = [next(rows) for _ in range(8)]
                specs = [entry for entry in SERIES if entry[1] == sheet]
                if "確報値" not in str(headers[2][15]):
                    raise ValueError("MLIT workbook is not labeled final")
                for _, _, index_col, sample_col, label in specs:
                    i, j = ord(index_col) - ord("A"), ord(sample_col) - ord("A")
                    if (
                        _normalized(headers[4][i]) != label
                        or _normalized(headers[7][i]) != INDEX_HEADER
                        or _normalized(headers[7][j]) != SAMPLE_HEADER
                    ):
                        raise ValueError("MLIT workbook series label or unit changed")
                expected = FIRST_MONTH
                for row_number, row in enumerate(rows, 9):
                    raw_month = row[0]
                    if raw_month is None or raw_month == "":
                        if any(value is not None and value != "" for value in row[1:]):
                            raise ValueError("MLIT unlabeled monthly observation")
                        continue
                    if isinstance(raw_month, str) and _normalized(raw_month).startswith("年次"):
                        break
                    if type(raw_month) is not int:
                        raise ValueError("MLIT monthly coordinate is not a YYYYMM number")
                    month = date(raw_month // 100, raw_month % 100, 1)
                    if month != expected or month > latest_month:
                        raise ValueError(
                            "MLIT monthly coordinates are not the declared contiguous history"
                        )
                    for series_id, _, index_col, sample_col, _ in specs:
                        index = _number(row[ord(index_col) - ord("A")])
                        sample = _sample(row[ord(sample_col) - ord("A")])
                        observations.append(
                            VolumeObservation(
                                series_id,
                                month,
                                index,
                                sample,
                                sheet,
                                f"{index_col}{row_number}",
                                f"{sample_col}{row_number}",
                            )
                        )
                    expected = date(month.year + (month.month == 12), month.month % 12 + 1, 1)
                if expected <= latest_month:
                    raise ValueError("MLIT workbook does not reach its declared latest month")
            return tuple(observations)
        finally:
            workbook.close()
    except (KeyError, StopIteration, ValueError, OSError, zipfile.BadZipFile) as exc:
        raise IndicatorsProviderError("MLIT workbook is not the declared monthly series") from exc


def read_saved_volume_series(
    connection: sqlite3.Connection,
    *,
    source_id: str,
    published_on: date,
    cutoff: datetime,
) -> dict[str, object]:
    """Read a single named publication's retained workbook as known by the actual receipt cutoff."""
    if (
        cutoff.utcoffset() is None
        or published_on > cutoff.astimezone(ZoneInfo("Asia/Tokyo")).date()
    ):
        raise ValueError(
            "MLIT release requires a timezone-aware cutoff on or after its publication date"
        )
    documents = tuple(
        read_documents(connection, source_id, request_key=published_on.isoformat(), cutoff=cutoff)
    )
    if not documents:
        raise ValueError("requested MLIT publication has no retained receipt by the cutoff")
    (document,) = documents
    if (
        document.fetched_at.utcoffset() is None
        or document.fetched_at > cutoff
        or document.fetched_at.astimezone(ZoneInfo("Asia/Tokyo")).date() < published_on
    ):
        raise ValueError("retained MLIT workbook receipt clock is inconsistent with the cutoff")
    metadata = document.metadata
    landing_sha = metadata.get("landing_sha256")
    latest_raw = metadata.get("latest_month")
    if (
        document.content_type != XLSX_TYPE
        or metadata.get("representation") != REPRESENTATION
        or metadata.get("published_on") != published_on.isoformat()
        or metadata.get("first_month") != FIRST_MONTH.isoformat()
        or metadata.get("landing_url") != LANDING
        or not isinstance(landing_sha, str)
        or re.fullmatch(r"[0-9a-f]{64}", landing_sha) is None
        or not isinstance(latest_raw, str)
    ):
        raise ValueError("retained MLIT workbook receipt has different source metadata")
    _require_workbook_url(document.source_url)
    latest = date.fromisoformat(latest_raw)
    if latest.day != 1 or latest < FIRST_MONTH or latest >= published_on.replace(day=1):
        raise ValueError("retained MLIT workbook period is inconsistent with publication")
    points = read_volume_series(document.payload, latest_month=latest)
    return {
        "source_id": document.source_id,
        "publisher": "国土交通省",
        "title": "既存住宅販売量指数",
        "terms_url": TERMS,
        "published_on": document.request_key,
        "received_at": document.fetched_at.isoformat(),
        "cutoff": cutoff.isoformat(),
        "source_url": document.source_url,
        "body_sha256": hashlib.sha256(document.payload).hexdigest(),
        "landing_url": LANDING,
        "landing_sha256": landing_sha,
        "first_month": FIRST_MONTH.isoformat(),
        "latest_month": latest.isoformat(),
        "unit": "index_2010_average_100_seasonally_adjusted",
        "sample_unit": "unadjusted_count",
        "points": [
            {**asdict(point), "observed_month": point.observed_month.isoformat()}
            for point in points
        ],
    }


def read_latest_saved_volume_series(
    connection: sqlite3.Connection, *, source_id: str, cutoff: datetime
) -> dict[str, object] | None:
    """Select one retained publication at the receipt cutoff, then use its exact reader."""
    if cutoff.utcoffset() is None:
        raise ValueError("MLIT latest release requires a timezone-aware receipt cutoff")
    row = connection.execute(
        "SELECT request_key FROM economic_source_documents WHERE source_id=? "
        "AND request_key<=? AND fetched_at<=? ORDER BY request_key DESC, fetched_at DESC LIMIT 1",
        (
            source_id,
            cutoff.astimezone(ZoneInfo("Asia/Tokyo")).date().isoformat(),
            cutoff.astimezone(UTC).isoformat(timespec="microseconds"),
        ),
    ).fetchone()
    if row is None:
        return None
    return read_saved_volume_series(
        connection, source_id=source_id, published_on=date.fromisoformat(row[0]), cutoff=cutoff
    )


class MlitExistingHousingSource:
    spec = ProviderSpec(name="mlit_existing_housing", all_history_start=FIRST_MONTH)

    def fetch_document(
        self,
        source: SourceDefinition,
        *,
        end: date,
        session: HttpSession,
        context: FetchContext | None = None,
    ) -> SourceDocument:
        if source.source_url != LANDING:
            raise IndicatorsProviderError("MLIT existing-housing landing identity changed")
        listing = fetch_bytes(
            session,
            LANDING,
            params=None,
            max_bytes=MAX_CSV_RESPONSE_BYTES,
            context=context,
            allow_redirects=False,
        )
        release = parse_latest_release(listing)
        if release.published_on > min(end, datetime.now(ZoneInfo("Asia/Tokyo")).date()):
            raise IndicatorsProviderError(
                "latest MLIT release is later than the requested publication date"
            )
        body = fetch_bytes(
            session,
            release.url,
            params=None,
            max_bytes=MAX_ZIP_RESPONSE_BYTES,
            context=context,
            allow_redirects=False,
        )
        received_at = datetime.now(UTC)
        read_volume_series(body, latest_month=release.latest_month)
        return SourceDocument(
            source_id=source.source_id,
            request_key=release.published_on.isoformat(),
            source_url=release.url,
            content_type=XLSX_TYPE,
            fetched_at=received_at,
            payload=body,
            metadata={
                "publisher": "国土交通省",
                "title": "既存住宅販売量指数",
                "landing_url": LANDING,
                "landing_sha256": hashlib.sha256(listing).hexdigest(),
                "published_on": release.published_on.isoformat(),
                "latest_month": release.latest_month.isoformat(),
                "first_month": FIRST_MONTH.isoformat(),
                "series": [row[0] for row in SERIES],
                "unit": "index_2010_average_100_seasonally_adjusted",
                "sample_unit": "unadjusted_count",
                "representation": REPRESENTATION,
                "terms_url": TERMS,
            },
        )
