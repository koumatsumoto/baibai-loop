"""Read one SEC-filed GAAP fourth-quarter comparison, not a press feed."""

from dataclasses import dataclass
from datetime import UTC, date, datetime
from html.parser import HTMLParser
from re import fullmatch, search, sub
from urllib.parse import urljoin

from baibai_engine.data_collection.providers.sec_edgar import (
    SecPeriodicSubmissionMetadata,
    SecYearEndReleaseLead,
)
from baibai_engine.data_collection.providers.sec_filing_archive import (
    SecFilingDocumentQuery,
    SecFilingDocumentReceipt,
)
from baibai_engine.data_collection.providers.sec_filing_index import SecIndexDocument

_INCOME_TITLE = "consolidated statements of income"
_OPERATIONS_TITLE = "condensed consolidated statements of operations"
_UNAUDITED_OPERATIONS_TITLE = "unaudited consolidated condensed statements of operations"
_DATE_ROW_UNITS = "(in millions, except per share amounts)"
_QUARTER = "three months ended"
_YEAR = "twelve months ended"
_FISCAL_YEAR = "fiscal year ended"
_YEARS = "years ended"
_FOOTNOTED_SALES_TITLE = (
    _OPERATIONS_TITLE + " (unaudited) (in millions, except number of shares, "
    "which are reflected in thousands, and per-share amounts)"
)
_SPLIT_YEAR_TITLE = (
    _OPERATIONS_TITLE + " (in millions, except per share data) (unaudited) preliminary"
)
_MONTHS = (
    "january",
    "february",
    "march",
    "april",
    "may",
    "june",
    "july",
    "august",
    "september",
    "october",
    "november",
    "december",
)


@dataclass(frozen=True, slots=True)
class SecYearEndRelease:
    """Native three-month reported values; no unstated fiscal start or FY arithmetic."""

    issuer_cik: str
    annual_accession: str
    release_accession: str
    current_end: date
    prior_end: date
    current_revenue_usd: int
    prior_revenue_usd: int
    current_operating_income_usd: int
    prior_operating_income_usd: int
    accepted_at: datetime
    received_at: datetime
    index_receipt_id: str
    index_sha256: str
    exhibit_receipt_id: str
    exhibit_sha256: str
    exhibit_url: str


def _text(parts: list[str]) -> str:
    return " ".join(" ".join(parts).split())


@dataclass(frozen=True, slots=True)
class _Cell:
    text: str
    links: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _Table:
    prelude: str
    rows: tuple[tuple[_Cell, ...], ...]


class _ReleaseHTML(HTMLParser):
    """Extract the completed flat tables and surrounding SEC headings, not page behavior."""

    def __init__(self) -> None:
        super().__init__()
        self.outside: list[str] = []
        self.tables: list[_Table] = []
        self.complete = False
        self._depth = 0
        self._valid = False
        self._prelude = ""
        self._rows: list[tuple[_Cell, ...]] = []
        self._row: list[_Cell] | None = None
        self._cell: list[str] | None = None
        self._links: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "table":
            self._depth += 1
            if self._depth == 1:
                self._prelude = _text(self.outside)
                self.outside.clear()
                self._rows = []
                self._valid = True
            else:
                self._valid = False
        elif self._depth == 1:
            if tag == "tr":
                self._valid &= self._row is None
                self._row = []
            elif tag in ("td", "th") and self._row is not None:
                self._valid &= self._cell is None
                self._cell = []
                self._links = []
            elif tag == "a" and self._cell is not None:
                self._links.extend(href for key, href in attrs if key == "href" and href)

    def handle_endtag(self, tag: str) -> None:
        if tag == "table" and self._depth:
            self._depth -= 1
            if not self._depth:
                if self._valid and self._row is None and self._cell is None:
                    self.tables.append(_Table(self._prelude, tuple(self._rows)))
                self._row = None
                self._cell = None
        elif self._depth == 1:
            if tag in ("td", "th") and self._cell is not None and self._row is not None:
                self._row.append(_Cell(_text(self._cell), tuple(self._links)))
                self._cell = None
            elif tag == "tr" and self._row is not None:
                self._valid &= self._cell is None
                self._rows.append(tuple(self._row))
                self._row = None
        elif tag == "html":
            self.complete = True

    def handle_data(self, data: str) -> None:
        if self._depth == 1 and self._cell is not None:
            self._cell.append(data)
        elif not self._depth and self.cdata_elem is None and data.strip():
            self.outside.append(data)
            self.outside = self.outside[-16:]


