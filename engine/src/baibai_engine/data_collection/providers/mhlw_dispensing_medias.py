"""National dispensing invoice volumes and fee totals, from one official MEDIAS edition."""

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
from openpyxl.utils.cell import get_column_letter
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
    "https://www.e-stat.go.jp/stat-search/files?cycle=1&cycle_facet=tclass1%3Atclass2"
    "&layout=dataset&page=1&tclass1=000001138467&tclass3val=0&toukei=00450482"
    "&tstat=000001138427"
)
# Electronic processing coverage was already near 100% in FY2018; older
# observations remain in the original but are not treated as one comparable series.
FIRST_MONTH = date(2018, 4, 1)
_RECEIPT_TITLE = (
    "【表Ⅰ-1】調剤医療費総額、処方箋枚数(受付回数)、処方箋１枚当たり調剤医療費（年齢階級別）"
)
_FEE_TITLE = "【表Ⅰ-3】調剤報酬別の内訳（総額）(全年齢)"
Cell = int | float | str | None


def _compact(value: object) -> str:
    return re.sub(r"\s+", "", normalize("NFKC", str(value if value is not None else "")))


def _fiscal_month(year: int, month: int) -> date:
    return date(year + int(month < 4), month, 1)


def _latest(body: bytes) -> tuple[date, date, str, str]:
    editions: list[tuple[date, date, str, str]] = []
    for article in parse_html(body.decode("utf-8-sig")).walk():
        if article.tag != "article":
            continue
        links = [node for node in article.walk() if node.tag == "a"]
        detail = [
            link for link in links if _compact(link.text()) == "1調剤医療費(電算処理分)の動向(上)"
        ]
        if not detail:
            continue
        label = _compact(article.text())
        fiscal_month = re.search(r"調査年月(\d{4})年度(\d{1,2})月", label)
        published = re.search(r"公開\(更新\)日(\d{4}-\d{2}-\d{2})", label)
        files = [
            match
            for link in links
            if (
                match := re.fullmatch(
                    r"/stat-search/file-download\?statInfId=(\d+)&fileKind=4",
                    link.attrs.get("href", ""),
                )
            )
        ]
        if not (
            "調剤医療費(電算処理分)の動向(月次版)" in label
            and fiscal_month
            and published
            and len(detail) == len(files) == 1
            and detail[0].attrs.get("data-value") == files[0][1]
        ):
            raise IndicatorsProviderError("MEDIAS monthly upper edition has no dated workbook")
        month = _fiscal_month(int(fiscal_month[1]), int(fiscal_month[2]))
        editions.append(
            (month, date.fromisoformat(published[1]), urljoin(LANDING, files[0][0]), files[0][1])
        )
    if not editions:
        raise IndicatorsProviderError("MEDIAS monthly upper edition missing")
    latest = max(editions)
    if sum(item[:2] == latest[:2] for item in editions) != 1:
        raise IndicatorsProviderError("ambiguous MEDIAS monthly upper edition")
    return latest


def _month_columns(rows: list[tuple[object, ...]], latest: date) -> dict[date, int]:
    columns: dict[date, int] = {}
    fiscal_year: int | None = None
    latest_fiscal_year = latest.year - int(latest.month < 4)
    edition_verified = False
    for index, (year_label, subtotal_label, month_label) in enumerate(
        zip(rows[4], rows[5], rows[6], strict=True)
    ):
        if match := re.fullmatch(r"(平成|令和)(元|\d+)年度", _compact(year_label)):
            year = (1988 if match[1] == "平成" else 2018) + (
                1 if match[2] == "元" else int(match[2])
            )
            if fiscal_year is not None and year < fiscal_year:
                raise ValueError("MEDIAS fiscal-year axis out of order")
            fiscal_year = year
            if (
                fiscal_year == latest_fiscal_year
                and _compact(subtotal_label) == f"4月~{latest.month}月"
            ):
                edition_verified = True
        month_match = re.fullmatch(r"(\d{1,2})月", _compact(month_label))
        if month_match is None:
            continue  # Annual and half-year subtotals have no monthly label.
        if fiscal_year is None:
            raise ValueError("MEDIAS monthly column lacks fiscal year")
        period = _fiscal_month(fiscal_year, int(month_match[1]))
        # The source places numeric zeros in not-yet-published months. They
        # are not observations from this edition, irrespective of cell value.
        if not FIRST_MONTH <= period <= latest:
            continue
        if period in columns:
            raise ValueError("duplicate MEDIAS monthly period")
        columns[period] = index
    previous: date | None = None
    for period in columns:
        if previous is not None and period != date(
            previous.year + int(previous.month == 12), previous.month % 12 + 1, 1
        ):
            raise ValueError("MEDIAS monthly periods not consecutive")
        previous = period
    if (
        not edition_verified
        or not columns
        or next(iter(columns)) != FIRST_MONTH
        or previous != latest
    ):
        raise ValueError("MEDIAS edition month or returned monthly coverage differs")
    return columns


