"""Cabinet Office consumer confidence, complete direct two-or-more-person SA edition."""

from __future__ import annotations

import hashlib
import re
import sqlite3
from datetime import UTC, date, datetime
from io import BytesIO
from itertools import islice
from math import isfinite
from unicodedata import normalize
from urllib.parse import quote
from zipfile import BadZipFile, ZipFile

from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException

from baibai_engine.data_collection.catalog import SourceDefinition
from baibai_engine.data_collection.provider_contracts import (
    MAX_WORKBOOK_CELLS,
    MAX_WORKBOOK_XML_BYTES,
    ProviderSpec,
)
from baibai_engine.data_collection.providers.html import parse_html
from baibai_engine.data_collection.receipts.native_sources.documents import (
    SourceDocument,
    SourceDocumentMetadata,
    read_documents,
    read_retained_document_receipts,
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

_LANDING_TITLE = "消費者態度指数、消費者意識指標の推移（季節調整値）"
LANDING = (
    "https://www.e-stat.go.jp/stat-search/files?layout=dataset&page=1"
    "&toukei=00100405&tstat=000001014549&query=" + quote(_LANDING_TITLE)
)
SHEET = "季節調整値(seasonally adjusted)"
_TITLE = (
    "Table 2 Consumer Confidence Index "
    "(Households of two or more persons, seasonally adjusted series)"
)
FIRST_MONTH = date(2004, 4, 1)
REQUEST_KEY = "history"
_CONTENT_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _compact(value: object) -> str:
    return re.sub(r"\s+", "", normalize("NFKC", str(value if value is not None else "")))


def _download(infid: str) -> str:
    return f"https://www.e-stat.go.jp/stat-search/file-download?statInfId={infid}&fileKind=0"


def _metadata_url(infid: str) -> str:
    return f"https://www.e-stat.go.jp/stat-search/files?layout=dataset&stat_infid={infid}"


def _latest(body: bytes) -> tuple[date, date, str]:
    editions: list[tuple[date, date, str, int]] = []
    detail_labels = (
        "長期時系列表",
        "1-1",
        "二人以上の世帯(消費者態度指数)",
        _compact(_LANDING_TITLE),
    )
    for article in parse_html(body.decode("utf-8-sig")).walk():
        if article.tag != "article":
            continue
        links = [node for node in article.walk() if node.tag == "a"]
        details = [
            link
            for link in links
            if tuple(
                _compact(node.text()) for node in link.walk() if node.has_class("stat-separator")
            )
            == detail_labels
        ]
        if not details:
            continue
        labels = [
            _compact(node.text())
            for node in article.walk()
            if node.tag == "li" and node.has_class("stat-resource_list-detail-item")
        ]
        period = re.search(
            r"/令和(元|\d+)年(?:\([^/]*\))?/(\d{1,2})月調査$",
            labels[1] if len(labels) >= 2 else "",
        )
        year = re.fullmatch(r"調査年月(\d{4})年", labels[2] if len(labels) >= 3 else "")
        publication = re.fullmatch(
            r"公開\(更新\)日(\d{4}-\d{2}-\d{2})", labels[3] if len(labels) >= 4 else ""
        )
        files = [
            match
            for link in links
            if link.attrs.get("data-file_type") == "EXCEL"
            and _compact(link.text()) == "EXCEL"
            and (
                match := re.fullmatch(
                    r"/stat-search/file-download\?statInfId=(\d{12})&fileKind=0",
                    link.attrs.get("href", ""),
                )
            )
        ]
        if not (
            len(labels) >= 4
            and labels[0] == "消費動向調査"
            and labels[1].startswith("消費動向調査/")
            and period
            and year
            and publication
            and len(details) == len(files) == 1
            and details[0].attrs.get("data-value") == files[0][1]
        ):
            raise IndicatorsProviderError("consumer confidence has no dated original workbook")
        calendar_year = 2018 + (1 if period[1] == "元" else int(period[1]))
        month = date(calendar_year, int(period[2]), 1)
        published_on = date.fromisoformat(publication[1])
        editions.append((month, published_on, files[0][1], int(year[1])))
    if not editions:
        raise IndicatorsProviderError("consumer confidence monthly SA workbook missing")
    latest = max(editions, key=lambda item: item[:2])
    if sum(item[:2] == latest[:2] for item in editions) != 1:
        raise IndicatorsProviderError("ambiguous consumer confidence monthly edition")
    # Archived entries can have erroneous survey year labels. Only the chosen
    # current edition is acquired; never fall back to an older one on mismatch.
    month, published_on, infid, reported_year = latest
    if month.year != reported_year or published_on < month.replace(day=15):
        raise IndicatorsProviderError("consumer confidence listing period differs")
    return month, published_on, infid


def _amount(value: object) -> int | float | str | None:
    if value is None or value == "":
        return None
    if isinstance(value, str) and value in ("***", "-", "－"):
        return value
    if (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and isfinite(value)
        and 0 <= value <= 100
    ):
        return value
    raise ValueError("invalid consumer confidence index")


def read_monthly_confidence(body: bytes, latest: date) -> list[dict[str, object]]:
    """Read only column E; the complete older quarterly original is retained, not spliced."""
    try:
        with ZipFile(BytesIO(body)) as archive:
            if sum(item.file_size for item in archive.infolist()) > MAX_WORKBOOK_XML_BYTES:
                raise ValueError("expanded consumer confidence workbook exceeds the existing limit")
        book = load_workbook(BytesIO(body), read_only=True, data_only=True, keep_links=False)
        try:
            if len(book.sheetnames) != 1 or book.sheetnames[0].strip() != SHEET:
                raise ValueError("consumer confidence worksheet differs")
            sheet = book[book.sheetnames[0]]
            rows = iter(sheet.iter_rows(max_col=5, values_only=True))
            headers = list(islice(rows, 6))
            if (
                len(headers) != 6
                or _compact(headers[2][0]) != _compact(_TITLE)
                or _compact(headers[4][4]) != "消費者態度指数"
                or _compact(headers[5][4]) != "ConsumerConfidenceIndex"
            ):
                raise ValueError("consumer confidence scope or headline differs")
            monthly: list[dict[str, object]] = []
            expected = FIRST_MONTH
            for number, cells in enumerate(rows, start=7):
                if number * 5 > MAX_WORKBOOK_CELLS:
                    raise ValueError("consumer confidence workbook exceeds the existing cell limit")
                code, _, month_label, _, value = cells
                match = re.fullmatch(r"(\d{4})00(0[1-9]|1[0-2])\2", str(code))
                if match is None:
                    if month_label is not None:
                        raise ValueError("consumer confidence period code differs")
                    continue
                month = date(int(match[1]), int(match[2]), 1)
                if month < FIRST_MONTH:
                    continue  # Earlier quarterly cells remain in the original only.
                if _compact(month_label) != f"{month.month}月":
                    raise ValueError("consumer confidence month label differs")
                if month != expected or month > latest:
                    raise ValueError("consumer confidence monthly coverage differs")
                monthly.append(
                    {
                        "observed_month": month.isoformat(),
                        "source_cell": f"E{number}",
                        "index": _amount(value),
                    }
                )
                expected = date(month.year + int(month.month == 12), month.month % 12 + 1, 1)
            if not monthly or monthly[-1]["observed_month"] != latest.isoformat():
                raise ValueError("consumer confidence edition month differs")
            return monthly
        finally:
            book.close()
    except (BadZipFile, InvalidFileException, KeyError, IndexError, ValueError) as exc:
        raise IndicatorsProviderError("invalid consumer confidence monthly workbook") from exc


class CaoConsumerConfidenceSource:
    spec = ProviderSpec(name="cao_consumer_confidence", retains_all_returned_periods=True)

    def fetch_document(
        self,
        source: SourceDefinition,
        *,
        end: date,
        session: HttpSession,
        context: FetchContext | None = None,
    ) -> SourceDocument:
        if source.source_url != LANDING:
            raise IndicatorsProviderError("wrong consumer confidence source")
        listing = fetch_bytes(
            session,
            LANDING,
            params=None,
            max_bytes=MAX_CSV_RESPONSE_BYTES,
            context=context,
            allow_redirects=False,
        )
        month, publication, infid = _latest(listing)
        if publication > min(end, datetime.now(JST).date()):
            raise IndicatorsProviderError(
                "latest consumer confidence edition outside requested publication date"
            )
        url = _download(infid)
        body = fetch_bytes(
            session,
            url,
            params=None,
            max_bytes=MAX_ZIP_RESPONSE_BYTES,
            context=context,
            allow_redirects=False,
        )
        received = datetime.now(UTC)
        read_monthly_confidence(body, month)
        return SourceDocument(
            source_id=source.source_id,
            request_key=REQUEST_KEY,
            source_url=url,
            fetched_at=received,
            payload=body,
            content_type=_CONTENT_TYPE,
            metadata={
                "published_on": publication.isoformat(),
                "latest_observed_month": month.isoformat(),
                "stat_infid": infid,
                "listing_url": LANDING,
                "estat_metadata_url": _metadata_url(infid),
            },
        )


def _edition(receipt: SourceDocumentMetadata) -> tuple[date, date, datetime]:
    month = date.fromisoformat(str(receipt.metadata["latest_observed_month"]))
    publication = date.fromisoformat(str(receipt.metadata["published_on"]))
    infid = str(receipt.metadata["stat_infid"])
    if (
        receipt.request_key != REQUEST_KEY
        or receipt.content_type != _CONTENT_TYPE
        or re.fullmatch(r"\d{12}", infid) is None
        or receipt.source_url != _download(infid)
        or receipt.metadata["estat_metadata_url"] != _metadata_url(infid)
        or month.day != 1
        or not month.replace(day=15) <= publication <= receipt.fetched_at.astimezone(JST).date()
    ):
        raise ValueError("retained consumer confidence edition identity differs")
    return month, publication, receipt.fetched_at


def read_saved_consumer_confidence(
    connection: sqlite3.Connection,
    *,
    source_id: str,
    published_on: date | None,
    cutoff: datetime,
) -> dict[str, object]:
    # Select an official edition before loading its one original. A belated
    # receipt of an older month must not supplant a newer observed month.
    eligible = []
    for receipt in read_retained_document_receipts(connection, source_id, cutoff=cutoff):
        month, publication, received = _edition(receipt)
        if published_on is None or publication == published_on:
            eligible.append((month, publication, received))
    if not eligible:
        raise ValueError("no retained consumer confidence edition by the requested cutoff")
    month, publication, received = max(eligible)
    doc = next(
        read_documents(connection, source_id, request_key=REQUEST_KEY, cutoff=received),
        None,
    )
    if doc is None or doc.fetched_at != received:
        raise ValueError("retained consumer confidence original receipt differs")
    return {
        "source_id": source_id,
        "request_key": REQUEST_KEY,
        "publisher": "内閣府",
        "scope": "消費動向調査・二人以上の世帯・季節調整値",
        "unit": "index",
        "latest_observed_month": month.isoformat(),
        "published_on": publication.isoformat(),
        "received_at": doc.fetched_at.isoformat(),
        "source_url": doc.source_url,
        "stat_infid": doc.metadata["stat_infid"],
        "estat_metadata_url": doc.metadata["estat_metadata_url"],
        "body_sha256": hashlib.sha256(doc.payload).hexdigest(),
        "sheet": SHEET,
        "missing_semantics": "null=原表空欄、***／-／－=原表記号、0=原表数値。",
        "monthly": read_monthly_confidence(doc.payload, month),
    }