def _read_html(
    raw: SecFilingDocumentReceipt, *, cutoff: datetime, index_complete: bool = False
) -> _ReleaseHTML | None:
    if (
        cutoff.utcoffset() is None
        or raw.status_code != 200
        or raw.transfer_failure is not None
        or raw.received_at > cutoff
    ):
        return None
    doc = _ReleaseHTML()
    try:
        doc.feed(raw.body.decode("utf-8-sig"))
        doc.close()
    except UnicodeError:
        return None
    return doc if doc.complete or index_complete else None


def _complete_year_end_index(
    index: SecFilingDocumentReceipt, lead: SecYearEndReleaseLead, *, cutoff: datetime
) -> bool:
    if (
        cutoff.utcoffset() is None
        or index.received_at > cutoff
        or index.status_code != 200
        or index.transfer_failure is not None
    ):
        return False
    try:
        text = index.body.decode("utf-8-sig")
        structure = SecIndexDocument(index.query.url)
        structure.feed(text)
        structure.close()
        # The archive transport has already established receipt completeness. The
        # native index footer may legitimately omit optional outer HTML end tags.
        complete = structure.native_end(text) if structure.is_native else structure.complete
        return (
            complete
            and structure.has_submission
            and structure.titles == [f"EDGAR Filing Documents for {lead.accession}"]
            and structure.report_end() == lead.report_date
        )
    except ValueError:
        return False


def sec_year_end_exhibit_query(
    index: SecFilingDocumentReceipt, lead: SecYearEndReleaseLead, *, cutoff: datetime
) -> SecFilingDocumentQuery | None:
    """Read the one EX-99.1 attachment listed by a same-accession SEC filing."""
    if (
        index.query != SecFilingDocumentQuery(lead.issuer_cik, lead.accession)
        or index.received_at < lead.accepted_at
    ):
        return None
    if not _complete_year_end_index(index, lead, cutoff=cutoff):
        return None
    doc = _read_html(index, cutoff=cutoff, index_complete=True)
    if doc is None:
        return None
    matches: list[_Cell] = []
    for table in doc.tables:
        if not table.rows or tuple(c.text for c in table.rows[0]) != (
            "Seq",
            "Description",
            "Document",
            "Type",
            "Size",
        ):
            continue
        matches.extend(
            row[2] for row in table.rows[1:] if len(row) == 5 and row[3].text == "EX-99.1"
        )
    if len(matches) != 1 or len(matches[0].links) != 1:
        return None
    href = matches[0].links[0]
    try:
        query = SecFilingDocumentQuery(lead.issuer_cik, lead.accession, href.rsplit("/", 1)[-1])
    except ValueError:
        return None
    if urljoin(index.query.url, href) != query.url:
        return None
    return query


def _day(text: str) -> date | None:
    match = fullmatch(r"([A-Za-z]{3,9})\.? (\d{1,2}), (\d{4})", text)
    if match is None:
        return None
    month, day, year = match.groups()
    name = month.lower()
    months = [i for i, full in enumerate(_MONTHS, 1) if name in (full, full[:3])]
    try:
        return date(int(year), months[0], int(day)) if months else None
    except ValueError:
        return None


