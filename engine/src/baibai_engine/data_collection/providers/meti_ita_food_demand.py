"""METI original-index monthly workbook, acquired only for named research."""

from __future__ import annotations

import hashlib
import io
import re
import sqlite3
import zipfile
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime
from math import isfinite
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

import openpyxl
from openpyxl.utils import get_column_letter
from openpyxl.utils.exceptions import InvalidFileException

from baibai_engine.data_collection.catalog import SourceDefinition
from baibai_engine.data_collection.provider_contracts import (
    MAX_WORKBOOK_CELLS,
    MAX_WORKBOOK_XML_BYTES,
    ProviderSpec,
)
from baibai_engine.data_collection.providers.html import Node, parse_html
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

LANDING = "https://www.e-stat.go.jp/stat-search/files?layout=dataset&stat_infid=000040272407"
DOWNLOAD = "https://www.e-stat.go.jp/stat-search/file-download?statInfId=000040272407&fileKind=0"
TERMS = "https://www.e-stat.go.jp/terms-of-use"
FIRST_MONTH = date(2018, 1, 1)
JST = ZoneInfo("Asia/Tokyo")
XLSX_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
REPRESENTATION = "meti-ita-food-demand-original-xlsx-v1"
UNIT = "index_2019_2020_average_100_unadjusted"
HEADER = "項目：第３次産業活動指数【月次】業種別原指数（2019-2020年平均＝100.0）"
ACQUISITION_SERIES = (
    ("DDCA200I", "食料・飲料卸売業"),
    ("DJB0000I", "飲食店、飲食サービス業"),
)

# The receipt contains the entire workbook. These additional exact item identities
# can be read from that edition without changing the validated acquisition subset.
RESEARCH_SERIES = {
    **dict(ACQUISITION_SERIES),
    "DBCA000I": "ソフトウェア業",
    "DBCB000I": "情報処理・提供サービス業",
    "DFEA100I": "建設コンサルタント",
    "DFJ0000I": "職業紹介・労働者派遣業",
    "DIA0000I": "医療業",
    "DIC0000I": "社会福祉・介護事業",
}


@dataclass(frozen=True, slots=True)
class Release:
    url: str
    published_at: datetime
    latest_month: date


@dataclass(frozen=True, slots=True)
class ActivityObservation:
    series_id: str
    label: str
    observed_month: date
    index: float | int | None
    sheet: str
    index_cell: str


def _text(node: Node) -> str:
    return " ".join(node.text().split())


def _validate_period(latest_month: date, published_at: datetime) -> bool:
    return latest_month.day == 1 and FIRST_MONTH <= latest_month < published_at.date().replace(
        day=1
    )


def parse_latest_release(body: bytes) -> Release:
    """Select the same official table, not arbitrary XLSX links or inferred dates."""
    nodes = parse_html(body.decode("utf-8-sig")).walk()
    tables = [n for n in nodes if n.tag == "table" and n.has_class("stat-resource_sheet")]
    links = [
        urljoin(LANDING, n.attrs["href"])
        for n in nodes
        if n.tag == "a"
        and n.has_class("stat-download_icon_top")
        and _text(n) == "EXCEL"
        and "href" in n.attrs
    ]
    if len(tables) != 1 or links != [DOWNLOAD]:
        raise IndicatorsProviderError("METI ITA official table or workbook link differs")
    expected = {
        "政府統計コード": "00550360",
        "提供分類2": "令和２年（2020年）基準",
        "表番号": "1",
        "表名区分1": "原指数",
        "表名区分2": "月次",
        "担当機関": "経済産業省",
    }
    fields: dict[str, str] = {}
    for row in tables[0].walk():
        if row.tag != "tr":
            continue
        cells = [n for n in row.children if isinstance(n, Node) and n.tag in {"th", "td"}]
        if len(cells) < 2:
            continue
        label = _text(cells[0])
        if label not in {*expected, "調査年月", "公開年月日時分"}:
            continue
        if label in fields:
            raise IndicatorsProviderError("METI ITA publication metadata is ambiguous")
        fields[label] = _text(cells[1])
    if any(fields.get(k) != v for k, v in expected.items()):
        raise IndicatorsProviderError("METI ITA published table basis differs")
    match = re.fullmatch(r"(\d{4})年\s*(\d{1,2})月", fields.get("調査年月", ""))
    published = fields.get("公開年月日時分", "")
    if match is None or re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}", published) is None:
        raise IndicatorsProviderError("METI ITA publication clock or period is missing")
    try:
        month = date(int(match[1]), int(match[2]), 1)
        timestamp = datetime.fromisoformat(published).replace(tzinfo=JST)
    except ValueError as exc:
        raise IndicatorsProviderError("METI ITA publication clock or period is invalid") from exc
    if not _validate_period(month, timestamp):
        raise IndicatorsProviderError("METI ITA observed period differs from publication")
    return Release(DOWNLOAD, timestamp, month)


