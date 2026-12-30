"""Retained JGAAP Q1/Q3 balance-sheet display facts, not a new current balance or valuation."""

from __future__ import annotations

import hashlib
import io
import re
import unicodedata
from collections.abc import Sequence
from datetime import date, datetime, timedelta
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict

from baibai_engine.machine_analysis.observations.financials.pdf_statements import (
    disclosure_identity,
)
from baibai_engine.primitives.time import JST

REVISION = "quarterly-balance-display-v3"
type Basis = Literal["consolidated", "nonconsolidated"]
type Unit = Literal["JPY_million", "JPY_thousand"]
type Section = Literal[
    "current_assets", "fixed_assets", "current_liabilities", "fixed_liabilities", "net_assets"
]
type Metric = Literal[
    "cash_and_deposits",
    "cash_and_cash_equivalents",
    "investment_securities",
    "short_term_borrowings",
    "current_long_term_borrowings",
    "long_term_borrowings",
    "current_bonds",
    "long_term_bonds",
    "current_lease_liabilities",
    "long_term_lease_liabilities",
    "noncontrolling_interests",
]
_DATE = r"(\d{4})年(\d{1,2})月(\d{1,2})日"
_CELL = r"(?:[△−-]?(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)|[-−―])"
_TITLE = r"(\d{4})年(\d{1,2})月期第([13])四半期決算短信〔日本基準〕\((連結|非連結)\)"
_ROWS: dict[Section, dict[str, Metric]] = {
    "current_assets": {
        "現金及び預金": "cash_and_deposits",
        "現金及び現金同等物": "cash_and_cash_equivalents",
    },
    "fixed_assets": {"投資有価証券": "investment_securities"},
    "current_liabilities": {
        "短期借入金": "short_term_borrowings",
        "1年内返済予定の長期借入金": "current_long_term_borrowings",
        "1年内償還予定の社債": "current_bonds",
        "社債": "current_bonds",
        "リース債務": "current_lease_liabilities",
        "リース負債": "current_lease_liabilities",
    },
    "fixed_liabilities": {
        "長期借入金": "long_term_borrowings",
        "社債": "long_term_bonds",
        "リース債務": "long_term_lease_liabilities",
        "リース負債": "long_term_lease_liabilities",
    },
    "net_assets": {"非支配株主持分": "noncontrolling_interests"},
}
_SECTIONS: dict[str, Section] = {
    "流動資産": "current_assets",
    "固定資産": "fixed_assets",
    "流動負債": "current_liabilities",
    "固定負債": "fixed_liabilities",
    "純資産の部": "net_assets",
}
_DEBT_SECTIONS = frozenset({"current_liabilities", "fixed_liabilities"})


