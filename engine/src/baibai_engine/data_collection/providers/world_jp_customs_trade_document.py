"""Bounded Japan Customs monthly principal-commodity press releases.

The source's press-release categories are not HS tariff classifications.
Only the approved partner and commodity coordinates are interpreted.
"""

from __future__ import annotations

import calendar
import re
from dataclasses import dataclass
from datetime import date
from typing import TYPE_CHECKING, Literal

from defusedxml import ElementTree as ET  # type: ignore[import-untyped]
from defusedxml.common import DefusedXmlException  # type: ignore[import-untyped]

from baibai_engine.data_collection.providers.html import Node, parse_html

if TYPE_CHECKING:
    from xml.etree.ElementTree import Element  # nosec B405 -- type only

SOURCE_ID = "world_jp_customs_trade"
INDEX_URL = "https://www.customs.go.jp/toukei/shinbun/happyou_e.htm"
TERMS_URL = "https://www.customs.go.jp/copyright_e.htm"
_BASE_URL = "https://www.customs.go.jp/toukei/shinbun/"
SERIES_ID = "monthly-principal-commodity"
_MONTHS = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)
_SHORT_MONTHS = {month[:3]: i for i, month in enumerate(_MONTHS, 1)}

TradeDirection = Literal["export", "import"]
TradeEdition = Literal["detailed", "provisional", "fixed", "revised"]
TradePartner = Literal["WORLD", "US", "CN", "KR", "EU", "ASIA", "ASEAN", "MIDDLE_EAST"]
CountryTradeArea = Literal["ID", "MY", "PH", "SG", "TH", "VN"]

# These labels and release descriptions are explicit in the official English
# index and press-release originals; unknown editions fail closed.
_EDITIONS: dict[str, tuple[str, TradeEdition, TradeEdition]] = {
    "Prov.": ("Provisional", "provisional", "provisional"),
    "D&P": (
        "Exports:Detailed Data;Imports:Provisional(HS-code Basis)",
        "detailed",
        "provisional",
    ),
    "Detailed": ("Detailed Data", "detailed", "detailed"),
    "Fixed": ("Fixed Annual", "fixed", "fixed"),
}
PARTNERS: dict[TradePartner, str] = {
    "WORLD": "WORLD",
    "US": "USA",
    "CN": "CHINA",
    "KR": "R KOREA",
    "EU": "EU",
    "ASIA": "ASIA",
    "ASEAN": "ASEAN",
    "MIDDLE_EAST": "MIDDLE EAST",
}
# Country totals are a separate, nominal-value table, not a principal-commodity
# geography or an allocation of the overlapping ASEAN aggregate.
COUNTRY_TOTALS: dict[CountryTradeArea, str] = {
    "ID": "INDNSIA",
    "MY": "MALYSIA",
    "PH": "PHILPIN",
    "SG": "SNGAPOR",
    "TH": "THAILND",
    "VN": "VIETNAM",
}
COUNTRY_TOTAL_DEFINITION = (
    "Japan Customs (MOF), Value of Exports and Imports by Area (Country), "
    "total goods by country; nominal JPY millions, not seasonally adjusted; "
    "exports FOB by destination, imports CIF by origin; published same-month "
    "year-on-year percent. No quantities, real demand or capital flows are reported."
)

# Each quantity unit is independently stated in the native table. Some
# principal commodities (e.g. vehicle parts) have no quantity in a given table.
EXPORT_COMMODITIES = {
    "Grand Total": ("total", None),
    "MOTOR VEHICLES": ("motor_vehicles", "NO"),
    "(CAR)": ("passenger_cars", "NO"),
    "PARTS OF MOTOR VEHICLES": ("motor_vehicle_parts", "MT"),
    "SEMICON MACHINERY ETC": ("semiconductor_machinery", "MT"),
    "IRON AND STEEL PRODUCTS": ("iron_and_steel_products", "TMT"),
    "MEDICAL PRODUCTS": ("medical_products", "KG"),
}
IMPORT_COMMODITIES = {
    "Grand Total": ("total", None),
    "PETROLEUM": ("crude_petroleum", "TKL"),
    "LNG": ("lng", "TMT"),
    "LPG": ("lpg", "TMT"),
    "IRON AND STEEL PRODUCTS": ("iron_and_steel_products", "MT"),
    "MEDICAL PRODUCTS": ("medical_products", "KG"),
}
DEFINITION = (
    "Japan Customs (MOF), monthly principal commodities, not seasonally adjusted; "
    "nominal JPY millions; exports FOB by destination, imports CIF by origin; "
    "published same-month year-on-year percent; '-' or unreported quantity is null, "
    "reported zero may be below the display unit; partner aggregates overlap."
)