def _number(value: object) -> float | int | None:
    if value is None or value == "":
        return None
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not isfinite(value)
        or value < 0
    ):
        raise ValueError("METI ITA index cell is not a nonnegative numeric value")
    return value


def read_activity_series(
    body: bytes, *, latest_month: date, series: tuple[tuple[str, str], ...] = ACQUISITION_SERIES
) -> tuple[ActivityObservation, ...]:
    """Read the requested exact item identities against both published month axes."""
    try:
        with zipfile.ZipFile(io.BytesIO(body)) as archive:
            if sum(item.file_size for item in archive.infolist()) > MAX_WORKBOOK_XML_BYTES:
                raise ValueError("expanded METI ITA workbook exceeds the existing workbook limit")
        workbook = openpyxl.load_workbook(
            io.BytesIO(body), read_only=True, data_only=False, keep_links=False
        )
        try:
            sheet = workbook["ITA"]
            sheet.reset_dimensions()
            rows = sheet.iter_rows(values_only=True)
            title, codes, months = (next(rows) for _ in range(3))
            if (
                title[0] != HEADER
                or codes[2] != "時系列コード"
                or months[:3] != ("品目番号", "品目名称", "ウエイト")
                or latest_month.day != 1
                or latest_month < FIRST_MONTH
            ):
                raise ValueError("METI ITA monthly headers or base differs")
            periods = []
            cursor = FIRST_MONTH
            while cursor <= latest_month:
                periods.append(cursor)
                cursor = date(cursor.year + (cursor.month == 12), cursor.month % 12 + 1, 1)
            end_column = 3 + len(periods)
            # The two axes explicitly describe the same uninterrupted source months.
            if (
                codes[3:end_column] != tuple(m.year * 1_000_000 + m.month * 101 for m in periods)
                or months[3:end_column] != tuple(m.year * 100 + m.month for m in periods)
                or any(
                    v is not None and v != "" for v in (*codes[end_column:], *months[end_column:])
                )
            ):
                raise ValueError(
                    "METI ITA monthly coordinates differ from the declared publication"
                )
            found: dict[str, tuple[ActivityObservation, ...]] = {}
            cells = len(title) + len(codes) + len(months)
            for row_number, row in enumerate(rows, 4):
                cells += max(1, len(row))
                if cells > MAX_WORKBOOK_CELLS:
                    raise ValueError("METI ITA workbook exceeds the existing cell limit")
                for code, label in series:
                    if row[:1] != (code,) and row[1:2] != (label,):
                        continue
                    if row[:2] != (code, label) or code in found:
                        raise ValueError("METI ITA item identity is missing or ambiguous")
                    if any(v is not None and v != "" for v in row[end_column:]):
                        raise ValueError("METI ITA value lies outside the declared month axis")
                    found[code] = tuple(
                        ActivityObservation(
                            code,
                            label,
                            month,
                            _number(row[i] if i < len(row) else None),
                            sheet.title,
                            f"{get_column_letter(i + 1)}{row_number}",
                        )
                        for i, month in enumerate(periods, 3)
                    )
            if len(found) != len(series):
                raise ValueError("METI ITA required item is missing")
            return tuple(point for code, _ in series for point in found[code])
        finally:
            workbook.close()
    except (
        IndexError,
        KeyError,
        StopIteration,
        ValueError,
        OSError,
        zipfile.BadZipFile,
        InvalidFileException,
    ) as exc:
        raise IndicatorsProviderError(
            "METI ITA workbook is not the declared monthly original index"
        ) from exc


