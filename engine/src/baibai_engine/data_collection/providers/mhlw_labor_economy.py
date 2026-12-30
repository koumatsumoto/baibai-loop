"""MHLW's actual business conditions, staffing shortage and labour-cost pass-through."""

from __future__ import annotations

import hashlib
import re
import sqlite3
from calendar import monthrange
from collections.abc import Iterator
from datetime import UTC, date, datetime
from io import BytesIO
from math import isfinite
from unicodedata import normalize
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
    "https://www.e-stat.go.jp/stat-search/files?cycle=2&layout=dataset&page=1"
    "&tclass1=000001018523&toukei=00450072&tstat=000001018522"
)
MHLW = "https://www.mhlw.go.jp/toukei/itiran/roudou/koyou/keizai/"
_FIRST_COMPARABLE = date(2025, 8, 1)
_INDUSTRIES = (
    "調査産業計",
    "建設業",
    "製造業",
    "情報通信業",
    "運輸業，郵便業",
    "卸売業，小売業",
    "金融業，保険業",
    "不動産業，物品賃貸業",
    "学術研究，専門・技術サービス業",
    "宿泊業，飲食サービス業",
    "生活関連サービス業，娯楽業",
    "医療，福祉",
    "サービス業（他に分類されないもの）",
)
_ERA_YEAR = r"令和(\d+)(?:\((\d{4})\))?"
_SURVEY = re.compile(rf"{_ERA_YEAR}年(\d{{1,2}})月調査")


def _compact(value: object) -> str:
    return re.sub(r"\s+", "", normalize("NFKC", str(value if value is not None else "")))


def _era_year(match: re.Match[str]) -> int:
    year = 2018 + int(match[1])
    if match[2] and int(match[2]) != year:
        raise ValueError("MHLW era and Gregorian years disagree")
    return year


def _survey_date(label: object) -> date:
    match = _SURVEY.search(_compact(label))
    if match is None or int(match[3]) not in (2, 5, 8, 11):
        raise ValueError("missing MHLW quarterly survey label")
    return date(_era_year(match), int(match[3]), 1)


def _editions(body: bytes) -> list[tuple[date, date, str]]:
    editions = []
    for article in parse_html(body.decode("utf-8-sig")).walk():
        if article.tag != "article":
            continue
        descriptions = [
            node
            for node in article.walk()
            if node.tag == "a"
            and _compact("概況（結果の概要、付属統計表）") in _compact(node.text())
        ]
        if not descriptions:
            continue
        label = _compact(article.text())
        published = re.search(r"公開\(更新\)日(\d{4}-\d{2}-\d{2})", label)
        quarter = re.search(r"調査年月(\d{4})年(\d{1,2})~(\d{1,2})月期", label)
        if len(descriptions) != 1 or published is None or quarter is None:
            raise IndicatorsProviderError("MHLW publication listing incomplete")
        survey = _survey_date(descriptions[0].text())
        publication = date.fromisoformat(published[1])
        if survey < _FIRST_COMPARABLE:
            continue
        if (int(quarter[1]), int(quarter[2]), int(quarter[3])) != (
            survey.year,
            survey.month - 1,
            survey.month + 1,
        ) or publication < survey:
            raise IndicatorsProviderError("MHLW publication and observation period differ")
        infid = descriptions[0].attrs.get("data-value", "")
        if not re.fullmatch(r"\d+", infid) or not any(
            node.tag == "a"
            and node.attrs.get("href") == f"/stat-search/file-download?statInfId={infid}&fileKind=2"
            for node in article.walk()
        ):
            raise IndicatorsProviderError("MHLW publication has no matching e-Stat identity")
        editions.append((survey, publication, infid))
    if not editions:
        raise IndicatorsProviderError("MHLW current-format publication missing")
    return editions


def _workbook_url(survey: date) -> str:
    return f"{MHLW}{survey:%y%m}/dl/8zuhyo.xlsx"


def _headers(rows: list[list[object]], expected: dict[tuple[int, int], str]) -> None:
    if any(_compact(rows[r - 1][c - 1]) != _compact(label) for (r, c), label in expected.items()):
        raise ValueError("MHLW table headers differ")


