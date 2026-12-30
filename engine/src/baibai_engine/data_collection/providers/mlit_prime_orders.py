"""MLIT's received public/private prime-contract values, from the same monthly edition."""

from __future__ import annotations

import hashlib
import re
import sqlite3
from collections.abc import Sequence
from datetime import UTC, date, datetime
from math import isfinite
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

import xlrd

from baibai_engine.data_collection.catalog import SourceDefinition
from baibai_engine.data_collection.provider_contracts import ProviderSpec
from baibai_engine.data_collection.providers.html import parse_html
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

LANDING = (
    "https://www.e-stat.go.jp/stat-search/files?cycle=1&layout=dataset&page=1"
    "&tclass1=000001168706&tclass2=000001168707&toukei=00600130&tstat=000001015811"
)
_PUBLIC = "公共機関からの受注工事"
_PRIVATE = "民間等からの受注工事"
_DEFAULT_SERIES = ("public", "private")
_CIVIL = ("土木工事", "", "")
_BUILDING = ("建築工事・", "建築設備", "工事")
_MACHINERY = ("機械装置等", "工事", "")
# These names identify exact columns of the retained table, not other MLIT series.
_COLUMNS: dict[str, tuple[int, str, tuple[str, ...]]] = {
    "public": (9, _PUBLIC, ()),
    "private": (13, _PRIVATE, ()),
    "public-civil": (10, f"{_PUBLIC}／土木工事", _CIVIL),
    "public-building": (11, f"{_PUBLIC}／建築工事・建築設備工事", _BUILDING),
    "public-machinery": (12, f"{_PUBLIC}／機械装置等工事", _MACHINERY),
    "private-civil": (14, f"{_PRIVATE}／土木工事", _CIVIL),
    "private-building": (15, f"{_PRIVATE}／建築工事・建築設備工事", _BUILDING),
    "private-machinery": (16, f"{_PRIVATE}／機械装置等工事", _MACHINERY),
}


def _select_series(series_codes: Sequence[str] | None) -> tuple[str, ...]:
    if series_codes is None:
        return _DEFAULT_SERIES
    if not series_codes or len(set(series_codes)) != len(series_codes):
        raise ValueError("MLIT prime-orders requires one or more unique series codes")
    for code in series_codes:
        if code not in _COLUMNS:
            raise ValueError(f"unknown MLIT prime-orders research column: {code}")
    return tuple(series_codes)


def _latest(body: bytes) -> tuple[date, date, str]:
    editions = []
    for row in parse_html(body.decode("utf-8-sig")).walk():
        if row.tag != "article":
            continue
        links = [node for node in row.walk() if node.tag == "a"]
        detail = [link for link in links if link.text().strip() == "受注高時系列"]
        if not detail:
            continue
        label = row.text()
        month = re.search(r"調査年月\s*(\d{4})年(\d{1,2})月", label)
        published = re.search(r"公開（更新）日\s*(\d{4}-\d{2}-\d{2})", label)
        files = [
            match
            for link in links
            if (
                match := re.fullmatch(
                    r"/stat-search/file-download\?statInfId=(\d+)&fileKind=0",
                    link.attrs.get("href", ""),
                )
            )
        ]
        if not (
            month
            and published
            and len(detail) == len(files) == 1
            and detail[0].attrs.get("data-value") == files[0][1]
        ):
            raise IndicatorsProviderError(
                "e-Stat prime-orders edition has no matching dated workbook"
            )
        editions.append(
            (
                date(int(month[1]), int(month[2]), 1),
                date.fromisoformat(published[1]),
                urljoin(LANDING, files[0][0]),
            )
        )
    if not editions:
        raise IndicatorsProviderError("e-Stat prime-orders edition missing")
    latest = max(editions)
    if sum(item[:2] == latest[:2] for item in editions) != 1:
        raise IndicatorsProviderError("ambiguous e-Stat prime-orders edition")
    return latest


