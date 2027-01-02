"""U.S. Treasury TIC monthly press-release table, with its published sign conventions."""

from __future__ import annotations

import calendar
import math
import re
from dataclasses import dataclass
from datetime import date, datetime
from typing import Literal
from zoneinfo import ZoneInfo

from baibai_engine.data_collection.providers.html import Node, parse_html

SOURCE_ID = "world_us_tic_monthly"
INDEX_URL = (
    "https://home.treasury.gov/data/treasury-international-capital-tic-system/"
    "tic-press-releases-by-topic/"
)
TERMS_URL = "https://home.treasury.gov/subfooter/site-policies-and-notices"
SERIES_ID = "monthly-cross-border-financial-flows"
_BASE_URL = "https://home.treasury.gov"
_WASHINGTON = ZoneInfo("America/New_York")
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
_TITLE = "TIC Monthly Reports on Cross-Border Financial Flows"
_UNIT = "(Billions of dollars, not seasonally adjusted)"
Measure = Literal[
    "securities_transaction",
    "other_acquisition_adjustment",
    "adjusted_acquisition",
    "custody_liability_change",
    "bank_liability_change",
    "mixed_portfolio_inflow",
]
Sector = Literal["total", "private", "official"]
Basis = Literal[
    "foreign_net_us_acquisition",
    "us_net_foreign_sales",
    "net_long_term_inflow",
    "foreign_liability_increase",
    "bank_net_liability_increase",
    "net_dollar_portfolio_inflow",
]


@dataclass(frozen=True, slots=True)
class MonthlyRelease:
    period_start: date
    published_on: date
    url: str

    @property
    def period_end(self) -> date:
        first = self.period_start
        return first.replace(day=calendar.monthrange(first.year, first.month)[1])

    @property
    def edition(self) -> str:
        return f"Treasury TIC {self.period_start:%Y-%m} monthly release"


@dataclass(frozen=True, slots=True)
class Line:
    series_id: str
    label: str
    measure: Measure
    sector: Sector
    basis: Basis


