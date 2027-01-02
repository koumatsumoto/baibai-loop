"""Read published Japan Customs monthly trade index history from a retained release."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from typing import TYPE_CHECKING, Literal

from baibai_engine.data_collection.providers.world_jp_customs_trade_document import (
    _MONTHS,
    PARTNERS,
    MonthlyRelease,
    TradeDirection,
    _field,
    _month_text,
    _percent,
)

if TYPE_CHECKING:
    from xml.etree.ElementTree import Element  # nosec B405 -- type only

TradeIndexPartner = Literal["WORLD", "US", "CN", "EU", "ASIA"]
TradeIndexStatus = Literal["reported", "provisional"]

_INDEX_PARTNERS: tuple[TradeIndexPartner, ...] = ("WORLD", "US", "EU", "ASIA", "CN")
_DIRECTIONS: tuple[TradeDirection, ...] = ("export", "import")
_BASE = "2020＝100"
_DEFINITION = (
    "Japan Customs (MOF), published monthly trade index levels (2020=100) and "
    "reported same-month year-on-year percent; same received release, not first-release history; "
    "blank provisional mark does not mean final; partner aggregates overlap; "
    "trade price index is not a product unit price, price level, or attribution to exchange rates."
)
_NativeTriple = tuple[str, str, str]
_IndexTriple = tuple[float | None, float | None, float | None]


@dataclass(frozen=True, slots=True)
class TradeIndexRow:
    partner_code: TradeIndexPartner
    partner_label: str
    direction: TradeDirection
    period_start: date
    observation_status: TradeIndexStatus
    value_index: float | None
    quantity_index: float | None
    price_index: float | None
    value_yoy_percent: float | None
    quantity_yoy_percent: float | None
    price_yoy_percent: float | None
    definition: str


def _rows(section: Element, tag: str) -> list[Element]:
    groups = section.findall(tag)
    if len(groups) != 1:
        raise ValueError("Japan Customs trade indexes lack a unique native table")
    return groups[0].findall("shisuinfo")


def _native_values(row: Element, direction: TradeDirection) -> _NativeTriple:
    return (
        _field(row, direction + "kingaku"),
        _field(row, direction + "suryo"),
        _field(row, direction + "kakaku"),
    )


def _level(raw: str) -> float | None:
    if raw in ("", "-"):
        return None
    if not re.fullmatch(r"\d+(?:\.\d+)?", raw, re.ASCII):
        raise ValueError("invalid Japan Customs index level")
    value = float(raw)
    if not 0 <= value < float("inf"):
        raise ValueError("nonfinite Japan Customs index level")
    return value


def _levels(raw: _NativeTriple) -> _IndexTriple:
    return _level(raw[0]), _level(raw[1]), _level(raw[2])


def _changes(raw: _NativeTriple) -> _IndexTriple:
    return _percent(raw[0]), _percent(raw[1]), _percent(raw[2])


def _month(raw: str) -> date | None:
    if re.fullmatch(r"\d{4}", raw, re.ASCII):
        return None  # Annual comparisons in the same document are not monthly facts.
    year, _, month = raw.partition(" ")
    if not re.fullmatch(r"\d{4}", year, re.ASCII) or month not in _MONTHS:
        raise ValueError("Japan Customs trade index period differs")
    return date(int(year), _MONTHS.index(month) + 1, 1)


def _status(row: Element, direction: TradeDirection) -> TradeIndexStatus:
    marker = _field(row, direction + "p")
    if marker == "(P)":
        return "provisional"
    if marker == "":
        return "reported"
    raise ValueError("unknown Japan Customs trade index observation mark")


def _history(section: Element, tag: str, months: set[date]) -> dict[date, Element]:
    result: dict[date, Element] = {}
    for row in _rows(section, tag):
        month = _month(_field(row, "taishokikan"))
        if month is None:
            continue
        if month in result:
            raise ValueError("duplicate Japan Customs trade index month")
        result[month] = row
    if result.keys() != months:
        raise ValueError("Japan Customs trade index monthly history differs")
    return result


def _summary(section: Element, tag: str) -> dict[str, Element]:
    labels = {PARTNERS[partner] for partner in _INDEX_PARTNERS}
    result: dict[str, Element] = {}
    for row in _rows(section, tag):
        label = _field(row, "chiiki")
        if label not in labels:
            continue
        if label in result:
            raise ValueError("duplicate Japan Customs trade index geography")
        result[label] = row
    if result.keys() != labels:
        raise ValueError("Japan Customs trade index geography differs")
    return result


def read_trade_index_rows(root: Element, *, release: MonthlyRelease) -> tuple[TradeIndexRow, ...]:
    """Project the 12 published monthly observations in each of five index tables.

    The caller owns validating the release root/header and its receipt. This
    interpretation uses the source's own index table, never the ratios of
    principal commodity amounts or a reconstructed comparison from rounded levels.
    """
    anchor = release.period_start
    ordinal = anchor.year * 12 + anchor.month - 1
    months = {date(value // 12, value % 12 + 1, 1) for value in range(ordinal - 11, ordinal + 1)}
    summaries = root.findall("shisu")
    if (
        len(summaries) != 1
        or _field(summaries[0], "taishoym") != _month_text(anchor)
        or _field(summaries[0], "chushaku") != _BASE
    ):
        raise ValueError("Japan Customs trade index summary month/base differs")
    summary_levels = _summary(summaries[0], "genchi")
    summary_changes = _summary(summaries[0], "nobiritsu")
    tables: dict[str, Element] = {}
    labels = {f"({PARTNERS[partner]})" for partner in _INDEX_PARTNERS}
    for section in root.findall("chiikishisu"):
        title = _field(section, "title")
        if title not in labels:
            continue
        if title in tables:
            raise ValueError("duplicate Japan Customs trade index history table")
        tables[title] = section
    if tables.keys() != labels:
        raise ValueError("Japan Customs trade index history geography differs")
    rows: list[TradeIndexRow] = []
    for partner in _INDEX_PARTNERS:
        label = PARTNERS[partner]
        section = tables[f"({label})"]
        if _field(section, "chushaku1") != _BASE:
            raise ValueError("Japan Customs trade index history base differs")
        levels = _history(section, "genchi", months)
        changes = _history(section, "nobiritsu", months)
        for direction in _DIRECTIONS:
            if _native_values(levels[anchor], direction) != _native_values(
                summary_levels[label], direction
            ) or _native_values(changes[anchor], direction) != _native_values(
                summary_changes[label], direction
            ):
                raise ValueError("Japan Customs trade index summary and history differ")
            for month in sorted(months):
                status = _status(levels[month], direction)
                if status != _status(changes[month], direction):
                    raise ValueError("Japan Customs trade index observation marks differ")
                level = _levels(_native_values(levels[month], direction))
                native_change = _native_values(changes[month], direction)
                yoy = _changes(native_change)
                if any(
                    index is None and change is not None
                    for index, change in zip(level, yoy, strict=True)
                ):
                    raise ValueError("Japan Customs trade index change lacks native level")
                markers = [
                    f"{name} YoY marker {raw}"
                    for name, raw in zip(("value", "quantity", "price"), native_change, strict=True)
                    if raw == "ZENZO" or raw.startswith("*")
                ]
                rows.append(
                    TradeIndexRow(
                        partner,
                        label,
                        direction,
                        month,
                        status,
                        *level,
                        *yoy,
                        _DEFINITION + ("; " + "; ".join(markers) if markers else ""),
                    )
                )
    return tuple(rows)
