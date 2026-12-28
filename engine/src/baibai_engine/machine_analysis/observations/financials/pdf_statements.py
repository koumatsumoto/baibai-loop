"""JPX保存PDFの明示された組替・遡及比較。表示額の精度を残し、XBRL値を偽造しない。"""

from __future__ import annotations

import hashlib
import io
import re
import unicodedata
from calendar import monthrange
from collections.abc import Sequence
from datetime import date, datetime, timedelta
from typing import Literal
from urllib.parse import urlparse

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from baibai_engine.machine_analysis.observations.financials.financial_periods import (
    is_annual_period,
    prior_year_dates_match,
)
from baibai_engine.primitives.dates import add_months_clamped
from baibai_engine.primitives.time import JST

REVISION = "pdf-restated-display-statements-v7-ifrs-presentation"
type Metric = Literal["sales", "operating_profit", "parent_profit"]
_ROWS: dict[Metric, tuple[str, ...]] = {
    "sales": ("売上高", "売上収益"),
    "operating_profit": ("営業利益",),
    "parent_profit": ("親会社の所有者",),
}
_DATE = r"(\d{4})年(\d{1,2})月(\d{1,2})日"


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class DisplayPair(Contract):
    metric: Metric
    current: int
    comparative: int
    current_text: str
    comparative_text: str
    pdf_page: int
    table: str
    row: str
    current_column: Literal[2] | None = 2
    comparative_column: Literal[1] | None = 1
    headline_crosscheck_page: Literal[1] | None = 1
    current_row: str | None = None
    comparative_row: str | None = None


class RestatedAnnualReference(Contract):
    """予想表の参考実績。予想値でも、過去の決算短信の訂正原本でもない。"""

    fiscal_year_end: date
    amounts: dict[Metric, int]
    pdf_page: int
    basis_text: str
    row: str


class IncomePresentation(Contract):
    """Identified income-statement reclassification, not common economic scope."""

    kind: Literal["rental_income_and_expense_to_operating"]
    note_page: int
    note_text: str


class PdfStatement(Contract):
    ticker: str
    disclosure_number: str
    source_url: str
    source_sha256: str
    bundle_id: str
    resource_name: str
    received_at: AwareDatetime
    published_on: date | None = None
    publication_precision: Literal["date_only"] = "date_only"
    extractor_revision: str = REVISION
    accounting_standard: Literal["IFRS", "JP"] | None = None
    statement_basis: Literal["consolidated"] | None = None
    unit: Literal["JPY_million"] | None = None
    rounding: Literal["truncate_below_unit", "unspecified"] | None = None
    precision_kind: Literal["published_display_not_unrounded"] = "published_display_not_unrounded"
    current_start: date | None = None
    current_end: date | None = None
    comparative_start: date | None = None
    comparative_end: date | None = None
    comparative_basis_page: int | None = None
    comparative_basis_text: str | None = None
    income_presentation: IncomePresentation | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    pairs: tuple[DisplayPair, ...] = ()
    annual_reference: RestatedAnnualReference | None = None
    reason: str | None = None


class DisplayArithmetic(Contract):
    metric: Metric
    amount: int
    unit: Literal["JPY_million"] = "JPY_million"
    precision_kind: Literal["derived_from_truncated_display_amounts"] = (
        "derived_from_truncated_display_amounts"
    )
    formula: Literal["current - comparative", "annual + current - comparative"]
    # Pointers resolve into the retained statements in this same supplement.
    current_sha256: str
    annual_sha256: str | None = None
    period_start: date | None = None
    period_end: date


class PdfSupplement(Contract):
    revision: str = REVISION
    read_semantics: Literal["retained_document_vintages_not_canonical_earnings"] = (
        "retained_document_vintages_not_canonical_earnings"
    )
    correction_coverage: Literal["retained_inputs_only_not_exhaustive"] = (
        "retained_inputs_only_not_exhaustive"
    )
    statements: tuple[PdfStatement, ...]
    comparisons: tuple[DisplayArithmetic, ...] = ()
    ttm: tuple[DisplayArithmetic, ...] = ()
    unresolved: tuple[str, ...] = ()


