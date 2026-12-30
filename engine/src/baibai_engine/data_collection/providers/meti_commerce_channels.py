"""METI advance commerce statistics: read exact selected retail-channel tables."""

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
    "https://www.e-stat.go.jp/stat-search/files?cycle_facet=tclass1&layout=dataset"
    "&result_back=1&tclass2val=0&toukei=00550030"
)
_TOTAL = ("G", "total_sales", "商品販売額")
_ESTABLISHMENTS = ("establishments", "店舗数")
_TABLES: dict[str, tuple[str, str, tuple[tuple[str, str, str], ...]]] = {
    "drugstores": (
        "DB_Table15",
        "第15表 ドラッグストア商品別販売額等及び前年（度、同期、同月）比増減率",
        (
            _TOTAL,
            ("H", "dispensing_pharmaceuticals", "調剤医薬品"),
            ("I", "otc_pharmaceuticals", "ＯＴＣ医薬品"),
            ("J", "health_care_nursing_baby", "ヘルスケア用品（衛生用品）・介護・ベビー"),
            ("K", "health_foods", "健康食品"),
            ("L", "beauty_care", "ビューティケア（化粧品・小物）"),
            ("M", "toiletry", "トイレタリー"),
            ("N", "household_daily_pet", "家庭用品・日用消耗品・ペット用品"),
            ("O", "food", "食品"),
            ("P", "other", "その他"),
            ("Q", *_ESTABLISHMENTS),
        ),
    ),
    "home_centers": (
        "DB_Table18",
        "第18表 ホームセンター商品別販売額等及び前年（度、同期、同月）比増減率",
        (
            _TOTAL,
            ("H", "diy_tools_materials", "ＤＩＹ用具・素材"),
            ("I", "electric", "電気"),
            ("J", "interiors", "インテリア"),
            ("K", "household_daily", "家庭用品・日用品"),
            ("L", "gardening_exteriors", "園芸・エクステリア"),
            ("M", "pet", "ペット・ペット用品"),
            ("N", "car_outdoor", "カー用品・アウトドア"),
            ("O", "office_hobby", "オフィス・カルチャー"),
            ("P", "other", "その他"),
            ("Q", *_ESTABLISHMENTS),
        ),
    ),
    "large_electronics_retailers": (
        "DB_Table12",
        "第12表 家電大型専門店商品別販売額等及び前年（度、同期、同月）比増減率",
        (
            _TOTAL,
            ("H", "audio_visual_appliances", "ＡＶ家電"),
            ("K", "information_appliances", "情報家電"),
            ("L", "information_appliances_main_units", "情報家電本体"),
            ("M", "information_appliances_peripherals", "情報家電周辺機器"),
            ("N", "communication_appliances", "通信家電"),
            ("P", "home_electric_appliances", "生活家電"),
            ("T", "seasonal_appliances", "季節家電"),
            ("V", "housing_equipment_appliances", "住宅設備家電"),
            ("X", *_ESTABLISHMENTS),
        ),
    ),
}
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_AMOUNT_HEADING = "Sales value & Number of establishments"
_YOY_HEADING = (
    "The percentage change from the same month/term of the previous year "
    "which is calculated using the linked coefficient to adjust for discrepancies.(%)"
)
Cell = int | float | str | None
ReportedRows = dict[str, tuple[str, str, int, dict[str, Cell]]]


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
            if re.fullmatch(r"商業動態統計速報\(\d{4}年\d{1,2}月分\)", _compact(link.text()))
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
            raise IndicatorsProviderError("METI commerce advance edition has no dated workbook")
        observed = date(int(month[1]), int(month[2]), 1)
        if _compact(detail[0].text()) != f"商業動態統計速報({observed.year}年{observed.month}月分)":
            raise IndicatorsProviderError("METI commerce listing period differs")
        editions.append(
            (
                observed,
                date.fromisoformat(published[1]),
                urljoin(LANDING, files[0][0]),
                files[0][1],
            )
        )
    if not editions:
        raise IndicatorsProviderError("METI commerce advance edition missing")
    latest = max(editions)
    if sum(item[:2] == latest[:2] for item in editions) != 1:
        raise IndicatorsProviderError("ambiguous METI commerce advance edition")
    return latest


def _amount(value: object) -> Cell:
    if value is None or value == "":
        return None
    if value in ("X", "***"):
        return str(value)
    if isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value):
        return value
    raise ValueError("invalid METI commerce amount or change rate")


def _period(row: tuple[object, ...], latest: date) -> tuple[str, str] | None:
    code, label, term, year_text = map(_compact, row[:4])
    match = re.fullmatch(r"(\d{4})(\d{2})(\d{2})(\d{2})", code)
    if match is None:
        raise ValueError("invalid METI commerce time-axis code")
    year, fiscal, first, last = map(int, match.groups())
    if year_text != str(year):
        raise ValueError("METI commerce year differs")
    if first == last == 0 and (fiscal, term, label) in (
        (0, "C.Y.", f"{year}年"),
        (10, "F.Y.", f"{year}年度"),
    ):
        # Annual and fiscal rows remain in the retained workbook.
        return None
    if fiscal != 0 or not 1 <= first <= last <= 12 or date(year, last, 1) > latest:
        raise ValueError("invalid METI commerce observation period")
    if first == last and term == _MONTHS[first - 1] and label == f"{year}年{first}月":
        return ("monthly", date(year, first, 1).isoformat())
    if (
        first in (1, 4, 7, 10)
        and last == first + 2
        and term == f"Q{(first - 1) // 3 + 1}"
        and label == f"{year}年{first}~{last}月"
    ):
        return ("quarterly", f"{year}-{term}")
    raise ValueError("METI commerce month or quarter differs")