def read_saved_activity_series(
    connection: sqlite3.Connection,
    *,
    source_id: str,
    published_on: date,
    cutoff: datetime,
    series_codes: Sequence[str] | None = None,
) -> dict[str, object]:
    """Read named item(s) from one fixed retained edition, without acquisition."""
    series: tuple[tuple[str, str], ...] = ACQUISITION_SERIES
    if series_codes is not None:
        if not series_codes or len(set(series_codes)) != len(series_codes):
            raise ValueError("METI ITA requires one or more unique series codes")
        try:
            series = tuple((code, RESEARCH_SERIES[code]) for code in series_codes)
        except KeyError as error:
            raise ValueError(f"unknown METI ITA research item: {error.args[0]}") from error
    if cutoff.utcoffset() is None or published_on > cutoff.astimezone(JST).date():
        raise ValueError("METI ITA requires a timezone-aware cutoff on or after publication")
    documents = tuple(
        read_documents(connection, source_id, request_key=published_on.isoformat(), cutoff=cutoff)
    )
    if not documents:
        raise ValueError("requested METI ITA publication has no retained receipt by the cutoff")
    (document,) = documents
    metadata = document.metadata
    landing_sha, published_raw, latest_raw = (
        metadata.get("landing_sha256"),
        metadata.get("published_at"),
        metadata.get("latest_month"),
    )
    if (
        document.source_url != DOWNLOAD
        or document.content_type != XLSX_TYPE
        or metadata.get("representation") != REPRESENTATION
        or metadata.get("landing_url") != LANDING
        or metadata.get("unit") != UNIT
        or metadata.get("first_month") != FIRST_MONTH.isoformat()
        or metadata.get("series") != [c for c, _ in ACQUISITION_SERIES]
        or not isinstance(landing_sha, str)
        or re.fullmatch(r"[0-9a-f]{64}", landing_sha) is None
        or not isinstance(published_raw, str)
        or not isinstance(latest_raw, str)
    ):
        raise ValueError("retained METI ITA document metadata differs")
    published_at, latest = datetime.fromisoformat(published_raw), date.fromisoformat(latest_raw)
    if (
        published_at.utcoffset() is None
        or published_at.astimezone(JST).date() != published_on
        or document.fetched_at.utcoffset() is None
        or not published_at <= document.fetched_at <= cutoff
        or not _validate_period(latest, published_at.astimezone(JST))
    ):
        raise ValueError("retained METI ITA publication or receipt clock differs")
    return {
        "source_id": source_id,
        "publisher": "経済産業省",
        "title": "第３次産業活動指数",
        "terms_url": TERMS,
        "published_on": published_on.isoformat(),
        "published_at": published_raw,
        "received_at": document.fetched_at.isoformat(),
        "cutoff": cutoff.isoformat(),
        "source_url": document.source_url,
        "body_sha256": hashlib.sha256(document.payload).hexdigest(),
        "landing_url": LANDING,
        "landing_sha256": landing_sha,
        "first_month": FIRST_MONTH.isoformat(),
        "latest_month": latest.isoformat(),
        "unit": UNIT,
        "points": [
            {**asdict(point), "observed_month": point.observed_month.isoformat()}
            for point in read_activity_series(document.payload, latest_month=latest, series=series)
        ],
    }


class MetiItaFoodDemandSource:
    spec = ProviderSpec(
        name="meti_ita_food_demand",
        all_history_start=FIRST_MONTH,
        retains_all_returned_periods=True,
    )

    def fetch_document(
        self,
        source: SourceDefinition,
        *,
        end: date,
        session: HttpSession,
        context: FetchContext | None = None,
    ) -> SourceDocument:
        if source.source_url != LANDING:
            raise IndicatorsProviderError("METI ITA landing identity changed")
        listing = fetch_bytes(
            session,
            LANDING,
            params=None,
            max_bytes=MAX_CSV_RESPONSE_BYTES,
            context=context,
            allow_redirects=False,
        )
        release = parse_latest_release(listing)
        if release.published_at.date() > end or release.published_at > datetime.now(UTC):
            raise IndicatorsProviderError(
                "latest METI ITA release is later than the requested date"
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
        read_activity_series(body, latest_month=release.latest_month)
        return SourceDocument(
            source_id=source.source_id,
            request_key=release.published_at.date().isoformat(),
            source_url=release.url,
            content_type=XLSX_TYPE,
            fetched_at=received_at,
            payload=body,
            metadata={
                "publisher": "経済産業省",
                "title": "第３次産業活動指数",
                "landing_url": LANDING,
                "landing_sha256": hashlib.sha256(listing).hexdigest(),
                "published_at": release.published_at.isoformat(),
                "latest_month": release.latest_month.isoformat(),
                "first_month": FIRST_MONTH.isoformat(),
                "series": [code for code, _ in ACQUISITION_SERIES],
                "unit": UNIT,
                "representation": REPRESENTATION,
                "terms_url": TERMS,
            },
        )