def _ratio(value: object, *, di: bool = False) -> float | int | None:
    # The published "-" denotes no corresponding value. Numeric zero is a rounded value.
    if isinstance(value, str) and _compact(value) == "-":
        return None
    if (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and isfinite(value)
        and (-100 if di else 0) <= value <= 100
    ):
        return value
    raise ValueError("invalid MHLW percentage or DI cell")


def _industry(rows: list[list[object]], row: int, column: int, label: str) -> None:
    if _compact(rows[row - 1][column - 1]) != _compact(label):
        raise ValueError("MHLW industry row differs")


def _shortage(rows: list[list[object]], survey: date) -> list[dict[str, object]]:
    for offset, table, employment in ((0, 3, "正社員等"), (21, 4, "パートタイム")):
        _headers(
            rows,
            {
                (2 + offset, 2): (
                    f"表{table}　産業別{employment}労働者過不足状況及び"
                    f"{employment}労働者過不足判断D.I."
                ),
                (3 + offset, 12): "（「不足」－「過剰」，単位：％、ポイント）",
                (5 + offset, 10): "不足",
                (5 + offset, 11): "過剰",
                (5 + offset, 12): "D.I.",
            },
        )
        if _survey_date(rows[3 + offset][9]) != survey:
            raise ValueError("MHLW shortage observation period differs")
    result: list[dict[str, object]] = []
    for index, label in enumerate(_INDUSTRIES):
        row = 6 + index
        _industry(rows, row, 2 if index == 0 else 3, label)
        _industry(rows, row + 21, 2 if index == 0 else 3, label)
        result.append(
            {
                "industry": label,
                "sheet_rows": [row, row + 21],
                "regular_shortage_pct": _ratio(rows[row - 1][9]),
                "regular_surplus_pct": _ratio(rows[row - 1][10]),
                "regular_di_points": _ratio(rows[row - 1][11], di=True),
                "part_time_shortage_pct": _ratio(rows[row + 20][9]),
                "part_time_surplus_pct": _ratio(rows[row + 20][10]),
                "part_time_di_points": _ratio(rows[row + 20][11], di=True),
            }
        )
    return result


def _actual_quarter(survey: date) -> tuple[date, date]:
    year, last = (survey.year - 1, 12) if survey.month == 2 else (survey.year, survey.month - 2)
    return date(year, last - 2, 1), date(year, last, monthrange(year, last)[1])


def _business(rows: list[list[object]], survey: date) -> list[dict[str, object]]:
    _headers(
        rows,
        {
            (3, 2): "第１表　業況の対前期動向要因別事業所割合",
            (4, 17): "（単位：％）",
            (5, 6): "計",
            (5, 7): "改善",
            (5, 12): "ほぼ同じ",
            (5, 13): "悪化",
            **{
                (6, col): label
                for start in (9, 15)
                for col, label in enumerate(
                    (
                        "主に数量（生産量等）の増加・減少による",
                        "主に販売価格の上昇・下落による",
                        "主にコストの上昇・下落による",
                    ),
                    start,
                )
            },
        },
    )
    # Only the first block is the completed quarter; later blocks are estimates/forecasts.
    period = "".join(_compact(row[1]) for row in rows[6:32])
    match = re.fullmatch(rf"{_ERA_YEAR}年(\d{{1,2}})~(\d{{1,2}})月期実績", period)
    first, last = _actual_quarter(survey)
    if match is None or (_era_year(match), int(match[3]), int(match[4])) != (
        first.year,
        first.month,
        last.month,
    ):
        raise ValueError("MHLW business block is not the completed actual quarter")
    labels = [
        (7, 3, _INDUSTRIES[0]),
        (12, 4, _INDUSTRIES[1]),
        (13, 4, _INDUSTRIES[2]),
        (18, 5, "消費関連業種"),
        (19, 5, "素材関連業種"),
        (20, 5, "機械関連業種"),
        (21, 4, _INDUSTRIES[3]),
        (22, 4, _INDUSTRIES[4]),
        (23, 4, _INDUSTRIES[5]),
        (24, 5, "卸売業"),
        (25, 5, "小売業"),
        *[(row, 4, label) for row, label in enumerate(_INDUSTRIES[6:], 26)],
    ]
    columns = (
        "all_pct",
        "improved_pct",
        "improved_base_pct",
        "improved_main_quantity_pct",
        "improved_main_price_pct",
        "improved_main_cost_pct",
        "unchanged_pct",
        "worsened_pct",
        "worsened_base_pct",
        "worsened_main_quantity_pct",
        "worsened_main_price_pct",
        "worsened_main_cost_pct",
    )
    result: list[dict[str, object]] = []
    for row, column, label in labels:
        _industry(rows, row, column, label)
        parent = _INDUSTRIES[2] if 18 <= row <= 20 else _INDUSTRIES[5] if row in (24, 25) else None
        result.append(
            {
                "industry": label,
                "parent_industry": parent,
                "sheet_row": row,
                **dict(zip(columns, (_ratio(v) for v in rows[row - 1][5:17]), strict=True)),
            }
        )
    return result