def _rows(
    rows: list[tuple[object, ...]],
    sheet: str,
    title: str,
    columns: tuple[tuple[str, str, str], ...],
    latest: date,
) -> dict[str, object]:
    indices = tuple(ord(column) - ord("A") for column, _, _ in columns)
    keys = tuple(key for _, key, _ in columns)
    if _compact(rows[0][0]) != _compact(title):
        raise ValueError("METI commerce table differs")
    for index, (_, key, label) in zip(indices, columns, strict=True):
        units = ("店", "establishments") if key == "establishments" else ("百万円", "millionyen")
        if (
            _compact(rows[2][index]) != _compact(label)
            or (_compact(rows[3][index]), _compact(rows[5][index])) != units
        ):
            raise ValueError("METI commerce item or unit differs")

    amounts: ReportedRows = {}
    rates: ReportedRows = {}
    for sheet_row, row in enumerate(rows[6:], 7):
        if all(cell is None or cell == "" for cell in row):
            continue
        measure = _compact(row[4])
        measure_heading = _compact(row[5])
        if measure == "販売額等" and measure_heading == _compact(_AMOUNT_HEADING):
            target = amounts
        elif measure == "増減率(%)" and measure_heading == _compact(_YOY_HEADING):
            target = rates
        else:
            raise ValueError("METI commerce amount or linked-variance heading differs")
        parsed_period = _period(row, latest)
        if parsed_period is None:
            continue
        code = _compact(row[0])
        if code in target:
            raise ValueError("duplicate METI commerce reporting period")
        target[code] = (
            *parsed_period,
            sheet_row,
            dict(zip(keys, (_amount(row[index]) for index in indices), strict=True)),
        )
    if amounts.keys() != rates.keys() or not amounts:
        raise ValueError("METI commerce amount and linked-rate periods differ")
    monthly: list[dict[str, object]] = []
    quarterly: list[dict[str, object]] = []
    months: list[date] = []
    for code, (kind, period, amount_row, values) in sorted(amounts.items()):
        rate_kind, rate_period, rate_row, changes = rates[code]
        if (kind, period) != (rate_kind, rate_period):
            raise ValueError("METI commerce amount and linked-rate periods differ")
        point: dict[str, object] = {
            "time_code": code,
            "period": period,
            "amount_row": amount_row,
            "yoy_row": rate_row,
            "reported_sales_and_stores": values,
            "official_yoy_pct": changes,
        }
        if kind == "monthly":
            observed = date.fromisoformat(period)
            if months and observed != date(
                months[-1].year + (months[-1].month == 12), months[-1].month % 12 + 1, 1
            ):
                raise ValueError("METI commerce monthly periods not consecutive")
            months.append(observed)
            monthly.append(point)
        else:
            quarterly.append(point)
    if not months or months[-1] != latest or not quarterly:
        raise ValueError("METI commerce latest month or quarterly rows missing")
    return {
        "sheet": sheet,
        "columns": {
            key: {
                "label": label,
                "column": column,
                "amount_unit": "establishments" if key == "establishments" else "million yen",
            }
            for column, key, label in columns
        },
        "monthly": monthly,
        "quarterly": quarterly,
    }


def _read(body: bytes, latest: date) -> dict[str, object]:
    try:
        book = load_workbook(BytesIO(body), read_only=True, data_only=True, keep_links=False)
        try:
            return {
                name: _rows(
                    list(
                        book[sheet].iter_rows(
                            max_col=ord(columns[-1][0]) - ord("A") + 1, values_only=True
                        )
                    ),
                    sheet,
                    title,
                    columns,
                    latest,
                )
                for name, (sheet, title, columns) in _TABLES.items()
            }
        finally:
            book.close()
    except (BadZipFile, InvalidFileException, KeyError, IndexError, ValueError) as exc:
        raise IndicatorsProviderError("invalid METI commerce channel workbook") from exc


class MetiCommerceChannelsSource:
    spec = ProviderSpec(name="meti_commerce_channels", retains_all_returned_periods=True)

    def fetch_document(
        self,
        source: SourceDefinition,
        *,
        end: date,
        session: HttpSession,
        context: FetchContext | None = None,
    ) -> SourceDocument:
        if source.source_url != LANDING:
            raise IndicatorsProviderError("wrong METI commerce advance source")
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
                "latest METI commerce advance edition outside requested publication date"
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
                "edition": "advance",
                "listing_url": LANDING,
                "listing_sha256": hashlib.sha256(listing).hexdigest(),
                "estat_metadata_url": (
                    f"https://www.e-stat.go.jp/stat-search/files?layout=dataset&stat_infid={infid}"
                ),
            },
        )


def read_saved_commerce_channels(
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
        raise ValueError("no retained METI commerce advance edition by the requested cutoff")
    month = date.fromisoformat(str(doc.metadata["latest_observed_month"]))
    return {
        "source_id": source_id,
        "publisher": "経済産業省",
        "scope": (
            "商業動態統計速報・全国第12表家電大型専門店、第15表ドラッグストア、第18表ホームセンター"
        ),
        "edition": "advance",
        "latest_observed_month": month.isoformat(),
        "published_on": doc.request_key,
        "received_at": doc.fetched_at.isoformat(),
        "source_url": doc.source_url,
        "estat_metadata_url": doc.metadata["estat_metadata_url"],
        "body_sha256": hashlib.sha256(doc.payload).hexdigest(),
        "listing_sha256": doc.metadata["listing_sha256"],
        "missing_semantics": "X=秘匿、***=集計必要データなし、null=原表空欄、0=単位未満またはゼロ",
        "yoy_semantics": "原表のリンク係数調整後前年同月・同期比（%）",
        "establishments_semantics": "月末・四半期末の店舗数。足し合わせない",
        "tables": _read(doc.payload, month),
    }
