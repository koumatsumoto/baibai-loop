"""Native NBS national real-estate development Table 1, cumulative reporting periods."""

from __future__ import annotations

import calendar
import re
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Literal
from zoneinfo import ZoneInfo

from baibai_engine.data_collection.providers.html import Node, parse_html
from baibai_engine.data_collection.receipts.native_sources.documents import SourceDocument

SOURCE_ID = "world_nbs_cn_property"
SERIES_ID = "national_real_estate_development_table_1"
SOURCE_URL = "https://www.stats.gov.cn/sj/zxfb/202612/t20261215_1966081.html"
TERMS_URL = "https://www.stats.gov.cn/wzgl/202302/t20230217_1912857.html"
CONTENT_TYPE = "text/html"
MAX_BYTES = 1_000_000
_CHINA = ZoneInfo("Asia/Shanghai")
_HEADER = ("指标", "绝对量", "同比增长（%）")
Unit = Literal["CNY_100m", "sqm_10k"]


@dataclass(frozen=True, slots=True)
class PropertyRow:
    measure: str
    native_label: str
    amount: int
    unit: Unit
    comparable_yoy_percent: Decimal


@dataclass(frozen=True, slots=True)
class PropertyTable:
    period_start: date
    period_end: date
    released_at: datetime
    rows: tuple[PropertyRow, ...]


def publication_day(url: str) -> date:
    match = re.fullmatch(r"https://www\.stats\.gov\.cn/sj/zxfb/(\d{6})/t(\d{8})_\d+\.html", url)
    if match is None or not match[2].startswith(match[1]):
        raise ValueError("not a canonical NBS statistical release URL")
    return date.fromisoformat(match[2])


def _text(node: Node) -> str:
    return "".join(node.text().split())


def _metadata_field(nodes: list[Node], name: str) -> str:
    matches = [
        node.attrs.get("content", "")
        for node in nodes
        if node.tag == "meta" and node.attrs.get("name") == name
    ]
    if len(matches) != 1 or not matches[0]:
        raise ValueError(f"NBS release lacks unique {name}")
    return matches[0]


def _rows(table: Node) -> tuple[tuple[str, ...], ...]:
    return tuple(
        tuple(
            _text(cell)
            for cell in row.children
            if isinstance(cell, Node) and cell.tag in {"td", "th"}
        )
        for row in table.walk()
        if row.tag == "tr"
    )


def _native_number(row: tuple[str, ...], *, measure: str, unit: Unit) -> PropertyRow:
    label, amount, growth = row
    if not re.fullmatch(r"[0-9]+", amount) or not re.fullmatch(r"[+-]?[0-9]+(?:\.[0-9]+)?", growth):
        raise ValueError(f"NBS Table 1 nonnumeric selected row: {label}")
    yoy = Decimal(growth)
    if yoy < -100:
        raise ValueError(f"NBS Table 1 invalid published growth: {label}")
    return PropertyRow(measure, label, int(amount), unit, yoy)


