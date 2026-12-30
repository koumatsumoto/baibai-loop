"""METI production statistics: retain one workbook and read two exact plastic-film products."""

from __future__ import annotations

import hashlib
import re
import sqlite3
from datetime import UTC, date, datetime
from io import BytesIO
from math import isfinite
from unicodedata import normalize
from urllib.parse import urljoin
from zipfile import BadZipFile

from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException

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
from baibai_engine.primitives.time import JST

LANDING = (
    "https://www.e-stat.go.jp/stat-search/files?cycle=1&layout=dataset&page=1"
    "&tclass1=000001063661&toukei=00550205&tstat=000001063655"
)
_SHEET = "6210"
_PRODUCTS = {
    "0102": ("プラスチック製包装用フィルム(軟質製品)", 6, ("G", "H", "I", "J")),
    "0103": ("プラスチック製ラミネートフィルム(軟質製品)", 10, ("K", "L", "M", "N")),
}
_FIELDS = {
    "production_t": ("生産数量", "t"),
    "sales_t": ("販売数量", "t"),
    "sales_thousand_yen": ("販売金額", "千円"),
    "inventory_t": ("月末在庫数量", "t"),
}


def _compact(value: object) -> str:
    return re.sub(r"\s+", "", normalize("NFKC", str(value if value is not None else "")))


def _latest(body: bytes) -> tuple[date, date, str, str]:
    editions: list[tuple[date, date, str, str]] = []
    for article in parse_html(body.decode("utf-8-sig")).walk():
        if article.tag != "article":
            continue
        links = [node for node in article.walk() if node.tag == "a"]
        detail = [
            link
            for link in links
            if re.fullmatch(
                r"経済産業省生産動態統計\(令和\d+年\d{1,2}月\)共通集計表",
                _compact(link.text()),
            )
        ]
        if not detail:
            continue
        label = _compact(article.text())
        month = re.search(r"調査年月(\d{4})年(\d{1,2})月", label)
        published = re.search(r"公開\(更新\)日(\d{4}-\d{2}-\d{2})", label)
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
            raise IndicatorsProviderError("METI production edition has no matching dated workbook")
        observed = date(int(month[1]), int(month[2]), 1)
        title_month = re.search(r"令和(\d+)年(\d{1,2})月", _compact(detail[0].text()))
        if title_month is None or (2018 + int(title_month[1]), int(title_month[2])) != (
            observed.year,
            observed.month,
        ):
            raise IndicatorsProviderError("METI production listing period differs")
        editions.append(
            (
                observed,
                date.fromisoformat(published[1]),
                urljoin(LANDING, files[0][0]),
                files[0][1],
            )
        )
    if not editions:
        raise IndicatorsProviderError("METI production edition missing")
    latest = max(editions)
    if sum(item[:2] == latest[:2] for item in editions) != 1:
        raise IndicatorsProviderError("ambiguous METI production edition")
    return latest


def _amount(value: object) -> int | float | str | None:
    # Public source distinguishes suppressed (X), not surveyed (***), and numeric zero.
    if value is None or value == "":
        return None
    if value in ("X", "***"):
        return str(value)
    if isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value):
        return value
    raise ValueError("invalid METI production quantity or value")