# These source lines are overlapping subtotals, not independently additive flows.
# Labels include the provider's footnote markers, which carry the sign and scope.
_LINES = {
    3: Line(
        "domestic_long_term",
        "Domestic Securities, net U.S. sales (line 1 less line 2) /1",
        "securities_transaction",
        "total",
        "foreign_net_us_acquisition",
    ),
    4: Line(
        "domestic_long_term_private",
        "Private, net /2",
        "securities_transaction",
        "private",
        "foreign_net_us_acquisition",
    ),
    5: Line(
        "domestic_treasury_bonds_notes_private",
        "Treasury Bonds & Notes, net",
        "securities_transaction",
        "private",
        "foreign_net_us_acquisition",
    ),
    6: Line(
        "domestic_agency_bonds_private",
        "Gov't Agency Bonds, net",
        "securities_transaction",
        "private",
        "foreign_net_us_acquisition",
    ),
    7: Line(
        "domestic_corporate_bonds_private",
        "Corporate Bonds, net",
        "securities_transaction",
        "private",
        "foreign_net_us_acquisition",
    ),
    8: Line(
        "domestic_equities_private",
        "Equities, net",
        "securities_transaction",
        "private",
        "foreign_net_us_acquisition",
    ),
    9: Line(
        "domestic_long_term_official",
        "Official, net /3",
        "securities_transaction",
        "official",
        "foreign_net_us_acquisition",
    ),
    10: Line(
        "domestic_treasury_bonds_notes_official",
        "Treasury Bonds & Notes, net",
        "securities_transaction",
        "official",
        "foreign_net_us_acquisition",
    ),
    11: Line(
        "domestic_agency_bonds_official",
        "Gov't Agency Bonds, net",
        "securities_transaction",
        "official",
        "foreign_net_us_acquisition",
    ),
    12: Line(
        "domestic_corporate_bonds_official",
        "Corporate Bonds, net",
        "securities_transaction",
        "official",
        "foreign_net_us_acquisition",
    ),
    13: Line(
        "domestic_equities_official",
        "Equities, net",
        "securities_transaction",
        "official",
        "foreign_net_us_acquisition",
    ),
    16: Line(
        "foreign_long_term",
        "Foreign Securities, net U.S. sales (line 14 less line 15) /4",
        "securities_transaction",
        "total",
        "us_net_foreign_sales",
    ),
    17: Line(
        "foreign_bonds",
        "Foreign Bonds, net",
        "securities_transaction",
        "total",
        "us_net_foreign_sales",
    ),
    18: Line(
        "foreign_equities",
        "Foreign Equities, net",
        "securities_transaction",
        "total",
        "us_net_foreign_sales",
    ),
    19: Line(
        "net_long_term_transactions",
        "Net Long-Term Securities Transactions (lines 3 and 16):",
        "securities_transaction",
        "total",
        "net_long_term_inflow",
    ),
    20: Line(
        "other_long_term_acquisitions",
        "Other Acquisitions of Long-Term Securities, net /5",
        "other_acquisition_adjustment",
        "total",
        "net_long_term_inflow",
    ),
    21: Line(
        "net_long_term_acquisitions",
        "Net Foreign Acquisition of Long-Term Securities (lines 19 and 20):",
        "adjusted_acquisition",
        "total",
        "net_long_term_inflow",
    ),
    22: Line(
        "short_term_custody",
        "Increase in Foreign Holdings of Dollar-Denominated Short-Term "
        "U.S. Securities and Other Custody Liabilities: /6",
        "custody_liability_change",
        "total",
        "foreign_liability_increase",
    ),
    23: Line(
        "treasury_bills",
        "U.S. Treasury Bills",
        "custody_liability_change",
        "total",
        "foreign_liability_increase",
    ),
    24: Line(
        "treasury_bills_private",
        "Private, net",
        "custody_liability_change",
        "private",
        "foreign_liability_increase",
    ),
    25: Line(
        "treasury_bills_official",
        "Official, net",
        "custody_liability_change",
        "official",
        "foreign_liability_increase",
    ),
    26: Line(
        "other_negotiable_liabilities",
        "Other Negotiable Instruments and Selected Other Liabilities: /7",
        "custody_liability_change",
        "total",
        "foreign_liability_increase",
    ),
    27: Line(
        "other_negotiable_liabilities_private",
        "Private, net",
        "custody_liability_change",
        "private",
        "foreign_liability_increase",
    ),
    28: Line(
        "other_negotiable_liabilities_official",
        "Official, net",
        "custody_liability_change",
        "official",
        "foreign_liability_increase",
    ),
    29: Line(
        "banks_net_dollar_liabilities",
        "Change in Banks' Own Net Dollar-Denominated Liabilities",
        "bank_liability_change",
        "total",
        "bank_net_liability_increase",
    ),
    30: Line(
        "monthly_portfolio_inflows",
        "Monthly Net Dollar-Denominated Portfolio Inflows (lines 21, 22, and 29) /8 /9",
        "mixed_portfolio_inflow",
        "total",
        "net_dollar_portfolio_inflow",
    ),
    31: Line(
        "monthly_portfolio_inflows_private",
        "Private, net",
        "mixed_portfolio_inflow",
        "private",
        "net_dollar_portfolio_inflow",
    ),
    32: Line(
        "monthly_portfolio_inflows_official",
        "Official, net",
        "mixed_portfolio_inflow",
        "official",
        "net_dollar_portfolio_inflow",
    ),
}
DEFINITION = (
    "U.S. Treasury TIC, reported USD billions, not seasonally adjusted; signed net amounts, "
    "overlapping lines are not additive. Foreign purchases of U.S. securities are positive; "
    "for foreign securities, positive is net U.S. sales, negative net U.S. purchases. "
    "Reported private includes international/regional organizations; private/official "
    "allocation has transaction bias. Other acquisition adjustments include "
    "estimated stock swaps and nonmarketable Treasury changes. Short-term and other custody "
    "liabilities and banks' net dollar liabilities are changes in reported positions, not "
    "securities trades. The monthly aggregate mixes these changes and long-term acquisitions; "
    "TIC excludes direct investment and does not identify ultimate investor countries. "
    "Long-term series and the dependent aggregate break at February 2023; the four months "
    "are from this release's vintage, not their original publication receipts."
)


