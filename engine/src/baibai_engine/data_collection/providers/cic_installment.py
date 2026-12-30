"""CIC's official installment-credit contract stocks with an explicit definition boundary."""

from __future__ import annotations

import hashlib
import re
import sqlite3
from collections.abc import Iterator
from datetime import UTC, date, datetime
from io import BytesIO
from unicodedata import normalize
from urllib.parse import urljoin
from zipfile import BadZipFile
from zoneinfo import ZoneInfo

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

LANDING = "https://www.cic.co.jp/company/statistics/installment/"
_ORIGIN = "https://www.cic.co.jp/"
_CURRENT_DEFINITION_FROM = 2025  # Earlier published footnotes say only three months.
_DEFINITION = "61日以上または3か月以上"
_COLS = ("comprehensive_active", "comprehensive_overdue", "individual_active", "individual_overdue")


def _fy(month: date) -> int:
    return month.year - (month.month < 4)


def _month(fiscal_year: int, index: int) -> date:
    return date(fiscal_year + (index >= 9), (index + 3) % 12 + 1, 20)


def _listing(body: bytes) -> tuple[date, dict[int, str]]:
    nodes = parse_html(body.decode("utf-8-sig")).walk()
    snapshots: set[date] = set()
    for section in nodes:
        if section.tag != "section":
            continue
        children = section.walk()
        if not any(n.tag == "h2" and n.text().strip() == "登録状況" for n in children):
            continue
        for node in children:
            if node.tag != "p" or not node.has_class("c-table__caption"):
                continue
            if match := re.fullmatch(
                r"\((\d{4})年(\d{1,2})月20日時点\)", normalize("NFKC", node.text().strip())
            ):
                snapshots.add(date(int(match[1]), int(match[2]), 20))
    if len(snapshots) != 1:
        raise IndicatorsProviderError("missing or ambiguous CIC registration snapshot date")
    links = {
        int(match[1]): urljoin(_ORIGIN, match[0])
        for node in nodes
        if node.tag == "a"
        and (match := re.fullmatch(r"/uploads/kappu(\d{4})\.xlsx", node.attrs.get("href", "")))
    }
    return snapshots.pop(), links


def _points(rows: list[list[object]], fiscal_year: int, *, latest: date) -> list[dict[str, object]]:
    # The annual workbooks have a fixed worksheet and explicit observation/measure labels.
    headers = {
        (2, 2): "【割賦登録状況】",
        (4, 6): f"{fiscal_year}年",
        (4, 15): f"{fiscal_year + 1}年",
        (6, 3): "包括クレジット登録情報件数",
        (6, 5): "万件",
        (7, 4): "割賦残債額有り件数",
        (8, 4): "異動情報件数",
        (9, 3): "個別クレジット登録情報件数",
        (10, 4): "割賦残債額有り件数",
        (11, 4): "異動情報件数",
        (31, 2): "*毎月20日時点のデータとなります。",
    }

    def cell(r: int, c: int) -> object:
        return rows[r - 1][c - 1]

    if any(normalize("NFKC", str(cell(r, c))) != label for (r, c), label in headers.items()):
        raise ValueError("wrong CIC installment registration table, scope or unit")
    if (
        fiscal_year < _CURRENT_DEFINITION_FROM
        or _DEFINITION not in normalize("NFKC", str(cell(32, 2)))
        or _fy(latest) != fiscal_year
    ):
        raise ValueError("CIC installment overdue definition or fiscal year differs")
    points: list[dict[str, object]] = []
    for index, column in enumerate(range(6, 18)):
        observed = _month(fiscal_year, index)
        if cell(5, column) != f"{observed.month}月度":
            raise ValueError("unexpected CIC observation month")
        amounts = [cell(row, column) for row in (7, 8, 10, 11)]
        if observed > latest:
            if any(amount is not None and amount != "" for amount in amounts):
                raise ValueError("CIC workbook contains observations beyond the portal month")
            continue
        counts: list[int] = []
        for amount in amounts:
            if not isinstance(amount, int) or isinstance(amount, bool) or amount < 0:
                raise ValueError("missing or invalid CIC contract count")
            counts.append(amount)
        if counts[1] > counts[0] or counts[3] > counts[2]:
            raise ValueError("CIC overdue count exceeds its active contract population")
        points.append(
            {"observed_at": observed.isoformat(), **dict(zip(_COLS, counts, strict=True))}
        )
    if not points or points[-1]["observed_at"] != latest.isoformat():
        raise ValueError("CIC workbook has no matching observation month")
    return points