def _points(
    rows: list[list[object]], latest: date, *, series: tuple[str, ...] = _DEFAULT_SERIES
) -> list[dict[str, object]]:
    expected = {
        (1, 0): "Ⅰ．受注高",
        (2, 1): "Ⅰ－１．工事種類別受注高時系列表",
        (2, 19): "（単位：百万円）",
        (4, 5): "元請受注高",
        (5, 9): _PUBLIC,
        (5, 13): _PRIVATE,
    }
    if any(rows[i][j] != value for (i, j), value in expected.items()):
        raise ValueError("not MLIT table I-1 nominal prime orders in million yen")
    columns = {code: _COLUMNS[code][0] for code in dict.fromkeys((*_DEFAULT_SERIES, *series))}
    for code in series:
        column, _, headers = _COLUMNS[code]
        if headers and tuple(rows[i][column] for i in (6, 7, 8)) != headers:
            raise ValueError("not MLIT table I-1 requested work-type column")
    points: list[dict[str, object]] = []
    year: int | None = None
    prev: date | None = None
    for rownum, row in enumerate(rows[7:], 8):
        label = str(row[0]).strip()
        if label.startswith("注") or "対前年" in label:
            break
        match = re.fullmatch(r"(?:令和(\d+|元)年\s*)?(\d{1,2})月", label)
        if not match:  # Fiscal-year totals, quarters and year-to-date amounts are not observations.
            continue
        if match[1]:
            year = 2018 + (1 if match[1] == "元" else int(match[1]))
        if year is None:
            raise ValueError("unidentified calendar year")
        observed = date(year, int(match[2]), 1)
        if prev and observed != date(prev.year + (prev.month == 12), prev.month % 12 + 1, 1):
            raise ValueError("unidentified or repeated monthly row")
        prev = observed
        if observed > latest:
            if any(row[j] != "" for j in columns.values()):
                raise ValueError("published observations beyond advertised edition")
            continue
        values: dict[str, float | int | None] = {}
        for code, column in columns.items():
            cell = row[column]
            if cell == "":
                values[code] = None
            elif isinstance(cell, (float, int)) and not isinstance(cell, bool) and isfinite(cell):
                values[code] = cell
            else:
                raise ValueError("invalid nominal prime-order cell")
        if observed == latest and all(values[code] is None for code in _DEFAULT_SERIES):
            raise ValueError("declared latest month contains only future placeholder cells")
        points.append(
            {
                "observed_month": observed.isoformat(),
                "sheet_row": rownum,
                **{code: values[code] for code in series},
            }
        )
    if not points or points[-1]["observed_month"] != latest.isoformat():
        raise ValueError("workbook period differs from the requested edition")
    return points


def _read(
    body: bytes, latest: date, *, series: tuple[str, ...] = _DEFAULT_SERIES
) -> list[dict[str, object]]:
    try:
        with xlrd.open_workbook(file_contents=body, on_demand=True) as book:
            sheet = book.sheet_by_name("jyucyu")
            rows = [sheet.row_values(i) for i in range(sheet.nrows)]
            columns = {_COLUMNS[code][0] for code in (*_DEFAULT_SERIES, *series)}
            for i in range(7, sheet.nrows):
                for j in columns:
                    if sheet.cell_type(i, j) in (
                        xlrd.XL_CELL_ERROR,
                        xlrd.XL_CELL_BOOLEAN,
                        xlrd.XL_CELL_DATE,
                    ):
                        rows[i][j] = "non-amount cell"
            return _points(rows, latest, series=series)
    except (xlrd.XLRDError, IndexError, ValueError) as exc:
        raise IndicatorsProviderError("invalid MLIT table I-1 workbook") from exc


class MlitPrimeOrdersSource:
    # The publisher rolls the workbook's window; it is not a fixed all-history series.
    spec = ProviderSpec(name="mlit_prime_orders")

    def fetch_document(
        self,
        source: SourceDefinition,
        *,
        end: date,
        session: HttpSession,
        context: FetchContext | None = None,
    ) -> SourceDocument:
        if source.source_url != LANDING:
            raise IndicatorsProviderError("wrong e-Stat collection for MLIT orders")
        listing = fetch_bytes(
            session,
            LANDING,
            params=None,
            max_bytes=MAX_CSV_RESPONSE_BYTES,
            context=context,
            allow_redirects=False,
        )
        month, published, url = _latest(listing)
        if (
            published > min(end, datetime.now(ZoneInfo("Asia/Tokyo")).date())
            or published.replace(day=1) <= month
        ):
            raise IndicatorsProviderError("latest MLIT edition outside requested publication date")
        body = fetch_bytes(
            session,
            url,
            params=None,
            max_bytes=MAX_ZIP_RESPONSE_BYTES,
            context=context,
            allow_redirects=False,
        )
        received = datetime.now(UTC)
        _read(body, month)
        return SourceDocument(
            source_id=source.source_id,
            request_key=published.isoformat(),
            source_url=url,
            fetched_at=received,
            payload=body,
            content_type="application/vnd.ms-excel",
            metadata={"latest_month": month.isoformat(), "listing_url": LANDING},
        )


def read_saved_prime_orders(
    connection: sqlite3.Connection,
    *,
    source_id: str,
    published_on: date,
    cutoff: datetime,
    series_codes: Sequence[str] | None = None,
) -> dict[str, object]:
    series = _select_series(series_codes)
    doc = next(
        read_documents(connection, source_id, request_key=published_on.isoformat(), cutoff=cutoff),
        None,
    )
    if doc is None:
        raise ValueError("no retained MLIT prime-orders edition by the requested cutoff")
    month = date.fromisoformat(str(doc.metadata["latest_month"]))
    return {
        "source_id": source_id,
        "publisher": "国土交通省",
        "table": "Ⅰ－１．工事種類別受注高時系列表",
        "scope": "全国・元請受注高（名目・季節調整なし）",
        "unit": "百万円",
        "sheet": "jyucyu",
        "columns": {code: _COLUMNS[code][1] for code in series},
        "latest_month": month.isoformat(),
        "published_on": doc.request_key,
        "received_at": doc.fetched_at.isoformat(),
        "source_url": doc.source_url,
        "body_sha256": hashlib.sha256(doc.payload).hexdigest(),
        "points": (
            _read(doc.payload, month)
            if series_codes is None
            else _read(doc.payload, month, series=series)
        ),
    }