@dataclass(frozen=True, slots=True)
class TicRow:
    period_start: date
    period_end: date
    source_line: int
    line: Line
    value_usd_billion: float


@dataclass(frozen=True, slots=True)
class TicTable:
    released_at: datetime
    rows: tuple[TicRow, ...]


def _text(value: str) -> str:
    return " ".join(value.split())


def _month(raw: str) -> date:
    match = re.fullmatch(r"([A-Za-z]+) (\d{4})", raw)
    if match is None or match[1] not in _MONTHS:
        raise ValueError("unsupported Treasury TIC reference month")
    return date(int(match[2]), _MONTHS.index(match[1]) + 1, 1)


def _validate_release(release: MonthlyRelease) -> None:
    if (
        release.period_start.day != 1
        or release.published_on <= release.period_end
        or not re.fullmatch(
            r"https://home\.treasury\.gov/news/press-releases/[a-z0-9]+", release.url
        )
    ):
        raise ValueError("invalid Treasury TIC monthly release identity")


def select_monthly_release(index: bytes, *, end: date) -> MonthlyRelease:
    root = parse_html(index.decode("utf-8"))
    candidates = [
        node
        for node in root.walk()
        if node.tag == "p"
        and _text(node.text()).startswith("Previous releases:")
        and "TIC Data for " in node.text()
    ]
    if len(candidates) != 1:
        raise ValueError("Treasury TIC monthly release index differs")
    releases: list[tuple[date, str, str]] = []
    for i, child in enumerate(candidates[0].children[:-1]):
        if not isinstance(child, Node) or child.tag != "a":
            continue
        label = candidates[0].children[i + 1]
        if not isinstance(label, str) or not _text(label).startswith("TIC Data for "):
            continue
        published = date.strptime(_text(child.text()), "%m/%d/%Y")
        if published <= end:
            releases.append(
                (published, _text(label).removeprefix("TIC Data for "), child.attrs.get("href", ""))
            )
    if not releases:
        raise ValueError("no eligible Treasury TIC monthly release")
    latest = max(item[0] for item in releases)
    selected = [item for item in releases if item[0] == latest]
    if len(selected) != 1:
        raise ValueError("ambiguous latest Treasury TIC monthly release")
    # Historical index entries include combined-month releases. Do not silently fall back
    # if the latest eligible issue uses a different format or an unsupported link.
    published, label, href = selected[0]
    release = MonthlyRelease(_month(label), published, _BASE_URL + href)
    _validate_release(release)
    return release