def _read(body: bytes, fiscal_year: int, latest: date) -> list[dict[str, object]]:
    try:
        workbook = load_workbook(BytesIO(body), read_only=True, data_only=True, keep_links=False)
        try:
            sheet = workbook["割賦登録状況"]
            rows = [
                list(row)
                for row in sheet.iter_rows(min_row=1, max_row=32, max_col=17, values_only=True)
            ]
        finally:
            workbook.close()
        return _points(rows, fiscal_year, latest=latest)
    except (BadZipFile, InvalidFileException, KeyError, IndexError, ValueError) as exc:
        raise IndicatorsProviderError("invalid CIC installment workbook") from exc


class CicInstallmentSource:
    spec = ProviderSpec(name="cic_installment", retains_all_returned_periods=True)

    def fetch_documents(
        self,
        source: SourceDefinition,
        *,
        end: date,
        session: HttpSession,
        context: FetchContext | None = None,
    ) -> Iterator[SourceDocument]:
        if source.source_url != LANDING:
            raise IndicatorsProviderError("wrong CIC installment source")
        body = fetch_bytes(
            session,
            LANDING,
            params=None,
            max_bytes=MAX_CSV_RESPONSE_BYTES,
            context=context,
            allow_redirects=False,
        )
        observed, links = _listing(body)
        if observed > min(end, datetime.now(ZoneInfo("Asia/Tokyo")).date()):
            raise IndicatorsProviderError("CIC portal observation after requested date")
        current = _fy(observed)
        if current < _CURRENT_DEFINITION_FROM:
            raise IndicatorsProviderError("CIC current overdue definition unavailable")
        # A current and preceding fiscal year are sufficient for same-month YoY.
        for year in range(max(_CURRENT_DEFINITION_FROM, current - 1), current + 1):
            url = links.get(year)
            if url is None:
                raise IndicatorsProviderError("CIC fiscal-year workbook missing")
            payload = fetch_bytes(
                session,
                url,
                params=None,
                max_bytes=MAX_ZIP_RESPONSE_BYTES,
                context=context,
                allow_redirects=False,
            )
            received = datetime.now(UTC)
            latest = observed if year == current else date(year + 1, 3, 20)
            _read(payload, year, latest)
            yield SourceDocument(
                source_id=source.source_id,
                request_key=f"FY{year}",
                source_url=url,
                fetched_at=received,
                payload=payload,
                content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                metadata={
                    "fiscal_year": year,
                    "latest_observed_at": latest.isoformat(),
                    "portal_observed_at": observed.isoformat(),
                    "listing_url": LANDING,
                },
            )


def read_saved_installment(
    connection: sqlite3.Connection, *, source_id: str, fiscal_year: int, cutoff: datetime
) -> dict[str, object]:
    doc = next(
        read_documents(connection, source_id, request_key=f"FY{fiscal_year}", cutoff=cutoff),
        None,
    )
    if doc is None:
        raise ValueError("no retained CIC fiscal-year workbook by the requested cutoff")
    latest = date.fromisoformat(str(doc.metadata["latest_observed_at"]))
    return {
        "source_id": source_id,
        "publisher": "CIC（割賦販売法の指定信用情報機関）",
        "scope": "加盟業者の個人向け割賦販売等の残債1円以上の契約",
        "overdue_definition": _DEFINITION,
        "unit": "万件",
        "fiscal_year": fiscal_year,
        "latest_observed_at": latest.isoformat(),
        "portal_observed_at": doc.metadata["portal_observed_at"],
        "received_at": doc.fetched_at.isoformat(),
        "source_url": doc.source_url,
        "body_sha256": hashlib.sha256(doc.payload).hexdigest(),
        "points": _read(doc.payload, fiscal_year, latest),
    }