def disclosure_identity(url: str) -> tuple[str, str]:
    parsed = urlparse(url)
    match = re.fullmatch(r"/disc/([0-9A-Z]{4})0/1401(\d{14})\.pdf", parsed.path)
    if (
        parsed.scheme != "https"
        or parsed.netloc != "www2.jpx.co.jp"
        or parsed.query
        or parsed.fragment
        or match is None
    ):
        raise ValueError("unsupported JPX financial PDF URL")
    return match[1], match[2]


def _compact(text: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))


def _require(condition: bool, reason: str) -> None:
    if not condition:
        raise ValueError(reason)


def _date(parts: tuple[str, str, str]) -> date:
    return date(*(int(value) for value in parts))


def extract_pages(base: PdfStatement, pages: Sequence[str]) -> PdfStatement:
    """Supported IFRS PL or explicitly restated JP headline/reference actual.

    No OCR, expected-value substitution, filename publication date, or generic
    table guessing. Unsupported layouts return an explicit missing observation.
    """
    try:
        _require(bool(pages), "pdf_pages_missing")
        normalized = [unicodedata.normalize("NFKC", page) for page in pages]
        first = normalized[0]
        compact = _compact(first)
        if "決算短信〔日本基準〕(連結)" in compact:
            return _extract_jp_quarter(base, normalized)
        if "通期連結業績予想値の修正" in compact:
            return _extract_annual_reference(base, normalized)
        _require(
            re.search(r"決算短信〔IFRS(?:会計基準)?〕\(連結\)", compact) is not None,
            "pdf_accounting_basis_unsupported",
        )
        _require(f"コード番号{base.ticker}" in compact, "pdf_issuer_mismatch")
        _require("百万円未満切捨て" in compact, "pdf_precision_unknown")
        # Some covers space the glyphs in the company-name heading, but later
        # filing/payment dates must still be excluded from the publication date.
        title = re.split(r"上[ \t]*場[ \t]*会[ \t]*社[ \t]*名", first, maxsplit=1)[0]
        dates = re.findall(_DATE, title)
        _require(len(dates) == 1, "pdf_publication_date_unknown")
        published = _date(dates[0])
        _require(
            published <= base.received_at.astimezone(JST).date(), "pdf_publication_after_receipt"
        )
        candidates = [
            (number, page)
            for number, page in enumerate(normalized, 1)
            if any(
                label in _compact(page)
                for label in (
                    "(連結損益計算書)",
                    "(要約四半期連結損益計算書)",
                    "(要約中間連結損益計算書)",
                )
            )
            or any(
                re.fullmatch(r"\(\d+\)連結損益計算書", _compact(line)) for line in page.splitlines()
            )
        ]
        _require(len(candidates) == 1, "pdf_statement_missing_or_ambiguous")
        number, table = candidates[0]
        _require("(単位:百万円)" in _compact(table), "pdf_statement_unit_unknown")
        # pypdf's native text order is each column's start/end, not visual row order.
        dates = re.findall(_DATE, table)
        _require(len(dates) == 4, "pdf_period_headers_unknown")
        prior_start, prior_end, current_start, current_end = map(_date, dates)
        _require(
            prior_start <= prior_end < current_start <= current_end <= published,
            "pdf_period_headers_invalid",
        )
        _require(
            prior_year_dates_match(
                prior_start,
                prior_end,
                current_start,
                current_end,
                length_tolerance_ratio=0.03,
                end_tolerance_days=7,
            ),
            "pdf_comparative_period_mismatch",
        )
        # Half-year comparisons cannot borrow an annual or Q1 restatement note.
        interim = current_end == add_months_clamped(current_start, 6) - timedelta(days=1)
        if interim:
            _require(
                re.findall(
                    r"(?:前|当)(?:第1四半期連結累計期間|中間連結会計期間|連結会計年度)",
                    table,
                )
                == ["前中間連結会計期間", "当中間連結会計期間"],
                "pdf_column_roles_unsupported",
            )
            basis_pattern = (
                r"前中間連結会計期間(?:及び前連結会計年度)?の(?:財務)?数値についても、?"
                r"IFRS(?:会計基準)?(?:ベース)?に組(?:み)?替えて(?:比較分析|表示)"
            )
            prior_label = "前中間連結会計期間"
        else:
            period = (
                "連結会計年度"
                if current_end == add_months_clamped(current_start, 12) - timedelta(days=1)
                else "第1四半期連結累計期間"
            )
            # Dates alone cannot give another period's column or note authority.
            _require(
                re.findall(
                    r"(?:前|当)(?:第1四半期連結累計期間|中間連結会計期間|連結会計年度)",
                    table,
                )
                == [f"前{period}", f"当{period}"],
                "pdf_column_roles_unsupported",
            )
            basis_pattern = (
                rf"前{period}の数値についても、"
                r"IFRS(?:会計基準)?ベースに組み替えて比較分析"
            )
            prior_label = (
                "前連結会計年度" if period == "連結会計年度" else "前年同四半期連結累計期間"
            )
        # An explicit affirmative statement that the comparative financial
        # figures are presented under IFRS establishes the same column basis.
        # Do not borrow the note for any other measurement period.
        presentation_pattern = (
            rf"{prior_label}の財務数値についても、?"
            r"IFRS会計基準に準拠して表示(?:しております|しています)。"
        )
        basis = [
            (index, match[0])
            for index, page in enumerate(normalized, 1)
            if (match := re.search(f"(?:{basis_pattern}|{presentation_pattern})", _compact(page)))
            is not None
        ]
        _require(bool(basis), "pdf_comparative_basis_not_explicit")
        heading = first.split("基本的1株当たり", 1)[0]
        headline = []
        for line in heading.splitlines():
            tokens = line.split()
            if len(tokens) == 13 and re.fullmatch(
                r"\d{4}年\d+月期(?:第1四半期|中間期)?", tokens[0]
            ):
                headline.append(tokens)
        _require(len(headline) == 2, "pdf_headline_columns_unknown")
        _require(headline[0][0] > headline[1][0], "pdf_headline_order_unknown")
        for row, start, end in (
            (headline[0], current_start, current_end),
            (headline[1], prior_start, prior_end),
        ):
            header = re.fullmatch(r"(\d{4})年(\d+)月期(第1四半期|中間期)?", row[0])
            assert header is not None
            year, month = int(header[1]), int(header[2])
            fiscal_end = date(year, month, monthrange(year, month)[1])
            fiscal_start = add_months_clamped(fiscal_end, -12) + timedelta(days=1)
            months = {"第1四半期": 3, "中間期": 6, None: 12}[header[3]]
            expected_end = add_months_clamped(fiscal_start, months) - timedelta(days=1)
            _require(start == fiscal_start and end == expected_end, "pdf_headline_period_conflict")
        pairs = []
        for metric, labels in _ROWS.items():
            matched = re.findall(
                r"^\s*("
                + "|".join(map(re.escape, labels))
                + r")\s+([△-]?[\d,]+)\s+([△-]?[\d,]+)\s*$",
                table,
                re.MULTILINE,
            )
            _require(len(matched) == 1, "pdf_metric_missing_or_ambiguous:" + metric)
            label, prior_text, current_text = matched[0]
            prior, current = (
                int(value.replace(",", "").replace("△", "-"))
                for value in (prior_text, current_text)
            )
            column = {"sales": 1, "operating_profit": 3, "parent_profit": 9}[metric]
            _require(
                [int(row[column].replace(",", "").replace("△", "-")) for row in headline]
                == [current, prior],
                "pdf_headline_statement_conflict:" + metric,
            )
            pairs.append(
                DisplayPair(
                    metric=metric,
                    current=current,
                    comparative=prior,
                    current_text=current_text,
                    comparative_text=prior_text,
                    pdf_page=number,
                    table="consolidated_statement_of_profit_or_loss",
                    row=label,
                )
            )
        return base.model_copy(
            update={
                "published_on": published,
                "current_start": current_start,
                "current_end": current_end,
                "comparative_start": prior_start,
                "comparative_end": prior_end,
                "pairs": tuple(pairs),
                "comparative_basis_page": basis[0][0],
                "comparative_basis_text": basis[0][1],
                "accounting_standard": "IFRS",
                "statement_basis": "consolidated",
                "unit": "JPY_million",
                "rounding": "truncate_below_unit",
            }
        )
    except (ValueError, IndexError) as error:
        return base.model_copy(update={"reason": str(error), "pairs": ()})