class BalanceDisplayRow(BaseModel):
    """A particular displayed table row; None is a printed dash, not a missing row or zero."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    metric: Metric
    section: Section
    label: str
    pdf_page: int
    prior_display: int | None
    current_display: int | None
    prior_text: str
    current_text: str


class QuarterlyBalanceEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    ticker: str
    disclosure_number: str
    source_url: str
    source_sha256: str
    bundle_id: str
    resource_name: str
    received_at: AwareDatetime
    known_at: AwareDatetime
    as_of: date
    published_on: date | None = None
    statement_basis: Basis | None = None
    accounting_standard: Literal["JP"] | None = None
    prior_period_end: date | None = None
    current_period_end: date | None = None
    unit: Unit | None = None
    rounding: Literal["truncate_below_unit", "unspecified"] = "unspecified"
    precision_kind: Literal["published_display_not_unrounded"] = "published_display_not_unrounded"
    read_semantics: Literal["one_retained_document_not_latest_balance"] = (
        "one_retained_document_not_latest_balance"
    )
    rows: tuple[BalanceDisplayRow, ...] = ()
    # Only the explicit numeric debt rows. An absent loan/lease/bond line may be
    # included in another liability line; neither this sum nor cash minus it is
    # a proof of total debt, net cash, or distributable ordinary-shareholder cash.
    prior_debt_components_display_sum: int | None = None
    current_debt_components_display_sum: int | None = None
    debt_coverage: Literal["display_lower_bound_only_not_total", "not_observed"] = "not_observed"
    extractor_revision: str = REVISION
    reason: str | None = None


def _compact(text: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))


def _require(condition: bool, reason: str) -> None:
    if not condition:
        raise ValueError(reason)


def _day(parts: Sequence[str]) -> date:
    return date(*(int(value) for value in parts))


def _number(text: str) -> int | None:
    if text in {"-", "−", "―"}:
        return None
    return int(text.replace(",", "").replace("△", "-").replace("−", "-"))


def _pair(line: str, label: str) -> tuple[str, str]:
    match = re.fullmatch(rf"\s*{re.escape(label)}\s+({_CELL})\s+({_CELL})\s*", line)
    _require(match is not None, "balance_display_row_unknown:" + label)
    assert match is not None
    return match[1], match[2]


def _required_total(page: str, label: str) -> tuple[int, int]:
    lines = [line.strip() for line in page.splitlines() if re.match(rf"\s*{label}\s", line)]
    _require(len(lines) == 1, "balance_total_missing_or_ambiguous:" + label)
    prior, current = map(_number, _pair(lines[0], label))
    _require(prior is not None and current is not None, "balance_total_missing:" + label)
    assert prior is not None
    assert current is not None
    return prior, current


def _headline_amounts(
    first: str, fiscal_year: int, fiscal_month: int, quarter: str
) -> tuple[tuple[int, int], tuple[int, int]]:
    lines = [line.strip() for line in first.splitlines() if line.strip()]
    base_heading = "総資産純資産自己資本比率"
    bps_heading = base_heading + "1株当たり純資産"
    indices = [i for i, line in enumerate(lines) if _compact(line) in {base_heading, bps_heading}]
    _require(len(indices) == 1, "balance_headline_unknown")
    idx = indices[0]
    has_bps = _compact(lines[idx]) == bps_heading
    heading_unit = "百万円百万円%" + ("円銭" if has_bps else "")
    _require(
        idx + 3 < len(lines) and _compact(lines[idx + 1]) == heading_unit,
        "balance_headline_unit_unknown",
    )
    # Some JGAAP quarterly covers include the explicitly headed per-share net assets
    # column. It is not another balance-sheet total; accept only its yen/cents
    # display or a printed dash, never an arbitrary trailing number.
    bps_cell = (
        r"\s+(?:[△−-]?(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)\.[0-9]{2}|[-−―])" if has_bps else ""
    )
    values: list[tuple[int, int]] = []
    for index, suffix, year in (
        (idx + 2, f"第{quarter}四半期", fiscal_year),
        (idx + 3, "", fiscal_year - 1),
    ):
        match = re.fullmatch(
            rf"{year}年\s*{fiscal_month}月期\s*{suffix}\s+({_CELL})\s+({_CELL})\s+(?:[△−-]?[0-9]+(?:\.[0-9]+)?|[-−―]){bps_cell}",
            lines[index],
        )
        _require(match is not None, "balance_headline_columns_unknown")
        assert match is not None
        assets, equity = _number(match[1]), _number(match[2])
        _require(assets is not None and equity is not None, "balance_headline_amount_missing")
        assert assets is not None
        assert equity is not None
        values.append((assets, equity))
    return (values[1][0], values[0][0]), (values[1][1], values[0][1])


def _frame(page: str, marker: str, basis: Basis, quarter: str) -> tuple[Unit, date, date]:
    prefix = _compact(page.split(marker, 1)[0])
    units = re.findall(r"\(単位:(百万円|千円)\)", prefix)
    _require(len(units) == 1, "balance_statement_unit_unknown")
    unit: Unit = "JPY_million" if units[0] == "百万円" else "JPY_thousand"
    prior, current = (
        ("前連結会計年度", f"当第{quarter}四半期連結会計期間")
        if basis == "consolidated"
        else ("前事業年度", f"当第{quarter}四半期会計期間")
    )
    headings = re.findall(prior + r"\(" + _DATE + r"\)" + current + r"\(" + _DATE + r"\)", prefix)
    _require(len(headings) == 1, "balance_statement_columns_unknown")
    parts = headings[0]
    return unit, _day(parts[:3]), _day(parts[3:])


def _display_million(value: int, unit: Unit) -> int:
    if unit == "JPY_million":
        return value
    return (-1 if value < 0 else 1) * (abs(value) // 1000)


def _table_segment(page: str, first: str, last: str) -> str:
    """Outside the statement rows, a note with a similar label is not a fact."""
    _require(
        len(re.findall(rf"(?m)^\s*{first}\s*$", page)) == 1,
        "balance_statement_section_ambiguous:" + first,
    )
    matches = list(
        re.finditer(rf"(?ms)^\s*{first}\s*\n(.*?)^\s*{last}\s+{_CELL}\s+{_CELL}\s*$", page)
    )
    _require(len(matches) == 1, "balance_statement_section_unknown:" + first)
    return first + "\n" + matches[0].group(1)


def _table_rows(pages: Sequence[tuple[int, str]]) -> tuple[BalanceDisplayRow, ...]:
    rows: list[BalanceDisplayRow] = []
    seen: set[Metric] = set()
    for page, text in pages:
        section: Section | None = None
        for raw in text.splitlines():
            line = raw.strip()
            if line in ("資産の部", "負債の部") or re.match(
                r"(?:流動資産合計|固定資産合計|流動負債合計|固定負債合計|純資産合計)\s", line
            ):
                section = None
            elif line in _SECTIONS:
                section = _SECTIONS[line]
            if section is None:
                continue
            for label, metric in _ROWS[section].items():
                if not re.match(rf"{re.escape(label)}(?:\s|$)", line):
                    continue
                prior_text, current_text = _pair(line, label)
                prior, current = _number(prior_text), _number(current_text)
                _require(metric not in seen, "balance_duplicate_metric:" + metric)
                _require(
                    metric == "noncontrolling_interests"
                    or all(v is None or v >= 0 for v in (prior, current)),
                    "balance_negative_component:" + metric,
                )
                seen.add(metric)
                rows.append(
                    BalanceDisplayRow(
                        metric=metric,
                        section=section,
                        label=label,
                        pdf_page=page,
                        prior_display=prior,
                        current_display=current,
                        prior_text=prior_text,
                        current_text=current_text,
                    )
                )
    _require(bool(rows), "balance_selected_rows_missing")
    return tuple(rows)


def _debt_sums(rows: Sequence[BalanceDisplayRow]) -> tuple[int | None, int | None]:
    debt = [row for row in rows if row.section in _DEBT_SECTIONS]
    prior = [row.prior_display for row in debt if row.prior_display is not None]
    current = [row.current_display for row in debt if row.current_display is not None]
    return (sum(prior) if prior else None, sum(current) if current else None)


def extract_quarterly_balance_pages(
    base: QuarterlyBalanceEvidence, pages: Sequence[str]
) -> QuarterlyBalanceEvidence:
    """Finite source layout proof, preserving displayed precision and exact source-row identity."""
    try:
        _require(bool(pages), "balance_pdf_pages_missing")
        _require(base.received_at <= base.known_at, "balance_receipt_after_cutoff")
        first = unicodedata.normalize("NFKC", pages[0])
        compact = _compact(first)
        titles = re.findall(_TITLE, compact)
        _require(len(titles) == 1, "balance_accounting_scope_unsupported")
        year_text, month_text, quarter, scope = titles[0]
        year, month = int(year_text), int(month_text)
        basis: Basis = "consolidated" if scope == "連結" else "nonconsolidated"
        codes = re.findall(r"コ\s*ー\s*ド\s*番\s*号\s*([0-9A-Z]{4})(?=\s|$)", first)
        _require(codes == [base.ticker], "balance_issuer_mismatch")
        _require("百万円未満切捨て" in compact, "balance_headline_rounding_unknown")
        days = re.findall(r"(?m)^\s*" + _DATE + r"\s*$", first)
        _require(len(days) == 1, "balance_publication_date_unknown")
        published = _day(days[0])
        _require(
            published
            <= min(
                base.as_of,
                base.received_at.astimezone(JST).date(),
                base.known_at.astimezone(JST).date(),
            ),
            "balance_publication_after_cutoff",
        )
        prefix = "連結" if basis == "consolidated" else ""
        periods = re.findall(
            rf"1\.{year}年{month}月期第{quarter}四半期の{prefix}業績\("
            + _DATE
            + r"[~〜]"
            + _DATE
            + r"\)",
            compact,
        )
        _require(len(periods) == 1, "balance_cover_period_unknown")
        current_start, current_end = _day(periods[0][:3]), _day(periods[0][3:])
        _require(current_start <= current_end <= published, "balance_cover_period_invalid")
        prior_end = current_start - timedelta(days=1)
        headline_assets, headline_equity = _headline_amounts(first, year, month, quarter)
        normalized = [unicodedata.normalize("NFKC", page) for page in pages]
        title = f"四半期{prefix}貸借対照表"
        asset_pages = [
            i
            for i, page in enumerate(normalized)
            if re.search(rf"(?m)^\s*(?:\([0-9]+\)\s*)?{title}\s*$", page)
            and re.search(r"(?m)^\s*資産の部\s*$", page)
        ]
        _require(len(asset_pages) == 1, "balance_statement_missing_or_ambiguous")
        index = asset_pages[0]
        asset_page = normalized[index]
        unit, table_prior, table_current = _frame(asset_page, "資産の部", basis, quarter)
        _require(
            (table_prior, table_current) == (prior_end, current_end), "balance_period_mismatch"
        )
        page_identity = f"({base.ticker}){year}年{month}月期第{quarter}四半期決算短信"
        _require(page_identity in _compact(asset_page), "balance_statement_issuer_mismatch")
        chosen = [(index + 1, _table_segment(asset_page, "資産の部", "資産合計"))]
        if re.search(r"(?m)^\s*負債の部\s*$", asset_page):
            debt_page = asset_page
            debt_page_number = index + 1
        else:
            _require(index + 1 < len(normalized), "balance_liabilities_page_missing")
            debt_page = normalized[index + 1]
            _require(
                re.search(r"(?m)^\s*負債の部\s*$", debt_page) is not None
                and re.search(r"(?m)^\s*資産の部\s*$", debt_page) is None,
                "balance_liabilities_page_missing",
            )
            _require(
                _frame(debt_page, "負債の部", basis, quarter) == (unit, prior_end, current_end),
                "balance_liabilities_frame_mismatch",
            )
            debt_page_number = index + 2
        _require(page_identity in _compact(debt_page), "balance_statement_issuer_mismatch")
        chosen.append((debt_page_number, _table_segment(debt_page, "負債の部", "負債純資産合計")))
        _require(
            re.search(r"(?m)^\s*純資産の部\s*$", debt_page) is not None,
            "balance_net_assets_missing",
        )
        assets_total = _required_total(asset_page, "資産合計")
        equity_total = _required_total(debt_page, "純資産合計")
        _require(
            assets_total == _required_total(debt_page, "負債純資産合計"), "balance_total_conflict"
        )
        _require(
            tuple(_display_million(v, unit) for v in assets_total) == headline_assets
            and tuple(_display_million(v, unit) for v in equity_total) == headline_equity,
            "balance_headline_total_conflict",
        )
        rows = _table_rows(chosen)
        _require(
            basis == "consolidated"
            or not any(row.metric == "noncontrolling_interests" for row in rows),
            "balance_nonconsolidated_nci_conflict",
        )
        prior_debt, current_debt = _debt_sums(rows)
        return base.model_copy(
            update={
                "published_on": published,
                "statement_basis": basis,
                "accounting_standard": "JP",
                "prior_period_end": prior_end,
                "current_period_end": current_end,
                "unit": unit,
                "rounding": "truncate_below_unit" if unit == "JPY_million" else "unspecified",
                "rows": rows,
                "prior_debt_components_display_sum": prior_debt,
                "current_debt_components_display_sum": current_debt,
                "debt_coverage": "display_lower_bound_only_not_total"
                if prior_debt is not None or current_debt is not None
                else "not_observed",
            }
        )
    except ValueError as error:
        return base.model_copy(update={"reason": str(error)})


def extract_quarterly_balance_sheet(
    *,
    content: bytes,
    source_url: str,
    received_at: datetime,
    bundle_id: str,
    resource_name: str,
    as_of: date,
    known_at: datetime,
) -> QuarterlyBalanceEvidence:
    """Read only one explicit actual disclosure. The retained-bundle owner checks completeness."""
    ticker, disclosure = disclosure_identity(source_url)
    if resource_name != "pdf:" + disclosure:
        raise ValueError("balance_actual_disclosure_identity_mismatch")
    base = QuarterlyBalanceEvidence(
        ticker=ticker,
        disclosure_number=disclosure,
        source_url=source_url,
        source_sha256=hashlib.sha256(content).hexdigest(),
        bundle_id=bundle_id,
        resource_name=resource_name,
        received_at=received_at,
        as_of=as_of,
        known_at=known_at,
    )
    if received_at > known_at:
        return base.model_copy(update={"reason": "balance_receipt_after_cutoff"})
    if len(content) > 16 * 1024 * 1024 or not content.startswith(b"%PDF-"):
        return base.model_copy(update={"reason": "balance_pdf_format_or_size_unsupported"})
    from pypdf import PdfReader
    from pypdf.errors import PdfReadError

    try:
        reader = PdfReader(io.BytesIO(content))
        if len(reader.pages) > 80:
            return base.model_copy(update={"reason": "balance_pdf_page_limit"})
        return extract_quarterly_balance_pages(base, [page.extract_text() for page in reader.pages])
    except (PdfReadError, ValueError, KeyError) as error:
        return base.model_copy(update={"reason": "balance_pdf_read_failed:" + type(error).__name__})