def _rows(rows: list[tuple[object, ...]], latest: date) -> dict[str, object]:
    for label, first, _ in _PRODUCTS.values():
        for column, (heading, unit) in enumerate(_FIELDS.values(), first):
            if (
                _compact(rows[2][column]) != _compact(label)
                or _compact(rows[4][column]) != heading
                or _compact(rows[6][column]) != unit
            ):
                raise ValueError("METI 6210 product, item or unit differs")
    annual: list[dict[str, object]] = []
    monthly: list[dict[str, object]] = []
    months: list[date] = []
    years: list[int] = []
    for sheet_row, row in enumerate(rows[8:], 9):
        code = _compact(row[0])
        label = _compact(row[1])
        selected = row[6:14]
        if not code and not label and all(cell is None or cell == "" for cell in selected):
            continue
        match = re.fullmatch(r"(\d{4})00(\d{2})(\d{2})", code)
        if match is None or match[2] != match[3]:
            raise ValueError("invalid METI production time-axis code")
        year, month = int(match[1]), int(match[2])
        point: dict[str, object] = {
            "time_code": code,
            "sheet_row": sheet_row,
            "products": {
                product: dict(
                    zip(
                        _FIELDS,
                        (_amount(row[c]) for c in range(first, first + 4)),
                        strict=True,
                    )
                )
                for product, (_, first, _) in _PRODUCTS.items()
            },
        }
        if month == 0:
            if (
                not re.match(rf"{year}年(?:\(|$)", label)
                or (year == latest.year and latest.month != 12)
                or year > latest.year
            ):
                raise ValueError("METI production annual period differs")
            if years and year != years[-1] + 1:
                raise ValueError("METI production annual periods not consecutive")
            years.append(year)
            point["calendar_year"] = year
            annual.append(point)
        else:
            observed = date(year, month, 1)
            if not re.match(rf"{year}年0?{month}月", label) or observed > latest:
                raise ValueError("METI production monthly period differs")
            if months and observed != date(
                months[-1].year + (months[-1].month == 12), months[-1].month % 12 + 1, 1
            ):
                raise ValueError("METI production monthly periods not consecutive")
            months.append(observed)
            point["observed_month"] = observed.isoformat()
            monthly.append(point)
    if len(months) != 25 or months[-1] != latest or len(years) != 5:
        raise ValueError("METI production rolling publication window differs")
    return {
        "sheet": _SHEET,
        "products": {
            code: {"label": label, "columns": dict(zip(_FIELDS, columns, strict=True))}
            for code, (label, _, columns) in _PRODUCTS.items()
        },
        "units": {key: unit for key, (_, unit) in _FIELDS.items()},
        "annual": annual,
        "monthly": monthly,
    }


def _read(body: bytes, latest: date) -> dict[str, object]:
    try:
        book = load_workbook(BytesIO(body), read_only=True, data_only=True, keep_links=False)
        try:
            rows = list(book[_SHEET].iter_rows(max_col=14, values_only=True))
            return _rows(rows, latest)
        finally:
            book.close()
    except (BadZipFile, InvalidFileException, KeyError, IndexError, ValueError) as exc:
        raise IndicatorsProviderError("invalid METI plastic film production workbook") from exc


class MetiPlasticFilmSource:
    spec = ProviderSpec(name="meti_plastic_film", retains_all_returned_periods=True)

    def fetch_document(
        self,
        source: SourceDefinition,
        *,
        end: date,
        session: HttpSession,
        context: FetchContext | None = None,
    ) -> SourceDocument:
        if source.source_url != LANDING:
            raise IndicatorsProviderError("wrong e-Stat METI production source")
        listing = fetch_bytes(
            session,
            LANDING,
            params=None,
            max_bytes=MAX_CSV_RESPONSE_BYTES,
            context=context,
            allow_redirects=False,
        )
        month, publication, url, infid = _latest(listing)
        if publication > min(end, datetime.now(JST).date()) or publication.replace(day=1) <= month:
            raise IndicatorsProviderError(
                "latest METI production edition outside requested publication date"
            )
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
            request_key=publication.isoformat(),
            source_url=url,
            fetched_at=received,
            payload=body,
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            metadata={
                "latest_observed_month": month.isoformat(),
                "listing_url": LANDING,
                "listing_sha256": hashlib.sha256(listing).hexdigest(),
                "estat_metadata_url": (
                    f"https://www.e-stat.go.jp/stat-search/files?layout=dataset&stat_infid={infid}"
                ),
            },
        )


def read_saved_plastic_film(
    connection: sqlite3.Connection,
    *,
    source_id: str,
    published_on: date,
    cutoff: datetime,
) -> dict[str, object]:
    doc = next(
        read_documents(connection, source_id, request_key=published_on.isoformat(), cutoff=cutoff),
        None,
    )
    if doc is None:
        raise ValueError("no retained METI plastic film edition by the requested cutoff")
    month = date.fromisoformat(str(doc.metadata["latest_observed_month"]))
    return {
        "source_id": source_id,
        "publisher": "経済産業省",
        "scope": "生産動態統計・製品時系列表、6210の包装用・ラミネートフィルム（軟質製品）",
        "latest_observed_month": month.isoformat(),
        "published_on": doc.request_key,
        "received_at": doc.fetched_at.isoformat(),
        "source_url": doc.source_url,
        "estat_metadata_url": doc.metadata["estat_metadata_url"],
        "body_sha256": hashlib.sha256(doc.payload).hexdigest(),
        "listing_sha256": doc.metadata["listing_sha256"],
        "missing_semantics": (
            "X=秘匿、***=調査なし、null=原表空欄、0=原表数値（単位未満・実績なしを含む）"
        ),
        **_read(doc.payload, month),
    }