def _number(text: str) -> int:
    return int(text.replace(",", "").replace("△", "-"))


def _jp_income_tail_prefix(current: str, prior: str, profit: str) -> str:
    # The JPX cover may interpose the same periods' comprehensive income and EPS.
    current, prior = re.escape(current), re.escape(prior)
    number = r"(?:[△−-]?[0-9][0-9,]*(?:\.[0-9]+)?|[―−-])"
    total = rf"{number}百万円\({number}%\)"
    comprehensive = rf"\(注\)包括利益{current}{total}{prior}{total}"
    eps_cell = r"(?:[△−-]?[0-9][0-9,]*\.[0-9]{2}|[―−-])"
    eps = (
        f"1株当たり{profit}潜在株式調整後1株当たり{profit}円銭円銭"
        rf"{current}{eps_cell}{eps_cell}{prior}{eps_cell}{eps_cell}"
    )
    return rf"(?:{comprehensive})?(?:{eps})?"


def _jp_interim_basis(tail: str, current: str, prior: str, note: str) -> str | None:
    # Only the headline footnote may attest its restatement.
    matched = re.fullmatch(
        _jp_income_tail_prefix(current, prior, "中間純利益")
        + rf"(?P<basis>\(注\){note}しております。)"
        r"(?:また対前年同?中間期増減率は、?記載しておりません。)?",
        _compact(tail),
    )
    return matched["basis"] if matched else None