def read_property_table(body: bytes, *, url: str) -> PropertyTable:
    if not body or len(body) > MAX_BYTES:
        raise ValueError("NBS release body is empty or oversized")
    pub_day = publication_day(url)
    root = parse_html(body.decode("utf-8-sig"))
    nodes = root.walk()
    title = _metadata_field(nodes, "ArticleTitle")
    match = re.fullmatch(r"(\d{4})年1—(\d{1,2})月份全国房地产市场基本情况", title)
    if match is None or not 2 <= int(match[2]) <= 11:
        raise ValueError("NBS release is not a supported year-to-date property month")
    year, month = int(match[1]), int(match[2])
    period_start = date(year, 1, 1)
    period_end = date(year, month, calendar.monthrange(year, month)[1])
    released = datetime.strptime(_metadata_field(nodes, "PubDate"), "%Y/%m/%d %H:%M").replace(
        tzinfo=_CHINA
    )
    if released.date() != pub_day or pub_day <= period_end:
        raise ValueError("NBS publication date differs from the release or period")
    if [_text(node) for node in nodes if node.tag == "title"] != [title + "-国家统计局"]:
        raise ValueError("NBS page identity differs from the official title")

    caption = f"表1{year}年1—{month}月份全国房地产开发和销售情况"
    # Each layout must bind the exact publication's Table 1 caption to its next table.
    anchored = []
    for index, node in enumerate(nodes):
        if node.tag == "p" and _text(node) == caption:
            table = next((item for item in nodes[index + 1 :] if item.tag == "table"), None)
            if table is None:
                raise ValueError("NBS Table 1 caption has no table")
            anchored.append(_rows(table))
    candidates = [
        rows for node in nodes if node.tag == "table" and (rows := _rows(node))[:1] == (_HEADER,)
    ]
    if not anchored or candidates != anchored or any(rows != anchored[0] for rows in anchored):
        raise ValueError("NBS Table 1 layouts missing, ambiguous or inconsistent")
    rows = anchored[0]
    if any(len(row) != 3 for row in rows):
        raise ValueError("NBS Table 1 row dimensions differ")
    definition = _text(root)
    for requirement in (
        "按月（1月份除外）进行全面调查",
        "对上年同期房地产开发投资、新建商品房销售面积等数据进行修订，增速按可比口径计算",
        "该指标是累计数据",
        "具体细分为国内贷款",
        "报告期内城镇二手房网签交易合同总面积，数据来源于住房城乡建设部",
    ):
        if requirement not in definition:
            raise ValueError("NBS comparable reporting or coverage definition differs")

    labels: tuple[tuple[str, str, Unit], ...] = (
        ("development_investment", "房地产开发投资（亿元）", "CNY_100m"),
        ("new_starts_floor", "房屋新开工面积（万平方米）", "sqm_10k"),
        ("new_sales_floor", "新建商品房销售面积（万平方米）", "sqm_10k"),
        ("developer_funding", "房地产开发企业本年到位资金（亿元）", "CNY_100m"),
        ("developer_domestic_loan_funding", "其中：国内贷款", "CNY_100m"),
        ("existing_sales_online_contract_floor", "二手房交易网签面积（万平方米）", "sqm_10k"),
    )
    selected = []
    for measure, label, unit in labels:
        matches = [row for row in rows if row[0] == label]
        if len(matches) != 1:
            raise ValueError(f"NBS Table 1 lacks unique selected row: {label}")
        selected.append(_native_number(matches[0], measure=measure, unit=unit))
    funding = next(index for index, row in enumerate(rows) if row[0] == labels[3][1])
    if funding + 1 >= len(rows) or rows[funding + 1][0] != labels[4][1]:
        raise ValueError("NBS domestic loan row is not a direct child of developer funding")
    return PropertyTable(period_start, period_end, released, tuple(selected))


def document_metadata(table: PropertyTable) -> dict[str, object]:
    return {
        "edition": (
            "NBS national real-estate development Table 1 "
            f"{table.period_start:%Y}-01/{table.period_end:%Y-%m}"
        ),
        "period_start": table.period_start.isoformat(),
        "period_end": table.period_end.isoformat(),
        "published_on": table.released_at.date().isoformat(),
        "released_at": table.released_at.isoformat(),
        "period_basis": "year_to_date",
        "terms_url": TERMS_URL,
        "point_in_time_guaranteed": False,
    }


def read_property_document(document: SourceDocument) -> PropertyTable:
    if document.source_id != SOURCE_ID or document.content_type != CONTENT_TYPE:
        raise ValueError("NBS property source identity differs")
    table = read_property_table(document.payload, url=document.source_url)
    if (
        document.request_key != table.period_end.isoformat()
        or document.metadata != document_metadata(table)
        or document.fetched_at.utcoffset() is None
        or document.fetched_at < table.released_at
    ):
        raise ValueError("NBS property receipt identity or time differs")
    return table