def _pass_through(rows: list[list[object]], survey: date) -> list[dict[str, object]]:
    title = "".join(_compact(cell) for row in rows[2:4] for cell in row[1:3])
    match = re.fullmatch(
        rf"表6産業、{_ERA_YEAR}年度の人件費総額の増加の有無、"
        rf"人件費増加分の価格転嫁実現の有無及び価格転嫁割合別事業所割合"
        rf"\(令和{survey.year - 2018}(?:\({survey.year}\))?年11月1日現在\)",
        title,
    )
    if match is None or _era_year(match) != survey.year:
        raise ValueError("MHLW wage pass-through observation differs")
    _headers(
        rows,
        {
            (5, 16): "（単位：％）",
            (7, 5): "人件費総額が増加している（増加する見込み）",
            (7, 15): "人件費総額が増加していない（増加しない見込み）",
            (8, 7): "人件費増加分を一部でも価格転嫁した 1)",
            (8, 12): "０割（価格据え置き）",
            (8, 13): "価格転嫁の必要がない",
            (8, 14): "無回答",
            (10, 8): "10割",
            (10, 9): "７～９割程度",
            (10, 10): "４～６割程度",
            (10, 11): "１～３割程度",
        },
    )
    names = {_compact(label): label for label in _INDUSTRIES}
    fields = (
        "all_pct",
        "cost_increased_pct",
        "cost_increased_base_pct",
        "some_passed_pct",
        "fully_passed_pct",
        "passed_70_to_90_pct",
        "passed_40_to_60_pct",
        "passed_10_to_30_pct",
        "no_passed_pct",
        "no_need_pct",
        "pass_through_no_answer_pct",
        "cost_not_increased_pct",
        "cost_no_answer_pct",
    )
    result: list[dict[str, object]] = []
    for rownum, row in enumerate(rows[10:], 11):
        label = names.get(_compact(row[1])) or names.get(_compact(row[2]))
        if label is None:
            continue  # Prior-year aggregate and notes are not current industry rows.
        result.append(
            {
                "industry": label,
                "sheet_row": rownum,
                **dict(zip(fields, (_ratio(v) for v in row[3:16]), strict=True)),
            }
        )
    if tuple(row["industry"] for row in result) != _INDUSTRIES:
        raise ValueError("MHLW wage pass-through industry rows differ")
    return result