def _amount(value: object) -> Cell:
    if value is None or value == "":
        return None
    if value in ("-", "－"):
        return str(value)
    if (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and isfinite(value)
        and value >= 0
    ):
        return value
    raise ValueError("invalid MEDIAS national amount")


def _read(body: bytes, latest: date) -> list[dict[str, object]]:
    try:
        book = load_workbook(BytesIO(body), read_only=True, data_only=True, keep_links=False)
        try:
            receipts = list(book["1-2"].iter_rows(max_row=62, values_only=True))
            fees = list(book["4"].iter_rows(max_row=17, values_only=True))
        finally:
            book.close()
        if (
            _compact(receipts[2][4]) != _compact(_RECEIPT_TITLE)
            or _compact(receipts[32][7]) != "処方箋枚数(万枚)"
            or "".join(_compact(receipts[row - 1][6]) for row in (20, 33, 41, 54, 62))
            != "電算処理分"
            or _compact(receipts[25][4]) + _compact(receipts[47][4]) != "総数"
            or _compact(fees[2][4]) != _compact(_FEE_TITLE)
            or _compact(fees[8][6]) != "技術料"
            or _compact(fees[16][6]) != "薬剤料"
            or sum(_compact(value) == "(単位:億円)" for value in fees[3]) != 1
        ):
            raise ValueError("MEDIAS national electronic count, fee or unit differs")
        columns = _month_columns(receipts, latest)
        if columns != _month_columns(fees, latest):
            raise ValueError("MEDIAS receipt and fee monthly columns differ")
        return [
            {
                "observed_month": period.isoformat(),
                "source_column": get_column_letter(index + 1),
                "prescription_receipts_10k": _amount(receipts[32][index]),
                "technical_fee_100m_yen": _amount(fees[8][index]),
                "drug_fee_100m_yen": _amount(fees[16][index]),
            }
            for period, index in columns.items()
        ]
    except (BadZipFile, InvalidFileException, KeyError, IndexError, ValueError) as exc:
        raise IndicatorsProviderError("invalid MEDIAS national monthly workbook") from exc


class MhlwDispensingMediasSource:
    spec = ProviderSpec(name="mhlw_dispensing_medias", retains_all_returned_periods=True)

    def fetch_document(
        self,
        source: SourceDefinition,
        *,
        end: date,
        session: HttpSession,
        context: FetchContext | None = None,
    ) -> SourceDocument:
        if source.source_url != LANDING:
            raise IndicatorsProviderError("wrong MEDIAS monthly source")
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
                "latest MEDIAS edition outside requested publication date"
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


def read_saved_dispensing_medias(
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
        raise ValueError("no retained MEDIAS monthly edition by the requested cutoff")
    month = date.fromisoformat(str(doc.metadata["latest_observed_month"]))
    return {
        "source_id": source_id,
        "publisher": "厚生労働省",
        "scope": "調剤MEDIAS・全国・全年齢・電算処理分",
        "latest_observed_month": month.isoformat(),
        "published_on": doc.request_key,
        "received_at": doc.fetched_at.isoformat(),
        "source_url": doc.source_url,
        "estat_metadata_url": doc.metadata["estat_metadata_url"],
        "body_sha256": hashlib.sha256(doc.payload).hexdigest(),
        "listing_sha256": doc.metadata["listing_sha256"],
        "series": {
            "prescription_receipts_10k": {"sheet": "1-2", "row": 33, "unit": "万枚"},
            "technical_fee_100m_yen": {"sheet": "4", "row": 9, "unit": "億円"},
            "drug_fee_100m_yen": {"sheet": "4", "row": 17, "unit": "億円"},
        },
        "missing_semantics": "null=原表空欄、-／－=原表記号、0=原表数値。未公表月の0は対象外。",
        "monthly": _read(doc.payload, month),
    }