@dataclass(frozen=True, slots=True)
class MonthlyRelease:
    period_start: date
    published_on: date
    edition_code: str
    url: str

    @property
    def period_end(self) -> date:
        return self.period_start.replace(
            day=calendar.monthrange(self.period_start.year, self.period_start.month)[1]
        )

    @property
    def edition(self) -> str:
        return f"Japan Customs {self.period_start:%Y-%m} ({self.edition_code})"


@dataclass(frozen=True, slots=True)
class TradeRow:
    partner_code: TradePartner
    partner_label: str
    direction: TradeDirection
    commodity_id: str
    commodity_label: str
    edition_status: TradeEdition
    value_million_jpy: int | None
    quantity: int | None
    quantity_unit: str | None
    value_yoy_percent: float | None
    quantity_yoy_percent: float | None
    definition: str


@dataclass(frozen=True, slots=True)
class CountryTradeRow:
    partner_code: CountryTradeArea
    partner_label: str
    export_edition_status: TradeEdition
    import_edition_status: TradeEdition
    export_value_million_jpy: int | None
    export_value_yoy_percent: float | None
    import_value_million_jpy: int | None
    import_value_yoy_percent: float | None
    definition: str


def _month_number(raw: str) -> int:
    month = _SHORT_MONTHS.get(raw)
    if month is None:
        raise ValueError("Japan Customs month name differs")
    return month


def _month_text(first: date) -> str:
    return f"{_MONTHS[first.month - 1]} {first.year}"


def _published_text(day: date) -> str:
    return f"{_MONTHS[day.month - 1]} {day.day}, {day.year}"


def _children(node: Node, tag: str) -> list[Node]:
    return [child for child in node.children if isinstance(child, Node) and child.tag == tag]


def _validate_release(release: MonthlyRelease) -> None:
    first = release.period_start
    suffix = r"(?:[0-9]|f)e" if release.edition_code == "Fixed" else r"[0-9]e"
    if (
        first.day != 1
        or release.published_on < release.period_end
        or release.edition_code not in _EDITIONS
        or not re.fullmatch(
            rf"{re.escape(_BASE_URL)}trade-st_e/{first.year}/{first:%Y%m}{suffix}\.xml",
            release.url,
        )
    ):
        raise ValueError("unsupported or inconsistent Japan Customs monthly release")


def select_monthly_release(
    index: bytes, *, end: date, period_start: date | None = None
) -> MonthlyRelease:
    """Select the latest completed month, or an explicit retained history month.

    The live index describes current editions only; it is not a historical
    vintage archive. Never fall back to an older month because a newer eligible
    row has an unsupported edition or a missing XML link.
    An explicit month still selects the index edition available at the cutoff,
    not the original edition that existed in that month.
    """
    if period_start is not None and period_start.day != 1:
        raise ValueError("Japan Customs history month must start on its first day")
    tables = [
        node
        for node in parse_html(index.decode("utf-8-sig")).walk()
        if node.tag == "table"
        and any(
            child.text().strip() == "１．Monthly and Yearly" for child in _children(node, "caption")
        )
    ]
    if len(tables) != 1:
        raise ValueError("Japan Customs monthly press index differs")
    candidates: dict[date, tuple[date, str, list[Node]]] = {}
    for row in tables[0].walk():
        if row.tag != "tr":
            continue
        cells = _children(row, "td")
        if not cells:
            continue
        period = re.fullmatch(r"([A-Z][a-z]{2})\.(\d{4})", cells[0].text().strip())
        if period is None:
            continue  # Annual/half-year rows are not monthly observations.
        first = date(int(period[2]), _month_number(period[1]), 1)
        if period_start is not None and first != period_start:
            continue
        if first.replace(day=calendar.monthrange(first.year, first.month)[1]) > end:
            continue
        if len(cells) < 2:
            raise ValueError("Japan Customs monthly release row lacks an update date")
        updated = re.fullmatch(
            r"([A-Z][a-z]{2})\.(\d{1,2})\.(\d{4})\(([^)]+)\)",
            cells[1].text().strip(),
        )
        if updated is None:
            raise ValueError("Japan Customs monthly update date differs")
        published = date(int(updated[3]), _month_number(updated[1]), int(updated[2]))
        if published > end:
            continue
        if first in candidates:
            raise ValueError("duplicate Japan Customs monthly release")
        candidates[first] = (published, updated[4], cells)
    if not candidates:
        raise ValueError("no eligible Japan Customs monthly release")
    first = max(candidates)
    published, edition_code, cells = candidates[first]
    links = [
        node
        for cell in cells[2:]
        for node in cell.walk()
        if node.tag == "a" and node.text().strip() == "XML"
    ]
    # The official index uses both YYYY.MM and YYYY.M for the same month.
    titles = {f"{first:%Y.%m}", f"{first.year}.{first.month}"}
    if len(links) != 1 or links[0].attrs.get("title") not in titles:
        raise ValueError("selected Japan Customs monthly release has no unique XML link")
    href = links[0].attrs.get("href", "")
    if not href.startswith("./"):
        raise ValueError("Japan Customs XML URL differs")
    release = MonthlyRelease(first, published, edition_code, _BASE_URL + href[2:])
    _validate_release(release)
    return release