def _jp_presentation_basis(
    tail: str, current: str, prior: str, *, fiscal_year: str, role: str
) -> str | None:
    """This cover must identify the same year's Q1 change, for actual sales/OP."""
    prefix, separator, notes = _compact(tail).partition("※1")
    if not separator:
        return None
    profit = "中間純利益" if role == "中間期" else "四半期純利益"
    if not re.fullmatch(_jp_income_tail_prefix(current, prior, profit), prefix):
        return None
    kind = "中間" if role == "中間期" else "第1四半期"
    period = f"{kind}連結" + ("会計期間" if role == "中間期" else "累計期間")
    comparison = "中間期" if role == "中間期" else "同四半期"
    detail = "中間" if role == "中間期" else "四半期"
    marker = "4" if role == "中間期" else "3"
    declaration = (
        f"{fiscal_year}第1四半期連結累計期間より表示方法の変更を行なったため、"
        f"{prior}の売上高及び営業利益については、表示方法の変更を反映させた組替後の数値となっております。"
        f"これにより、前{period}に係る売上高及び営業利益の対前年{comparison}増減率は記載しておりません。"
        f"詳細については、「2.{detail}連結財務諸表及び主な注記({marker})"
        f"{detail}連結財務諸表に関する注記事項(表示方法の変更)」をご参照ください。"
    )
    note = notes.split("※2", 1)[0]
    return note if note == declaration else None