def _amounts(row: tuple[_Cell, ...], scale: int) -> tuple[int, ...] | None:
    # SEC often lays out the dollar sign/parentheses in separate padding cells.
    values = " ".join(c.text for c in row[1:] if c.text).replace("$", "")
    values = values.replace(" ( ", " (").replace("( ", "(").replace(" )", ")")
    result = []
    for value in values.split():
        bracket = value.startswith("(") and value.endswith(")")
        unsigned = value[1:-1] if bracket else value
        if not fullmatch(r"\d{1,3}(?:,\d{3})+|\d+", unsigned):
            return None
        result.append((-1 if bracket else 1) * int(unsigned.replace(",", "")) * scale)
    return tuple(result)


def _four_dollar_amounts(row: tuple[_Cell, ...], scale: int) -> bool:
    # The dollar signs are monetary column evidence, not an inferred currency.
    return (
        sum(c.text.count("$") for c in row[1:]) == 4
        and all(c.text.count("$") <= 1 for c in row[1:])
        and len(_amounts(row, scale) or ()) == 4
    )


def _footnoted_sales_row(
    rows: tuple[tuple[_Cell, ...], ...], scale: int
) -> tuple[_Cell, ...] | None:
    # The first block is the primary consolidated statement. Later unfootnoted
    # segment/category totals must not replace its directly reported total.
    primary = [row for row in rows if any(c.text for c in row)][:4]
    if tuple(row[0].text.lower() for row in primary) != (
        "net sales:",
        "products",
        "services",
        "total net sales (1)",
    ):
        return None
    heading, products, services, total = primary
    if (
        any(c.text for c in heading[1:])
        or not _four_dollar_amounts(products, scale)
        or len(_amounts(services, scale) or ()) != 4
    ):
        return None
    return total


@dataclass(frozen=True, slots=True)
class _ReportedComparison:
    quarter: tuple[int, int, int, int]
    annual_incompatible: bool