def _prior_months(first: date) -> tuple[date, ...]:
    month_index = first.year * 12 + first.month - 1
    return tuple(
        date(index // 12, index % 12 + 1, 1) for index in range(month_index - 3, month_index + 1)
    )


def _cells(row: Node) -> tuple[str, ...]:
    return tuple(
        _text(child.text())
        for child in row.children
        if isinstance(child, Node) and child.tag in ("td", "th")
    )


def _amount(raw: str) -> float:
    if not re.fullmatch(r"-?(?:\d+|\d{1,3}(?:,\d{3})+)\.\d", raw):
        raise ValueError("Treasury TIC reported one-decimal USD billion amount differs")
    value = float(raw.replace(",", ""))
    if not math.isfinite(value):
        raise ValueError("Treasury TIC reported amount is not finite")
    return value


def _publication(root: Node, release: MonthlyRelease) -> tuple[Node, datetime]:
    canonical = [
        node.attrs.get("href")
        for node in root.walk()
        if node.tag == "link" and node.attrs.get("rel") == "canonical"
    ]
    if canonical != [release.url]:
        raise ValueError("Treasury TIC canonical source URL differs")
    articles = [
        node
        for node in root.walk()
        if node.tag == "article"
        and node.attrs.get("about") == release.url.removeprefix(_BASE_URL) + "/"
    ]
    if len(articles) != 1:
        raise ValueError("Treasury TIC release article differs")
    article = articles[0]
    day = release.published_on
    clocks = [node for node in article.walk() if node.tag == "time"]
    if len(clocks) != 1 or article.attrs.get("data-news-date") != day.isoformat():
        raise ValueError("Treasury TIC publication date differs")
    released_at = datetime.fromisoformat(clocks[0].attrs.get("datetime", ""))
    if (
        released_at.utcoffset() is None
        or released_at.astimezone(_WASHINGTON).date() != day
        or _text(clocks[0].text()) != f"{_MONTHS[day.month - 1]} {day.day}, {day.year}"
        or f"TIC) data for {_MONTHS[release.period_start.month - 1]} {release.period_start.year}."
        not in _text(article.text())
    ):
        raise ValueError("Treasury TIC release date or reference month differs")
    return article, released_at


def read_tic_table(body: bytes, *, release: MonthlyRelease) -> TicTable:
    _validate_release(release)
    article, released_at = _publication(parse_html(body.decode("utf-8")), release)
    tables = [
        node for node in article.walk() if node.tag == "table" and _TITLE in _text(node.text())
    ]
    if len(tables) != 1:
        raise ValueError("Treasury TIC monthly table differs")
    cells = [_cells(row) for row in tables[0].walk() if row.tag == "tr"]
    if not any(_UNIT in row for row in cells) or not any(
        "12 Months Through" in row for row in cells
    ):
        raise ValueError("Treasury TIC unit or annual column definition differs")
    notes = " ".join(field for row in cells for field in row if field)
    if not all(
        meaning in notes
        for meaning in (
            "Net U.S. sales = Net foreign purchases of U.S. securities (+).",
            "negative entries indicate net U.S. purchases of foreign securities",
            "Includes international and regional organizations.",
            '"transaction bias"',
            "estimated foreign acquisitions of U.S. equity through stock swaps",
            "monthly changes in banks' and broker/dealers' custody liabilities",
            "do not include data on direct investment flows",
            "Series break at February 2023",
        )
    ):
        raise ValueError("Treasury TIC sign or scope notes differ")
    months = _prior_months(release.period_start)
    latest_month = _MONTHS[months[-1].month - 1][:3]
    monthly_headers = tuple(_MONTHS[month.month - 1][:3] for month in months)
    header = [
        i
        for i, row in enumerate(cells)
        if tuple(filter(None, row))[-4:] == monthly_headers and len(tuple(filter(None, row))) == 8
    ]
    if len(header) != 1:
        raise ValueError("Treasury TIC four monthly columns differ")
    labels = tuple(filter(None, cells[header[0]]))
    if (
        not all(re.fullmatch(r"\d{4}", value) for value in labels[:2])
        or int(labels[0]) + 1 != int(labels[1])
        or labels[2:4]
        != (
            f"{latest_month}-{(months[-1].year - 1) % 100:02d}",
            f"{latest_month}-{months[-1].year % 100:02d}",
        )
    ):
        raise ValueError("Treasury TIC annual and rolling-twelve-month columns differ")
    rows: list[TicRow] = []
    seen: set[int] = set()
    for i, row in enumerate(cells[header[0] + 1 :], header[0] + 1):
        if not row or not row[0].isdecimal():
            continue
        number = int(row[0])
        line = _LINES.get(number)
        if line is None:
            continue
        if number in seen:
            raise ValueError("duplicate Treasury TIC source line")
        seen.add(number)
        body_cells = row[1:]
        if number in (21, 22, 26):
            if (
                any(body_cells[-8:])
                or i + 1 == len(cells)
                or not cells[i + 1]
                or cells[i + 1][0] != ""
            ):
                raise ValueError("Treasury TIC multiline source row differs")
            body_cells += cells[i + 1]
        if len(body_cells) < 9 or _text(" ".join(body_cells[:-8])) != line.label:
            raise ValueError(f"Treasury TIC line {number} label differs")
        # Even the unused annual/TTM columns must be numeric, so the monthly suffix cannot shift.
        values = tuple(_amount(raw) for raw in body_cells[-8:])[-4:]
        for month, value in zip(months, values, strict=True):
            end = month.replace(day=calendar.monthrange(month.year, month.month)[1])
            rows.append(TicRow(month, end, number, line, value))
    if seen != _LINES.keys():
        raise ValueError("Treasury TIC monthly source lines are incomplete")
    return TicTable(released_at, tuple(rows))