def _rental_income_presentation(pages: Sequence[str], *, role: str) -> IncomePresentation | None:
    # Only this explicitly documented transformation is supported. A generic
    # presentation-change note or identical policy-change wording cannot bind two periods.
    period = "中間連結会計期間" if role == "中間期" else "第1四半期連結累計期間"
    statement = "中間" if role == "中間期" else "四半期"
    transition = (
        "従来、一部の連結子会社において、賃貸用不動産の「不動産賃貸料」及び「不動産賃貸費用」を"
        f"「営業外収益」及び「営業外費用」に計上しておりましたが、当{period}より"
        "「売上高」及び「売上原価」に計上する方法に変更しております。"
    )
    detail = re.compile(
        re.escape(f"前{period}の{statement}連結損益計算書において、")
        + r"「営業外収益」の「不動産賃貸料」[0-9,]+百万円を「売上高」に、"
        r"「営業外費用」の「不動産賃貸費用」[0-9,]+百万円を「売上原価」に組替えております。"
        r"なお、当該組替えにより、売上総利益及び営業利益は[0-9,]+百万円増加しますが、"
        + re.escape(f"経常利益及び税金等調整前{statement}純利益に与える影響はありません。")
    )
    heading = "(表示方法の変更)(不動産賃貸事業に関する表示方法の変更)"
    matches = []
    for number, page in enumerate(pages[1:], 2):
        text = _compact(page)
        if text.count(heading) != 1:
            continue
        section = text.partition(heading)[2]
        if section.startswith(transition) and (match := detail.search(section)):
            matches.append(
                IncomePresentation(
                    kind="rental_income_and_expense_to_operating",
                    note_page=number,
                    note_text=transition + match[0],
                )
            )
    return matches[0] if len(matches) == 1 else None