def _reported_comparison(
    table: _Table,
    *,
    current_end: date,
    prior_end: date,
    expected_revenue_usd: tuple[int, int] | None,
    expected_operating_income_usd: tuple[int, int] | None,
    require_usd: bool,
) -> _ReportedComparison | None:
    rows = table.rows
    if len(rows) < 4:
        return None
    headings = [
        (i, tuple(c.text.lower() for c in row if c.text))
        for i, row in enumerate(rows)
        if tuple(c.text.lower() for c in row if c.text)
        in ((_QUARTER,), (_QUARTER, _YEAR), (_QUARTER, _FISCAL_YEAR), (_QUARTER, _YEARS))
    ]
    if len(headings) != 1:
        return None
    i, header = headings[0]
    if i + 1 == len(rows):
        return None
    title = " ".join((table.prelude, *(_text([c.text for c in row]) for row in rows[:i])))
    fiscal_year_layout = header == (_QUARTER, _FISCAL_YEAR)
    date_cells = tuple(c.text for c in rows[i + 1] if c.text)
    data_start = i + 2
    title_end = title.lower().rstrip()
    footnoted_sales_layout = header == (_QUARTER, _YEAR) and title_end.endswith(
        _FOOTNOTED_SALES_TITLE
    )
    split_year_layout = header == (_QUARTER, _YEARS)
    # AMAT reports the unit in the date row of this exact statement layout.
    date_units_layout = header == (_QUARTER, _YEAR) and title.lower().rstrip().endswith(
        _UNAUDITED_OPERATIONS_TITLE
    )
    profit_labels = {"operating income", "operating income (loss)"}
    if date_units_layout:
        if not date_cells or date_cells[0].lower() != _DATE_ROW_UNITS:
            return None
        statement_title = _UNAUDITED_OPERATIONS_TITLE
        revenue_labels, profit_labels = {"revenue"}, {"income from operations"}
        title += " " + date_cells[0]
        date_cells = date_cells[1:]
    elif fiscal_year_layout:
        statement_title = _OPERATIONS_TITLE
        revenue_labels = {"net revenue"}
    elif footnoted_sales_layout:
        statement_title = _OPERATIONS_TITLE
        revenue_labels = {"total net sales (1)"}
    elif split_year_layout:
        if not title_end.endswith(_SPLIT_YEAR_TITLE) or data_start >= len(rows):
            return None
        # This explicit grouped date layout has a month/day cell for each pair,
        # followed by four year cells. Parse the represented dates, not FY guesses.
        years = tuple(c.text for c in rows[data_start] if c.text)
        if len(date_cells) != 2 or len(years) != 4:
            return None
        date_cells = tuple(f"{date_cells[j // 2]} {year}" for j, year in enumerate(years))
        data_start += 1
        statement_title = _OPERATIONS_TITLE
        revenue_labels, profit_labels = {"net revenue"}, {"income from operations"}
    else:
        statement_title = _INCOME_TITLE
        revenue_labels = {"revenue", "net sales"}
    # Normalize only the heading probe; adjacent scope guards still decide.
    title = sub(r"\bnon\s*[-\u2010-\u2015]\s*gaap\b", "non-gaap", title.lower())
    prefix, income_title, title = title.rpartition(statement_title)
    excluded = ("non-gaap", "non gaap", "adjusted", "segment")
    if not income_title:
        return None
    # A substring of UNCONSOLIDATED, or a NON- / NON qualifier, is not the
    # explicitly consolidated statement. Only inspect the adjacent title.
    if search(r"\w$|\bnon[-\u2010-\u2015 ]+$", prefix):
        return None
    # Only inspect the adjacent heading qualifier, not earlier news-release prose.
    if search(r"\b(?:non[- ]gaap|adjusted|segment)[\s)\]:-]*(?:condensed\s*)?$", prefix):
        return None
    if any(word in title for word in excluded):
        return None
    units = [
        scale
        for phrase, scale in (("(in thousands", 1_000), ("(in millions", 1_000_000))
        if phrase in title
    ]
    if len(units) != 1 or search(r"(?:[€£]|\b(?:cad|aud|gbp|eur|cny|hkd|jpy)\b)", title):
        return None
    ends = tuple(_day(cell) for cell in date_cells)
    pair = (current_end, prior_end)
    if ends != (pair if len(header) == 1 else pair + pair):
        return None
    data = rows[data_start:]
    revenues = [row for row in data if row and row[0].text.lower() in revenue_labels]
    profits = [row for row in data if row and row[0].text.lower() in profit_labels]
    if len(revenues) != 1 or len(profits) != 1:
        return None
    if footnoted_sales_layout:
        if _footnoted_sales_row(data, units[0]) != revenues[0]:
            return None
    elif split_year_layout:
        if not _four_dollar_amounts(revenues[0], units[0]):
            return None
    elif not any("$" in c.text for c in revenues[0]):
        return None
    revenue, profit = (_amounts(row, units[0]) for row in (revenues[0], profits[0]))
    if revenue is None or profit is None or len(revenue) != len(ends) or len(profit) != len(ends):
        return None
    explicit_usd = search(r"\b(?:usd|u\.s\. dollars|us dollars)\b", title) is not None
    # The same table's annual columns can establish USD without assuming a dollar sign's unit.
    tied_to_annual_usd = (
        len(ends) == 4
        and revenue[2:] == expected_revenue_usd
        and profit[2:] == expected_operating_income_usd
    )
    # Operations-statement layouts need the same audited annual columns,
    # even when the exhibit explicitly states USD.
    operations_layout = (
        fiscal_year_layout or date_units_layout or footnoted_sales_layout or split_year_layout
    )
    if require_usd and not (tied_to_annual_usd or (explicit_usd and not operations_layout)):
        return None
    # Explicit currency does not reconcile a known, incompatible audited annual
    # column. Keep a potentially rounded difference within half the display unit.
    annual_incompatible = (
        len(ends) == 4
        and explicit_usd
        and not operations_layout
        and any(
            expected is not None
            and any(
                2 * abs(reported - actual) > units[0]
                for reported, actual in zip(column[2:], expected, strict=True)
            )
            for column, expected in (
                (revenue, expected_revenue_usd),
                (profit, expected_operating_income_usd),
            )
        )
    )
    return _ReportedComparison((revenue[0], revenue[1], profit[0], profit[1]), annual_incompatible)