def _field(node: Element, tag: str) -> str:
    members = node.findall(tag)
    if len(members) != 1:
        raise ValueError(f"Japan Customs original lacks a unique {tag} field")
    return (members[0].text or "").strip()


def _integer(raw: str) -> int | None:
    if raw in ("", "-"):
        return None
    if not re.fullmatch(r"(?:0|[1-9]\d*|[1-9]\d{0,2}(?:,\d{3})+)", raw, re.ASCII):
        raise ValueError("invalid Japan Customs reported amount or quantity")
    return int(raw.replace(",", ""))


def _percent(raw: str) -> float | None:
    # ZENZO denotes a previously zero denominator; '*' denotes a multiplier
    # rather than an ordinary percent. Neither is a numeric percent.
    if raw in ("", "-", "ZENZO") or re.fullmatch(r"\*\d+(?:\.\d+)?", raw, re.ASCII):
        return None
    if not re.fullmatch(r"-?\d+(?:\.\d+)?", raw, re.ASCII):
        raise ValueError("invalid Japan Customs year-on-year percent")
    value = float(raw)
    if not -100 <= value < float("inf"):
        raise ValueError("nonfinite or impossible Japan Customs year-on-year percent")
    return value


def _section_title(direction: TradeDirection, label: str) -> str:
    prefix = "Exports" if direction == "export" else "Imports"
    geography = "" if label == "WORLD" else " by Area(Country)"
    return f"{prefix} by Principal Commodity{geography}({label})"


def read_monthly_release_root(body: bytes, *, release: MonthlyRelease) -> Element:
    """Read the original once and validate its monthly source identity."""
    _validate_release(release)
    try:
        root: Element = ET.fromstring(body, forbid_dtd=True)
    except (ET.ParseError, DefusedXmlException) as exc:
        raise ValueError("invalid Japan Customs XML original") from exc
    if root.tag != "hodoxml":
        raise ValueError("Japan Customs XML root differs")
    headers = root.findall("sogakutsuki")
    description, _, _ = _EDITIONS[release.edition_code]
    first = release.period_start
    month = _month_text(first)
    if (
        len(headers) != 1
        or _field(headers[0], "kohyoymd") != _published_text(release.published_on)
        or _field(headers[0], "taishoymtonen") != month
        or _field(headers[0], "taishoymzennen") != _month_text(first.replace(year=first.year - 1))
        or _field(headers[0], "title") != f"Value of Exports and Imports {month} ({description})"
    ):
        raise ValueError("Japan Customs original month/date/edition differs from release index")
    return root


def read_trade_rows(body: bytes, *, release: MonthlyRelease) -> tuple[TradeRow, ...]:
    """Validate source identity and interpret the approved principal-commodity tables."""
    return read_trade_rows_from_root(
        read_monthly_release_root(body, release=release), release=release
    )