def _extract_jp_quarter(base: PdfStatement, pages: Sequence[str]) -> PdfStatement:
    # Use the explicitly labelled headline comparison in its published million-yen
    # precision. Do not manufacture unrounded values from sector-specific PL sums.
    first = pages[0]
    compact = _compact(first)
    _require(f"コード番号{base.ticker}" in compact, "pdf_issuer_mismatch")
    _require("百万円未満切捨て" in compact, "pdf_precision_unknown")
    dates = re.findall(_DATE, compact.split("上場会社名", 1)[0])
    _require(len(dates) == 1, "pdf_publication_date_unknown")
    published = _date(dates[0])
    _require(published <= base.received_at.astimezone(JST).date(), "pdf_publication_after_receipt")
    interim = re.fullmatch(
        r"(\d{4}年\d+月期)第2四半期\(中間期\)決算短信〔日本基準〕\(連結\)",
        _compact(first.splitlines()[0]),
    )
    role = "中間期" if interim else "第1四半期"
    profit_label = "親会社株主に帰属する" + ("中間純利益" if interim else "四半期純利益")
    boundary = re.search(r"(?m)^\s*\(2\)\s*連結財政状態", first)
    presentation_cover = (
        boundary is not None
        and re.search(
            r"※1\d{4}年\d+月期第1四半期連結累計期間より表示方法の変更を行なったため、",
            _compact(first[: boundary.start()]),
        )
        is not None
    )
    if interim or presentation_cover:
        issuer_header = first.split("(百万円未満切捨て)", 1)[0]
        _require(
            re.findall(r"コ[ \t]*ー[ \t]*ド[ \t]*番[ \t]*号[ \t]*([^\s]+)", issuer_header)
            == [base.ticker],
            "pdf_issuer_mismatch",
        )
        # Restrict both the table and its restatement note to reported earnings.
        # A balance/forecast table or note later on the same page is not proof.
        _require(boundary is not None, "pdf_headline_columns_unknown")
        assert boundary is not None
        first = first[: boundary.start()]
        compact = _compact(first)
    lines = first.split("(注)", 1)[0].splitlines()
    row_label = rf"(\d{{4}})年(\d+)月期{role}"
    indexed = [
        (index, tokens)
        for index, line in enumerate(lines)
        if len(tokens := line.split()) == 9 and re.fullmatch(row_label, tokens[0])
    ]
    _require(len(indexed) == 2, "pdf_headline_columns_unknown")
    rows = [tokens for _, tokens in indexed]
    if interim or presentation_cover:
        fiscal_label = interim[1] if interim else rows[0][0].removesuffix(role)
        if presentation_cover and not interim:
            _require(
                _compact(first.splitlines()[0])
                == fiscal_label + "第1四半期決算短信〔日本基準〕(連結)",
                "pdf_headline_period_conflict",
            )
        _require(
            rows[0][0] == fiscal_label + role and indexed[1][0] == indexed[0][0] + 1,
            "pdf_headline_period_conflict",
        )
        header_lines = [_compact(line) for line in lines[: indexed[0][0]] if line.strip()]
        period_label = "第2四半期(中間期)" if interim else "第1四半期"
        section = f"1.{fiscal_label}{period_label}の連結業績("
        starts = [i for i, line in enumerate(header_lines) if line.startswith(section)]
        _require(
            len(starts) == 1
            and starts[0] > 0
            and header_lines[starts[0] - 1] == "(百万円未満切捨て)",
            "pdf_precision_unknown",
        )
        period = re.fullmatch(
            re.escape(section)
            + _DATE
            + r"[~〜～]"
            + _DATE
            + r"\)\(1\)連結経営成績\(累計\)"
            + (
                r"(?:\(%表示は、対前年中間期増減率\))?"
                if interim
                else r"(?:\(%表示は、対前年同四半期増減率\))?"
            )
            + "売上高営業利益経常利益"
            + profit_label
            + r"(?:百万円%){4}$",
            "".join(header_lines[starts[0] :]),
        )
        _require(period is not None, "pdf_metric_headers_unsupported")
    else:
        period = re.search(r"連結業績[（(]" + _DATE + r"[~〜～]" + _DATE, compact)
    ends = []
    for row in rows:
        header = re.fullmatch(row_label, row[0])
        assert header is not None
        year, month = int(header[1]), int(header[2])
        ends.append(date(year, month, monthrange(year, month)[1]))
    current_start = add_months_clamped(ends[0], -12) + timedelta(days=1)
    prior_start = add_months_clamped(ends[1], -12) + timedelta(days=1)
    months = 6 if interim else 3
    current_end = add_months_clamped(current_start, months) - timedelta(days=1)
    prior_end = add_months_clamped(prior_start, months) - timedelta(days=1)
    _require(
        prior_year_dates_match(
            prior_start,
            prior_end,
            current_start,
            current_end,
            length_tolerance_ratio=0.03,
            end_tolerance_days=7,
        ),
        "pdf_comparative_period_mismatch",
    )
    _require(current_end <= published, "pdf_period_headers_invalid")
    _require(
        period is not None
        and _date((period[1], period[2], period[3])) == current_start
        and _date((period[4], period[5], period[6])) == current_end,
        "pdf_headline_period_conflict",
    )
    note = (
        re.escape(rows[1][0])
        + r"の数値は、会計方針の変更に伴い遡及修正が行われたため、遡及後の数値に変更"
    )
    income_presentation = None
    if presentation_cover:
        tail = "\n".join(first.splitlines()[indexed[1][0] + 1 :])
        basis_text = _jp_presentation_basis(
            tail, rows[0][0], rows[1][0], fiscal_year=rows[0][0].removesuffix(role), role=role
        )
        income_presentation = _rental_income_presentation(pages, role=role)
        _require(income_presentation is not None, "pdf_presentation_change_not_explicit")
    elif interim:
        tail = "\n".join(first.splitlines()[indexed[1][0] + 1 :])
        basis_text = _jp_interim_basis(tail, rows[0][0], rows[1][0], note)
    else:
        basis = re.search(r"(?:\(注\))?" + note, compact)
        basis_text = basis[0] if basis else None
    _require(basis_text is not None, "pdf_comparative_basis_not_explicit")
    _require(
        "売上高営業利益経常利益" + profit_label in compact,
        "pdf_metric_headers_unsupported",
    )
    pairs = tuple(
        DisplayPair(
            metric=metric,
            current=_number(rows[0][column]),
            comparative=_number(rows[1][column]),
            current_text=rows[0][column],
            comparative_text=rows[1][column],
            pdf_page=1,
            table="consolidated_headline_results",
            row=label,
        )
        for metric, column, label in (
            ("sales", 1, "売上高"),
            ("operating_profit", 3, "営業利益"),
            ("parent_profit", 7, profit_label),
        )
    )
    # The headline's first row is current, unlike the IFRS detailed PL.
    pairs = tuple(
        pair.model_copy(
            update={
                "current_column": None,
                "comparative_column": None,
                "headline_crosscheck_page": None,
                "current_row": rows[0][0],
                "comparative_row": rows[1][0],
            }
        )
        for pair in pairs
    )
    return base.model_copy(
        update={
            "published_on": published,
            "accounting_standard": "JP",
            "statement_basis": "consolidated",
            "unit": "JPY_million",
            "rounding": "truncate_below_unit",
            "current_start": current_start,
            "current_end": current_end,
            "comparative_start": prior_start,
            "comparative_end": prior_end,
            "pairs": pairs,
            "comparative_basis_page": 1,
            "comparative_basis_text": basis_text,
            "income_presentation": income_presentation,
            "extractor_revision": REVISION + "-jp-rental-presentation"
            if income_presentation
            else REVISION,
        }
    )


