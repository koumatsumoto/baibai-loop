"""保持開示の最新期・訂正を先に選び、PDF組替比較を同一基準で採用する。"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from baibai_engine.machine_analysis.observations.financials.financial_documents import (
    accounting_period_identity,
    accounting_standard,
    certainly_disclosed_by,
    latest_disclosure_candidates,
    project_financial_documents,
    reporting_basis_rows,
    statement_basis,
)
from baibai_engine.machine_analysis.observations.financials.financial_periods import (
    is_annual_period,
)
from baibai_engine.machine_analysis.observations.financials.jquants_models import (
    JQuantsFinancialSummary,
)
from baibai_engine.machine_analysis.observations.financials.pdf_statements import (
    Metric,
    PdfStatement,
    PdfSupplement,
    build_pdf_supplement,
)
from baibai_engine.primitives.dates import add_months_clamped

type AnnualRevisionBasis = Literal[
    "same_disclosure", "latest_reconfirmed_unchanged_amounts", "same_day_restated_reference_actual"
]

REVISION = "retained-pdf-restatement-selection-v7-native-cohort"
_FIELDS: dict[Metric, str] = {
    "sales": "sales",
    "operating_profit": "operating_profit",
    "parent_profit": "profit",
}


class PdfFinancialSelection(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    revision: str = REVISION
    status: Literal["available", "unavailable"]
    reason: str | None = None
    # This is the fixed wire key; calculations use the role accessor below.
    blocks_legacy_ttm: bool = False
    comparative_verified: bool = True
    read_semantics: Literal["latest_within_retained_disclosures"] = (
        "latest_within_retained_disclosures"
    )
    precision: Literal[
        "derived_from_truncated_display_amounts",
        "derived_from_display_amounts_rounding_unspecified",
    ] = "derived_from_truncated_display_amounts"
    period_start: date | None = None
    period_end: date | None = None
    current: PdfStatement | None = None
    quarter_predecessor: PdfStatement | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # A proven unchanged parent-profit column keeps its ordinary native TTM even
    # when the reclassified sales/OP TTM is unavailable.
    native_parent_profit_unchanged: bool = Field(default=False, exclude_if=lambda value: not value)
    annual: PdfStatement | None = None
    annual_latest_disclosure_number: str | None = None
    annual_revision_basis: AnnualRevisionBasis | None = None
    amounts_yen: dict[Metric, int] = {}

    @property
    def blocks_summary_ttm_fallback(self) -> bool:
        return self.blocks_legacy_ttm

    def with_summary_ttm_fallback_blocked(self, blocked: bool = True) -> PdfFinancialSelection:
        return self.model_copy(update={"blocks_legacy_ttm": blocked})


@dataclass(frozen=True, slots=True)
class PdfFinancialInput:
    ticker: str
    as_of: date
    selection: PdfFinancialSelection | None
    supplement: PdfSupplement | None
    native_anchor: JQuantsFinancialSummary | None = None


def prepare_pdf_financials(
    documents: Sequence[JQuantsFinancialSummary], statements: Sequence[PdfStatement], *, as_of: date
) -> PdfFinancialInput | None:
    """財務と成長へ同じ観測を渡し、一方のモデル結果を他方の入力にしない。"""
    if not statements:
        return None
    selection, native_anchor = _select_pdf_financials_with_anchor(
        documents, statements, as_of=as_of
    )
    return PdfFinancialInput(
        ticker=statements[0].ticker,
        as_of=as_of,
        selection=selection,
        supplement=build_pdf_supplement(statements, as_of=as_of),
        native_anchor=native_anchor,
    )


def _latest(rows: Sequence[JQuantsFinancialSummary]) -> JQuantsFinancialSummary | None:
    candidates = latest_disclosure_candidates(rows)
    identities = {(r.disclosure_number, r.document_type) for r in candidates}
    if len(identities) != 1:
        return None
    # Equal native IDs with conflicting payloads cannot be ordered by input order.
    signatures = {
        (
            r.period_start,
            r.period_end,
            r.sales,
            r.operating_profit,
            r.profit,
            r.unresolved_actual_fields,
        )
        for r in candidates
    }
    return candidates[0] if len(signatures) == 1 else None


def _matching_pdf(
    row: JQuantsFinancialSummary, statements: Sequence[PdfStatement]
) -> tuple[PdfStatement | None, str | None]:
    candidates = {
        item.source_sha256: item
        for item in statements
        if item.disclosure_number == row.disclosure_number
    }
    if len(candidates) != 1:
        return None, "latest_disclosure_pdf_missing_or_ambiguous"
    item = next(iter(candidates.values()))
    if item.reason:
        return None, item.reason
    if (
        item.published_on != row.disclosed_at
        or (item.current_start, item.current_end) != (row.period_start, row.period_end)
        or item.accounting_standard != accounting_standard(row)
        or item.statement_basis != statement_basis(row)
        or item.unit != "JPY_million"
        or item.rounding != "truncate_below_unit"
    ):
        return None, "pdf_disclosure_identity_or_basis_conflict"
    if {pair.metric for pair in item.pairs} != set(_FIELDS):
        return None, "pdf_metrics_incomplete"
    for pair in item.pairs:
        field = _FIELDS[pair.metric]
        if field in row.unresolved_actual_fields:
            return None, "latest_disclosure_metric_conflict:" + field
        precise = getattr(row, field)
        if precise is not None and int(Decimal(str(precise)) / 1_000_000) != pair.current:
            return None, "pdf_precise_amount_conflict:" + field
    return item, None


def _has_retained_cohort_pdf(
    current: JQuantsFinancialSummary,
    rows: Sequence[JQuantsFinancialSummary],
    statements: Sequence[PdfStatement],
) -> bool:
    # 現在ID自身の矛盾は保留する。過去のPDFは同じ会計期・基準の訂正系列だけを見る。
    period = (current.period_start, current.period_end)
    cohort = accounting_period_identity(current)
    basis, standard = statement_basis(current), accounting_standard(current)
    disclosures = {current.disclosure_number}
    if basis in {"consolidated", "nonconsolidated"} and standard is not None:
        disclosures.update(
            row.disclosure_number
            for row in rows
            if (row.period_start, row.period_end) == period
            and accounting_period_identity(row) == cohort
            and statement_basis(row) == basis
            and accounting_standard(row) == standard
        )
    return any(
        item.disclosure_number in disclosures and (item.current_start, item.current_end) == period
        for item in statements
    )


def _unchanged_annual_pdf(
    latest: JQuantsFinancialSummary,
    rows: Sequence[JQuantsFinancialSummary],
    statements: Sequence[PdfStatement],
) -> PdfStatement | None:
    # 当期額が不変でも比較欄は訂正され得るため、年度の当期operandにだけ使う。
    if any(item.disclosure_number == latest.disclosure_number for item in statements):
        return None
    fields = tuple(_FIELDS.values())
    if any(
        getattr(latest, field) is None or field in latest.unresolved_actual_fields
        for field in fields
    ):
        return None
    candidates = {}
    cohort = accounting_period_identity(latest)
    for row in rows:
        if (
            row.disclosure_number == latest.disclosure_number
            or (row.period_start, row.period_end) != (latest.period_start, latest.period_end)
            or accounting_period_identity(row) != cohort
            or accounting_standard(row) != accounting_standard(latest)
            or statement_basis(row) != statement_basis(latest)
            or not certainly_disclosed_by(row, latest)
            or any(
                getattr(row, field) != getattr(latest, field)
                or field in row.unresolved_actual_fields
                for field in fields
            )
        ):
            continue
        item, _ = _matching_pdf(row, statements)
        if item is not None:
            candidates[item.source_sha256] = item
    return next(iter(candidates.values())) if len(candidates) == 1 else None


def _native_pdf_disclosure(
    statement: PdfStatement,
    documents: Sequence[JQuantsFinancialSummary],
) -> JQuantsFinancialSummary | None:
    sources = [
        row
        for row in documents
        if row.disclosure_number == statement.disclosure_number
        and row.disclosed_at == statement.published_on
    ]
    return sources[0] if len({row.disclosed_time for row in sources}) == 1 else None


def _annual_reference_order_reason(
    annual: JQuantsFinancialSummary,
    reference: PdfStatement,
    documents: Sequence[JQuantsFinancialSummary],
) -> str | None:
    assert reference.published_on is not None
    if annual.disclosed_at < reference.published_on:
        return None
    if annual.disclosed_at > reference.published_on:
        return "annual_revised_after_reference_disclosure"
    # PDFの公表日は日単位。別文書である四半期の時刻を参考実績へ借用しない。
    source = _native_pdf_disclosure(reference, documents)
    if source is None:
        return "annual_reference_disclosure_order_unresolved"
    if certainly_disclosed_by(annual, source):
        return None
    return (
        "annual_revised_after_reference_disclosure"
        if certainly_disclosed_by(source, annual)
        else "annual_reference_disclosure_order_unresolved"
    )


def _annual_statement_order_reason(
    annual: PdfStatement,
    current: JQuantsFinancialSummary,
    documents: Sequence[JQuantsFinancialSummary],
) -> str | None:
    assert annual.published_on is not None
    if annual.published_on < current.disclosed_at:
        return None
    if annual.published_on > current.disclosed_at:
        return "annual_revised_after_current_disclosure"
    # 不変額を旧PDFから使う場合、後のEPS訂正ではなくoperand自身の公表時計を比べる。
    source = _native_pdf_disclosure(annual, documents)
    if source is None:
        return "annual_disclosure_order_unresolved"
    if certainly_disclosed_by(source, current):
        return None
    return (
        "annual_revised_after_current_disclosure"
        if certainly_disclosed_by(current, source)
        else "annual_disclosure_order_unresolved"
    )


def _known_annual_conflict(
    current: JQuantsFinancialSummary,
    rows: Sequence[JQuantsFinancialSummary],
    statements: Sequence[PdfStatement],
    documents: Sequence[JQuantsFinancialSummary],
) -> tuple[JQuantsFinancialSummary, PdfStatement] | None:
    if accounting_standard(current) != "JP" or statement_basis(current) != "consolidated":
        return None
    assert current.period_start is not None
    annual = _latest(
        [
            row
            for row in rows
            if row.period_start is not None
            and row.period_end is not None
            and row.period_end == current.period_start - timedelta(days=1)
            and is_annual_period(row.period_start, row.period_end)
            and accounting_standard(row) == accounting_standard(current)
            and statement_basis(row) == statement_basis(current)
        ]
    )
    if annual is None:
        return None
    references = [
        item
        for item in statements
        if item.reason is None
        and item.annual_reference is not None
        and item.annual_reference.fiscal_year_end == annual.period_end
        and item.published_on is not None
        and item.accounting_standard in {None, "JP"}
        and item.statement_basis == statement_basis(annual)
        and item.unit == "JPY_million"
        and _annual_reference_order_reason(annual, item, documents)
        != "annual_revised_after_reference_disclosure"
    ]
    latest_day = max((item.published_on or date.min for item in references), default=None)
    for reference in sorted(
        (item for item in references if item.published_on == latest_day),
        key=lambda item: item.source_sha256,
    ):
        assert reference.annual_reference is not None
        for metric, field in _FIELDS.items():
            amount = getattr(annual, field)
            displayed = reference.annual_reference.amounts.get(metric)
            # 丸め規則が不明な表示同士の一単位差を、再表示の確定差にしない。
            if (
                amount is not None
                and field not in annual.unresolved_actual_fields
                and displayed is not None
                and abs(Decimal(str(amount)) - displayed * 1_000_000) > 1_000_000
            ):
                return annual, reference
    return None


def select_pdf_financials(
    documents: Sequence[JQuantsFinancialSummary], statements: Sequence[PdfStatement], *, as_of: date
) -> PdfFinancialSelection | None:
    selection, _ = _select_pdf_financials_with_anchor(documents, statements, as_of=as_of)
    return selection


def _select_pdf_financials_with_anchor(
    documents: Sequence[JQuantsFinancialSummary], statements: Sequence[PdfStatement], *, as_of: date
) -> tuple[PdfFinancialSelection | None, JQuantsFinancialSummary | None]:
    if not statements:
        return None, None
    tickers = {item.ticker for item in statements} | {row.ticker for row in documents}
    if len(tickers) != 1:
        raise ValueError("PDF financial selection requires one issuer")
    retained = [
        item for item in statements if item.published_on is None or item.published_on <= as_of
    ]
    if not retained:
        return None, None
    projected = project_financial_documents(documents, as_of)
    rows = [
        row
        for row in reporting_basis_rows(projected)
        if row.period_start is not None
        and row.period_end is not None
        and row.period_start <= row.period_end <= as_of
    ]
    anchor = max((accounting_period_identity(row) for row in rows), default=None)
    current_row = _latest([row for row in rows if accounting_period_identity(row) == anchor])
    if current_row is None:
        return (
            PdfFinancialSelection(
                status="unavailable", reason="latest_disclosure_missing_or_ambiguous"
            ),
            None,
        )
    return _select_for_current(current_row, retained, rows, projected), current_row


def _presentation_quarter_predecessor(
    current_row: JQuantsFinancialSummary,
    current: PdfStatement,
    retained: Sequence[PdfStatement],
    rows: Sequence[JQuantsFinancialSummary],
) -> PdfStatement | None:
    if (
        current.income_presentation is None
        or current_row.fiscal_period != "2Q"
        or current_row.fiscal_year_end is None
    ):
        return None
    assert current.current_start is not None
    assert current.comparative_start is not None
    previous = _latest(
        [
            row
            for row in rows
            if row.period_start == current.current_start
            and row.period_end == add_months_clamped(current.current_start, 3) - timedelta(days=1)
            and row.fiscal_year_end == current_row.fiscal_year_end
            and row.fiscal_period == "1Q"
            and accounting_standard(row) == accounting_standard(current_row)
            and statement_basis(row) == statement_basis(current_row)
        ]
    )
    if previous is None or not certainly_disclosed_by(previous, current_row):
        return None
    predecessor, _ = _matching_pdf(previous, retained)
    if (
        predecessor is None
        or predecessor.income_presentation is None
        or predecessor.comparative_start != current.comparative_start
        or predecessor.comparative_end
        != add_months_clamped(current.comparative_start, 3) - timedelta(days=1)
        or predecessor.source_sha256 == current.source_sha256
    ):
        return None
    return predecessor


def _presentation_parent_profit_unchanged(
    current_row: JQuantsFinancialSummary,
    current: PdfStatement,
    rows: Sequence[JQuantsFinancialSummary],
) -> bool:
    if current.income_presentation is None or current_row.fiscal_year_end is None:
        return False
    prior = _latest(
        [
            row
            for row in rows
            if (row.period_start, row.period_end)
            == (current.comparative_start, current.comparative_end)
            and row.fiscal_period == current_row.fiscal_period
            and row.fiscal_year_end == add_months_clamped(current_row.fiscal_year_end, -12)
            and accounting_standard(row) == accounting_standard(current_row)
            and statement_basis(row) == statement_basis(current_row)
        ]
    )
    if prior is None:
        return False
    pair = next(pair for pair in current.pairs if pair.metric == "parent_profit")
    # This distinct parent-profit line is not a derived effect of the rent note.
    return all(
        row.profit is not None
        and "profit" not in row.unresolved_actual_fields
        and int(Decimal(str(row.profit)) / 1_000_000) == displayed
        for row, displayed in ((current_row, pair.current), (prior, pair.comparative))
    )


def _select_for_current(
    current_row: JQuantsFinancialSummary,
    retained: Sequence[PdfStatement],
    rows: Sequence[JQuantsFinancialSummary],
    projected: Sequence[JQuantsFinancialSummary],
) -> PdfFinancialSelection:
    current, reason = _matching_pdf(current_row, retained)
    current_is_annual = (
        current_row.period_start is not None
        and current_row.period_end is not None
        and is_annual_period(current_row.period_start, current_row.period_end)
    )
    if current is None and current_is_annual:
        current = _unchanged_annual_pdf(current_row, rows, retained)
    if current is None:
        current_pdf_retained = not current_is_annual and _has_retained_cohort_pdf(
            current_row, rows, retained
        )
        conflict = (
            _known_annual_conflict(current_row, rows, retained, projected)
            if not current_is_annual and not current_pdf_retained
            else None
        )
        if conflict is not None:
            conflicting_annual, reference = conflict
            # 年度の矛盾は残すが、最新中間期の比較値を参考年度だけで補作しない。
            return PdfFinancialSelection(
                status="unavailable",
                reason="known_restated_annual_operand_conflict",
                comparative_verified=False,
                period_start=current_row.period_start,
                period_end=current_row.period_end,
                annual=reference,
                annual_latest_disclosure_number=conflicting_annual.disclosure_number,
            ).with_summary_ttm_fallback_blocked()
        return PdfFinancialSelection(
            status="unavailable",
            reason=reason,
            period_start=current_row.period_start,
            period_end=current_row.period_end,
        ).with_summary_ttm_fallback_blocked(current_pdf_retained)
    assert current.current_start is not None
    assert current.current_end is not None
    if is_annual_period(current.current_start, current.current_end):
        return PdfFinancialSelection(
            status="available",
            current=current,
            comparative_verified=current.disclosure_number == current_row.disclosure_number,
            annual_latest_disclosure_number=current_row.disclosure_number,
            annual_revision_basis="same_disclosure"
            if current.disclosure_number == current_row.disclosure_number
            else "latest_reconfirmed_unchanged_amounts",
            period_start=current.current_start,
            period_end=current.current_end,
            amounts_yen={pair.metric: pair.current * 1_000_000 for pair in current.pairs},
        )
    if current.accounting_standard == "JP" and (
        current.current_end == add_months_clamped(current.current_start, 6) - timedelta(days=1)
        or current.income_presentation is not None
    ):
        # Its own comparative is explicit; even a same-day annual reference can
        # refer to a different policy change. It cannot establish this TTM basis.
        return PdfFinancialSelection(
            revision=REVISION + "-jp-presentation" if current.income_presentation else REVISION,
            status="unavailable",
            reason="jp_interim_annual_restatement_basis_unverified",
            current=current,
            quarter_predecessor=_presentation_quarter_predecessor(
                current_row, current, retained, rows
            ),
            native_parent_profit_unchanged=_presentation_parent_profit_unchanged(
                current_row, current, rows
            ),
            period_start=current.current_start,
            period_end=current.current_end,
        ).with_summary_ttm_fallback_blocked()
    annual_row = _latest(
        [
            row
            for row in rows
            if row.period_start is not None
            and row.period_end is not None
            and row.period_start == current.comparative_start
            and row.period_end == current.current_start - timedelta(days=1)
            and is_annual_period(row.period_start, row.period_end)
        ]
    )
    if annual_row is None:
        return PdfFinancialSelection(
            status="unavailable", current=current, reason="annual_disclosure_missing_or_ambiguous"
        )
    if current.accounting_standard == "JP":
        # 参考実績は年次訂正の原本ではなく、その後の訂正まで再確認していない。
        if not certainly_disclosed_by(annual_row, current_row):
            return PdfFinancialSelection(
                status="unavailable",
                current=current,
                annual_latest_disclosure_number=annual_row.disclosure_number,
                reason="annual_revised_after_current_disclosure"
                if certainly_disclosed_by(current_row, annual_row)
                else "annual_disclosure_order_unresolved",
            )
        # 新基準の比較期と合成するため、旧年度ではなく同日公表の組替済み年度実績を使う。
        references = {
            item.source_sha256: item
            for item in retained
            if item.reason is None
            and item.annual_reference is not None
            and item.annual_reference.fiscal_year_end == annual_row.period_end
            and item.published_on == current.published_on
            and item.statement_basis == "consolidated"
            and item.unit == "JPY_million"
        }
        if len(references) != 1:
            return PdfFinancialSelection(
                status="unavailable",
                current=current,
                reason="restated_annual_reference_missing_or_ambiguous",
            )
        reference = next(iter(references.values()))
        reference_order_reason = _annual_reference_order_reason(annual_row, reference, projected)
        if reference_order_reason is not None:
            return PdfFinancialSelection(
                status="unavailable",
                current=current,
                annual=reference,
                annual_latest_disclosure_number=annual_row.disclosure_number,
                reason=reference_order_reason,
            )
        assert reference.annual_reference is not None
        assert current.comparative_end is not None
        start = current.comparative_end + timedelta(days=1)
        if not is_annual_period(start, current.current_end):
            return PdfFinancialSelection(
                status="unavailable", current=current, reason="ttm_period_not_annual"
            )
        return PdfFinancialSelection(
            status="available",
            current=current,
            annual=reference,
            annual_latest_disclosure_number=annual_row.disclosure_number,
            annual_revision_basis="same_day_restated_reference_actual",
            precision="derived_from_display_amounts_rounding_unspecified",
            period_start=start,
            period_end=current.current_end,
            amounts_yen={
                pair.metric: (
                    reference.annual_reference.amounts[pair.metric]
                    + pair.current
                    - pair.comparative
                )
                * 1_000_000
                for pair in current.pairs
            },
        )
    annual, reason = _matching_pdf(annual_row, retained)
    annual_revision_basis: AnnualRevisionBasis = "same_disclosure"
    if annual is None:
        annual = _unchanged_annual_pdf(annual_row, rows, retained)
        annual_revision_basis = "latest_reconfirmed_unchanged_amounts"
    if annual is None:
        return PdfFinancialSelection(status="unavailable", current=current, reason=reason)
    annual_order_reason = _annual_statement_order_reason(annual, current_row, projected)
    if annual_order_reason is not None:
        return PdfFinancialSelection(
            status="unavailable",
            current=current,
            annual=annual,
            reason=annual_order_reason,
        )
    if current.comparative_end is None:
        return PdfFinancialSelection(
            status="unavailable", current=current, reason="comparative_period_missing"
        )
    start = current.comparative_end + timedelta(days=1)
    if not is_annual_period(start, current.current_end):
        return PdfFinancialSelection(
            status="unavailable", current=current, reason="ttm_period_not_annual"
        )
    annual_values = {pair.metric: pair.current for pair in annual.pairs}
    return PdfFinancialSelection(
        status="available",
        current=current,
        annual=annual,
        annual_latest_disclosure_number=annual_row.disclosure_number,
        annual_revision_basis=annual_revision_basis,
        period_start=start,
        period_end=current.current_end,
        amounts_yen={
            pair.metric: (annual_values[pair.metric] + pair.current - pair.comparative) * 1_000_000
            for pair in current.pairs
        },
    )