def read_sec_year_end_release(
    index: SecFilingDocumentReceipt,
    exhibit: SecFilingDocumentReceipt,
    *,
    lead: SecYearEndReleaseLead,
    annual: SecPeriodicSubmissionMetadata,
    prior_end: date,
    cutoff: datetime,
    expected_annual_revenue_usd: tuple[int, int] | None,
    expected_annual_operating_income_usd: tuple[int, int] | None,
) -> SecYearEndRelease | None:
    """Bind an explicit USD consolidated GAAP quarterly pair to the selected FY."""
    if (
        annual.form != "10-K"
        or annual.issuer_cik != lead.issuer_cik
        or not 364 <= (annual.report_end - prior_end).days <= 371
        or cutoff.utcoffset() is None
        or not annual.report_end <= lead.report_date <= annual.accepted_at.astimezone(UTC).date()
        or lead.accepted_at > annual.accepted_at
        or max(annual.received_at, lead.received_at) > cutoff
        or exhibit.received_at < index.received_at
        or sec_year_end_exhibit_query(index, lead, cutoff=cutoff) != exhibit.query
    ):
        return None
    pair = _read_exhibit_comparison(
        exhibit,
        current_end=annual.report_end,
        prior_end=prior_end,
        cutoff=cutoff,
        expected_revenue_usd=expected_annual_revenue_usd,
        expected_operating_income_usd=expected_annual_operating_income_usd,
        require_usd=True,
    )
    if pair is None:
        return None
    return SecYearEndRelease(
        annual.issuer_cik,
        annual.accession,
        lead.accession,
        annual.report_end,
        prior_end,
        *pair,
        lead.accepted_at,
        exhibit.received_at,
        index.receipt_id,
        index.body_sha256,
        exhibit.receipt_id,
        exhibit.body_sha256,
        exhibit.query.url,
    )


def _read_exhibit_comparison(
    exhibit: SecFilingDocumentReceipt,
    *,
    current_end: date,
    prior_end: date,
    cutoff: datetime,
    expected_revenue_usd: tuple[int, int] | None = None,
    expected_operating_income_usd: tuple[int, int] | None = None,
    require_usd: bool,
) -> tuple[int, int, int, int] | None:
    doc = _read_html(exhibit, cutoff=cutoff)
    if doc is None:
        return None
    # Reject a second eligible table rather than choosing a convenient answer.
    pairs = [
        amounts
        for table in doc.tables
        if (
            amounts := _reported_comparison(
                table,
                current_end=current_end,
                prior_end=prior_end,
                expected_revenue_usd=expected_revenue_usd,
                expected_operating_income_usd=expected_operating_income_usd,
                require_usd=require_usd,
            )
        )
        is not None
    ]
    # Do not promote the other table by discarding a known incompatible
    # annual comparison before deciding whether the exhibit is unambiguous.
    return pairs[0].quarter if len(pairs) == 1 and not pairs[0].annual_incompatible else None


def is_sec_year_end_exhibit_candidate(
    exhibit: SecFilingDocumentReceipt, *, current_end: date, prior_end: date, cutoff: datetime
) -> bool:
    """Archive a matching table candidate; the later immutable read still verifies USD."""
    return (
        _read_exhibit_comparison(
            exhibit,
            current_end=current_end,
            prior_end=prior_end,
            cutoff=cutoff,
            require_usd=False,
        )
        is not None
    )