def _extract_annual_reference(base: PdfStatement, pages: Sequence[str]) -> PdfStatement:
    first = _compact(pages[0])
    _require(f"コード{base.ticker})" in first, "pdf_issuer_mismatch")
    dates = re.findall(_DATE, first.split("各位", 1)[0])
    _require(len(dates) == 1, "pdf_publication_date_unknown")
    published = _date(dates[0])
    _require(published <= base.received_at.astimezone(JST).date(), "pdf_publication_after_receipt")
    section = first.split("通期連結業績予想値の修正", 1)[1]
    _require("(単位:百万円)" in section, "pdf_statement_unit_unknown")
    _require(
        "売上高営業利益経常利益親会社株主に帰属する当期純利益" in section,
        "pdf_metric_headers_unsupported",
    )
    # Compact text loses numeric column boundaries: read the row from native lines.
    match = re.findall(
        r"\(ご参考\)前期連結実績\s*\((\d{4})\s*年\s*(\d+)\s*月期\)"
        r"\s+([△-]?[\d,]+)\s+([△-]?[\d,]+)\s+([△-]?[\d,]+)"
        r"\s+([△-]?[\d,]+)\s+",
        pages[0],
    )
    _require(len(match) == 1, "pdf_annual_reference_missing_or_ambiguous")
    year, month, sales, operating, _, profit = match[0]
    end = date(int(year), int(month), monthrange(int(year), int(month))[1])
    _require(end < published, "pdf_reference_period_invalid")
    basis = re.search(
        r"前期連結実績は、会計方針の変更に伴い遡及修正が行われたため、"
        r"遡及修正後の前期連結数値として記載しております。",
        section,
    )
    _require(basis is not None, "pdf_comparative_basis_not_explicit")
    assert basis is not None
    ref = RestatedAnnualReference(
        fiscal_year_end=end,
        amounts={
            "sales": _number(sales),
            "operating_profit": _number(operating),
            "parent_profit": _number(profit),
        },
        pdf_page=1,
        basis_text=basis[0],
        row="(ご参考)前期連結実績",
    )
    return base.model_copy(
        update={
            "published_on": published,
            "statement_basis": "consolidated",
            "unit": "JPY_million",
            "rounding": "unspecified",
            "annual_reference": ref,
        }
    )