def read_trade_rows_from_root(root: Element, *, release: MonthlyRelease) -> tuple[TradeRow, ...]:
    """Read principal commodities from the already validated monthly release root."""
    header = root.findall("sogakutsuki")[0]
    _, export_edition, import_edition = _EDITIONS[release.edition_code]
    month = _month_text(release.period_start)
    sections: dict[str, Element] = {}
    for table in root.findall("shuyochiikikunihin"):
        title = _field(table, "title")
        if title in sections:
            raise ValueError("duplicate Japan Customs principal commodity table")
        sections[title] = table
    rows: list[TradeRow] = []
    directions: tuple[TradeDirection, ...] = ("export", "import")
    for direction in directions:
        commodities = EXPORT_COMMODITIES if direction == "export" else IMPORT_COMMODITIES
        edition = export_edition if direction == "export" else import_edition
        for partner, label in PARTNERS.items():
            section = sections.get(_section_title(direction, label))
            if section is None or _field(section, "taishokikan") != month:
                raise ValueError("Japan Customs selected monthly principal commodity table missing")
            seen: set[str] = set()
            for item in section.findall("shuyochiikikunihininfo"):
                commodity_label = _field(item, "shuyoshohin")
                if commodity_label not in commodities:
                    continue
                if commodity_label in seen:
                    raise ValueError("duplicate Japan Customs selected principal commodity")
                seen.add(commodity_label)
                commodity_id, expected_unit = commodities[commodity_label]
                unit = _field(item, "tani") or None
                if unit is not None and unit != expected_unit:
                    raise ValueError("Japan Customs selected commodity quantity unit differs")
                quantity = _integer(_field(item, "suryo"))
                value = _integer(_field(item, "kagaku"))
                quantity_raw = _field(item, "suryonobiritsu")
                value_raw = _field(item, "kagakunobiritsu")
                # Historical trade tables can also report the native ZENGEN marker.
                # Keep its original text and null percentage, not a reconstructed rate.
                quantity_yoy = None if quantity_raw == "ZENGEN" else _percent(quantity_raw)
                value_yoy = None if value_raw == "ZENGEN" else _percent(value_raw)
                if (
                    (quantity is not None and unit is None)
                    or (quantity is None and quantity_yoy is not None)
                    or (value is None and value_yoy is not None)
                ):
                    raise ValueError("Japan Customs growth or quantity lacks its native operand")
                markers = [
                    f"{name} YoY marker {raw}"
                    for name, raw in (("quantity", quantity_raw), ("value", value_raw))
                    if raw in ("ZENZO", "ZENGEN") or raw.startswith("*")
                ]
                rows.append(
                    TradeRow(
                        partner,
                        label,
                        direction,
                        commodity_id,
                        commodity_label,
                        edition,
                        value,
                        quantity,
                        unit,
                        value_yoy,
                        quantity_yoy,
                        DEFINITION + ("; " + "; ".join(markers) if markers else ""),
                    )
                )
            if seen != commodities.keys():
                raise ValueError("Japan Customs selected principal commodity coverage differs")
    for direction in directions:
        totals = header.findall(direction)
        if len(totals) != 1:
            raise ValueError("Japan Customs original lacks its monthly total")
        amount = _integer(_field(totals[0], "sogakutonen"))
        yoy = _percent(_field(totals[0], "nobiritsu"))
        total = next(
            row
            for row in rows
            if row.direction == direction
            and row.partner_code == "WORLD"
            and row.commodity_id == "total"
        )
        if amount is None or (amount, yoy) != (total.value_million_jpy, total.value_yoy_percent):
            raise ValueError("Japan Customs header and WORLD total differ")
    return tuple(rows)


def read_country_trade_rows_from_root(
    root: Element, *, release: MonthlyRelease
) -> tuple[CountryTradeRow, ...]:
    """Read the six country totals from the separate area/country table."""
    sections = root.findall("chiikikunisogaku")
    if len(sections) != 1 or _field(sections[0], "taishokikan") != _month_text(
        release.period_start
    ):
        raise ValueError("Japan Customs country-total table month differs")
    # This page independently repeats the header's world totals.
    selected: dict[str, Element] = {}
    expected = {"Grand Total": "0", **dict.fromkeys(COUNTRY_TOTALS.values(), "2")}
    for item in sections[0].findall("chiikikunisogakuinfo"):
        label = _field(item, "chiikikuni")
        if label not in expected:
            continue
        if label in selected or _field(item, "chiikikunikbn") != expected[label]:
            raise ValueError("duplicate or invalid Japan Customs selected country total")
        selected[label] = item
    if selected.keys() != expected.keys():
        raise ValueError("Japan Customs selected country-total coverage differs")

    directions: tuple[TradeDirection, ...] = ("export", "import")
    header = root.findall("sogakutsuki")[0]
    for direction in directions:
        totals = header.findall(direction)
        if len(totals) != 1:
            raise ValueError("Japan Customs original lacks its monthly total")
        amount = _integer(_field(totals[0], "sogakutonen"))
        yoy = _percent(_field(totals[0], "nobiritsu"))
        grand = selected["Grand Total"]
        if amount is None or (amount, yoy) != (
            _integer(_field(grand, direction + "kagakue")),
            _percent(_field(grand, direction + "nobiritsu")),
        ):
            raise ValueError("Japan Customs header and country-table WORLD total differ")

    _, export_edition, import_edition = _EDITIONS[release.edition_code]
    rows = []
    for code, label in COUNTRY_TOTALS.items():
        item = selected[label]
        markers = []
        values: list[tuple[int | None, float | None]] = []
        for direction in directions:
            amount = _integer(_field(item, direction + "kagakue"))
            raw = _field(item, direction + "nobiritsu")
            yoy = None if raw == "ZENGEN" else _percent(raw)
            if amount is None and yoy is not None:
                raise ValueError("Japan Customs country-total growth lacks its native amount")
            if raw in ("ZENZO", "ZENGEN") or raw.startswith("*"):
                markers.append(f"{direction} value YoY marker {raw}")
            values.append((amount, yoy))
        (export_value, export_yoy), (import_value, import_yoy) = values
        rows.append(
            CountryTradeRow(
                code,
                label,
                export_edition,
                import_edition,
                export_value,
                export_yoy,
                import_value,
                import_yoy,
                COUNTRY_TOTAL_DEFINITION + ("; " + "; ".join(markers) if markers else ""),
            )
        )
    return tuple(rows)