def _read(body: bytes, survey: date) -> dict[str, object]:
    if survey < _FIRST_COMPARABLE:
        raise IndicatorsProviderError("MHLW comparable business survey begins in August 2025")
    try:
        book = load_workbook(BytesIO(body), read_only=True, data_only=True, keep_links=False)
        try:
            first, last = _actual_quarter(survey)
            shortage_rows = [
                list(row)
                for row in book["表３、表４"].iter_rows(max_row=39, max_col=12, values_only=True)
            ]
            business_rows = [
                list(row)
                for row in book["付属統計表第１表"].iter_rows(
                    max_row=32, max_col=17, values_only=True
                )
            ]
            wage_rows = (
                [
                    list(row)
                    for row in book["表６"].iter_rows(max_row=24, max_col=16, values_only=True)
                ]
                if survey.month == 11
                else []
            )
            return {
                "labor_shortage": {
                    "sheet": "表３、表４",
                    "observed_at": survey.isoformat(),
                    "unit": "％、ポイント（不足－過剰）",
                    "rows": _shortage(shortage_rows, survey),
                },
                "business_conditions_actual": {
                    "sheet": "付属統計表第１表",
                    "period_start": first.isoformat(),
                    "period_end": last.isoformat(),
                    "unit": "％",
                    "conditional_base": "改善又は悪化と回答した事業所それぞれの主な要因",
                    "rows": _business(business_rows, survey),
                },
                "labor_cost_pass_through": (
                    {
                        "sheet": "表６",
                        "fiscal_year": survey.year,
                        "observed_at": survey.isoformat(),
                        "unit": "％",
                        "conditional_base": "当年度人件費総額が増加（増加見込み）の事業所",
                        "reported_bands": "原表の10割、7～9割程度、4～6割程度、1～3割程度、0割",
                        "rows": _pass_through(wage_rows, survey),
                    }
                    if survey.month == 11
                    else None
                ),
            }
        finally:
            book.close()
    except (BadZipFile, InvalidFileException, KeyError, IndexError, ValueError) as exc:
        raise IndicatorsProviderError("invalid MHLW labor-economy workbook") from exc


class MhlwLaborEconomySource:
    spec = ProviderSpec(name="mhlw_labor_economy", retains_all_returned_periods=True)

    def fetch_documents(
        self,
        source: SourceDefinition,
        *,
        end: date,
        session: HttpSession,
        context: FetchContext | None = None,
    ) -> Iterator[SourceDocument]:
        if source.source_url != LANDING:
            raise IndicatorsProviderError("wrong e-Stat MHLW labor-economy source")
        listing = fetch_bytes(
            session,
            LANDING,
            params=None,
            max_bytes=MAX_CSV_RESPONSE_BYTES,
            context=context,
            allow_redirects=False,
        )
        editions = _editions(listing)
        latest = max(item[0] for item in editions)
        through = min(end, datetime.now(JST).date())
        if max(item[1] for item in editions if item[0] == latest) > through:
            raise IndicatorsProviderError("MHLW latest edition outside requested publication date")
        previous = latest.replace(year=latest.year - 1)
        # Keep the current and prior-year same survey only, never fabricate an older edition.
        selected = [item for item in editions if item[0] in {latest, previous}]
        if len({item[0] for item in selected}) != len(selected) or len(
            {item[1] for item in selected}
        ) != len(selected):
            raise IndicatorsProviderError("MHLW ambiguous publication")
        for survey, publication, infid in sorted(selected):
            if publication > through:
                raise IndicatorsProviderError("MHLW edition outside requested publication date")
            url = _workbook_url(survey)
            body = fetch_bytes(
                session,
                url,
                params=None,
                max_bytes=MAX_ZIP_RESPONSE_BYTES,
                context=context,
                allow_redirects=False,
            )
            received = datetime.now(UTC)
            _read(body, survey)
            yield SourceDocument(
                source_id=source.source_id,
                request_key=publication.isoformat(),
                source_url=url,
                fetched_at=received,
                payload=body,
                content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                metadata={
                    "survey_date": survey.isoformat(),
                    "listing_url": LANDING,
                    "estat_metadata_url": (
                        "https://www.e-stat.go.jp/stat-search/files?layout=dataset"
                        f"&stat_infid={infid}"
                    ),
                },
            )


def read_saved_labor_economy(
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
        raise ValueError("no retained MHLW labor-economy edition by the requested cutoff")
    survey = date.fromisoformat(str(doc.metadata["survey_date"]))
    return {
        "source_id": source_id,
        "publisher": "厚生労働省",
        "scope": "主要産業の常用労働者30人以上の全国民営事業所（事業所回答割合、調査推計）",
        "survey_date": survey.isoformat(),
        "published_on": doc.request_key,
        "received_at": doc.fetched_at.isoformat(),
        "source_url": doc.source_url,
        "estat_metadata_url": doc.metadata["estat_metadata_url"],
        "body_sha256": hashlib.sha256(doc.payload).hexdigest(),
        "null_semantics": "公表表の「－」（該当数値なし）。数値0は原表の丸め表示。",
        **_read(doc.payload, survey),
    }