def extract_pdf(
    *,
    content: bytes,
    source_url: str,
    received_at: datetime,
    bundle_id: str,
    resource_name: str,
) -> PdfStatement:
    ticker, disclosure = disclosure_identity(source_url)
    base = PdfStatement(
        ticker=ticker,
        disclosure_number=disclosure,
        source_url=source_url,
        source_sha256=hashlib.sha256(content).hexdigest(),
        received_at=received_at,
        bundle_id=bundle_id,
        resource_name=resource_name,
    )
    if len(content) > 16 * 1024 * 1024 or not content.startswith(b"%PDF-"):
        return base.model_copy(update={"reason": "pdf_format_or_size_unsupported"})
    # 保存済みの数値や候補を読む経路では PDF を解析しない。
    from pypdf import PdfReader
    from pypdf.errors import PdfReadError

    try:
        reader = PdfReader(io.BytesIO(content))
        if len(reader.pages) > 80:
            return base.model_copy(update={"reason": "pdf_page_limit"})
        return extract_pages(base, [page.extract_text() for page in reader.pages])
    except (PdfReadError, ValueError, KeyError) as error:
        return base.model_copy(update={"reason": "pdf_read_failed:" + type(error).__name__})


def build_pdf_supplement(
    statements: Sequence[PdfStatement],
    *,
    as_of: date,
) -> PdfSupplement | None:
    # Repeated identical receipts are retained in L1; arithmetic uses one byte vintage.
    selected = {
        (item.disclosure_number, item.source_sha256): item
        for item in statements
        if item.published_on is None or item.published_on <= as_of
    }
    if not selected:
        return None
    records = tuple(
        sorted(selected.values(), key=lambda x: (x.published_on or date.min, x.source_sha256))
    )
    _require(len({item.ticker for item in records}) == 1, "pdf_supplement_mixed_issuer")
    comparisons, ttm, unresolved = [], [], []
    for item in records:
        if item.annual_reference is not None:
            # The reference is paired with the latest quarter by pdf_selection,
            # never treated as a standalone current/comparative income statement.
            continue
        if item.reason or item.current_end is None or item.current_start is None:
            unresolved.append(item.disclosure_number + ":" + (item.reason or "period_missing"))
            continue
        for pair in item.pairs:
            comparisons.append(
                DisplayArithmetic(
                    metric=pair.metric,
                    amount=pair.current - pair.comparative,
                    formula="current - comparative",
                    current_sha256=item.source_sha256,
                    period_start=item.current_start,
                    period_end=item.current_end,
                )
            )
        if is_annual_period(item.current_start, item.current_end):
            continue
        if item.accounting_standard == "JP":
            # Reference-actual pairing belongs to the latest-disclosure selector.
            # Do not emit a conflicting old-annual TTM or a spurious missing gap here.
            continue
        annuals = [
            annual
            for annual in records
            if annual.reason is None
            and annual.current_start == item.comparative_start
            and annual.current_end is not None
            and annual.current_end + timedelta(days=1) == item.current_start
            and annual.current_start is not None
            and is_annual_period(annual.current_start, annual.current_end)
            and annual.published_on is not None
            and item.published_on is not None
            and annual.published_on <= item.published_on
            and annual.accounting_standard == item.accounting_standard == "IFRS"
            and annual.statement_basis == item.statement_basis == "consolidated"
            and annual.unit == item.unit == "JPY_million"
            and annual.rounding == item.rounding == "truncate_below_unit"
        ]
        if len(annuals) != 1 or item.comparative_end is None:
            unresolved.append(item.disclosure_number + ":annual_operand_missing_or_ambiguous")
            continue
        annual = annuals[0]
        start = item.comparative_end + timedelta(days=1)
        if not is_annual_period(start, item.current_end):
            unresolved.append(item.disclosure_number + ":ttm_period_not_annual")
            continue
        amounts = {pair.metric: pair.current for pair in annual.pairs}
        for pair in item.pairs:
            if pair.metric in amounts:
                ttm.append(
                    DisplayArithmetic(
                        metric=pair.metric,
                        amount=amounts[pair.metric] + pair.current - pair.comparative,
                        formula="annual + current - comparative",
                        current_sha256=item.source_sha256,
                        annual_sha256=annual.source_sha256,
                        period_start=start,
                        period_end=item.current_end,
                    )
                )
    return PdfSupplement(
        statements=records,
        comparisons=tuple(comparisons),
        ttm=tuple(ttm),
        unresolved=tuple(unresolved),
    )
