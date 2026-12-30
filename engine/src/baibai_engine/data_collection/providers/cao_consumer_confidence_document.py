"""Read the retained direct Cabinet Office confidence workbook without acquisition."""

from __future__ import annotations

import hashlib
import re
import sqlite3
from datetime import date, datetime
from io import BytesIO
from itertools import islice
from math import isfinite
from unicodedata import normalize
from urllib.parse import quote
from zipfile import BadZipFile, ZipFile

from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException

from baibai_engine.data_collection.provider_contracts import (
    MAX_WORKBOOK_CELLS,
    MAX_WORKBOOK_XML_BYTES,
)
from baibai_engine.data_collection.receipts.native_sources.documents import (
    SourceDocument,
    SourceDocumentMetadata,
    read_documents,
    read_retained_document_receipts,
)
from baibai_engine.primitives.time import JST

LANDING_TITLE = "消費者態度指数、消費者意識指標の推移（季節調整値）"
LANDING = (
    "https://www.e-stat.go.jp/stat-search/files?layout=dataset&page=1"
    "&toukei=00100405&tstat=000001014549&query=" + quote(LANDING_TITLE)
)
SHEET = "季節調整値(seasonally adjusted)"
TITLE = (
    "Table 2 Consumer Confidence Index "
    "(Households of two or more persons, seasonally adjusted series)"
)
FIRST_MONTH = date(2004, 4, 1)
REQUEST_KEY = "history"
CONTENT_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def compact_label(value: object) -> str:
    return re.sub(r"\s+", "", normalize("NFKC", str(value if value is not None else "")))


def download_url(infid: str) -> str:
    return f"https://www.e-stat.go.jp/stat-search/file-download?statInfId={infid}&fileKind=0"


def metadata_url(infid: str) -> str:
    return f"https://www.e-stat.go.jp/stat-search/files?layout=dataset&stat_infid={infid}"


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
                or compact_label(headers[2][0]) != compact_label(TITLE)
                or compact_label(headers[4][4]) != "消費者態度指数"
                or compact_label(headers[5][4]) != "ConsumerConfidenceIndex"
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
                if compact_label(month_label) != f"{month.month}月":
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
        raise ValueError("invalid consumer confidence monthly workbook") from exc


def _edition(receipt: SourceDocumentMetadata) -> tuple[date, date, datetime]:
    month = date.fromisoformat(str(receipt.metadata["latest_observed_month"]))
    publication = date.fromisoformat(str(receipt.metadata["published_on"]))
    infid = str(receipt.metadata["stat_infid"])
    if (
        receipt.request_key != REQUEST_KEY
        or receipt.content_type != CONTENT_TYPE
        or re.fullmatch(r"\d{12}", infid) is None
        or receipt.source_url != download_url(infid)
        or receipt.metadata["estat_metadata_url"] != metadata_url(infid)
        or month.day != 1
        or not month.replace(day=15) <= publication <= receipt.fetched_at.astimezone(JST).date()
    ):
        raise ValueError("retained consumer confidence edition identity differs")
    return month, publication, receipt.fetched_at


def select_retained_consumer_confidence_edition(
    connection: sqlite3.Connection,
    *,
    source_id: str,
    cutoff: datetime,
    published_on: date | None = None,
    published_through: date | None = None,
) -> tuple[date, date, datetime] | None:
    """Choose one original by observation month, official publication and actual receipt."""
    eligible = []
    for receipt in read_retained_document_receipts(connection, source_id, cutoff=cutoff):
        month, publication, received = _edition(receipt)
        if (published_on is None or publication == published_on) and (
            published_through is None or publication <= published_through
        ):
            eligible.append((month, publication, received))
    return max(eligible, default=None)


def read_selected_consumer_confidence_document(
    connection: sqlite3.Connection,
    *,
    source_id: str,
    received: datetime,
) -> SourceDocument:
    doc = next(
        read_documents(connection, source_id, request_key=REQUEST_KEY, cutoff=received),
        None,
    )
    if doc is None or doc.fetched_at != received:
        raise ValueError("retained consumer confidence original receipt differs")
    return doc


def read_saved_consumer_confidence(
    connection: sqlite3.Connection,
    *,
    source_id: str,
    published_on: date | None,
    cutoff: datetime,
) -> dict[str, object]:
    # A belated receipt of an older month must not supplant a newer observed month.
    selected = select_retained_consumer_confidence_edition(
        connection, source_id=source_id, published_on=published_on, cutoff=cutoff
    )
    if selected is None:
        raise ValueError("no retained consumer confidence edition by the requested cutoff")
    month, publication, received = selected
    doc = read_selected_consumer_confidence_document(
        connection, source_id=source_id, received=received
    )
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
