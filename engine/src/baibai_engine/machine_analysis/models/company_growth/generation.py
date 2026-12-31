"""共有読取された固定入力から企業成長を生成する。取得・保存をしない。"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import date
from itertools import pairwise
from typing import Literal

from baibai_engine.machine_analysis.models.company_growth.calculations import (
    build_changes,
    build_period_states,
)
from baibai_engine.machine_analysis.models.company_growth.models import (
    CASH_CURRENCY_SUFFIX,
    COHORT_COMPARISON_REVISION,
    COHORT_PDF_COMPARISON_REVISION,
    COHORT_PDF_PRESENTATION_REVISION,
    CompanyGrowth,
    Coverage,
    InputRelease,
)
from baibai_engine.machine_analysis.models.company_growth.pdf_selection import (
    apply_pdf_changes,
    apply_pdf_periods,
)
from baibai_engine.machine_analysis.observations.financials.financial_periods import period_days
from baibai_engine.machine_analysis.observations.financials.jquants_models import (
    JQuantsFinancialSummary,
)
from baibai_engine.machine_analysis.observations.financials.pdf_selection import (
    PdfFinancialInput,
)
from baibai_engine.primitives.stocks import normalize_ticker, sector_33_peer_key


def generate_company_growth(
    documents: Sequence[JQuantsFinancialSummary],
    *,
    ticker: str,
    sector: str | None,
    as_of: date,
    input_release: InputRelease,
    start: date | None = None,
    end: date | None = None,
    pdf_input: PdfFinancialInput | None = None,
    pdf_input_reason: str | None = None,
    unqualified_cfo_unit: Callable[[JQuantsFinancialSummary], Literal["USD", "unconfirmed"] | None]
    | None = None,
) -> CompanyGrowth:
    """固定入力から成長観測を作り、表示だけを会計期末で絞る。"""
    ticker = normalize_ticker(ticker)
    # 9999「その他」は、利益率を適用できる非金融業の証拠ではない。
    sector = sector_33_peer_key(sector)
    end = end or as_of
    if end > as_of or (start is not None and start > end):
        raise ValueError("company growth requires start <= end <= as_of")
    result = CompanyGrowth(
        ticker=ticker,
        status="unavailable",
        calculation_method=COHORT_COMPARISON_REVISION,
        requested_start=start,
        requested_end=end,
    )
    if pdf_input is not None and pdf_input.ticker != ticker:
        raise ValueError("PDF statements contain a different ticker")
    if pdf_input is not None and pdf_input.as_of != as_of:
        raise ValueError("PDF financial input has a different as-of date")
    selected_pdf = pdf_input.selection if pdf_input is not None else None
    native_anchor = pdf_input.native_anchor if pdf_input is not None else None
    # 窓外の前年値や後日訂正を先に落とすと、同じ期の値が表示範囲で変わる。
    states = apply_pdf_periods(
        build_period_states(documents, sector=sector, unqualified_cfo_unit=unqualified_cfo_unit),
        selected_pdf,
        native_anchor=native_anchor,
        documents=documents,
        sector=sector,
    )
    changes = apply_pdf_changes(
        build_changes(states),
        selected_pdf,
        states=states,
        native_anchor=native_anchor,
        sector=sector,
    )
    observed = tuple(sorted({state.period_end for state in states}))
    window_start = start or date.min
    displayed = tuple(s for s in states if window_start <= s.period_end <= end)
    pdf = pdf_input.supplement if pdf_input is not None else None
    available = bool(displayed) or (
        pdf is not None and any(window_start <= item.period_end <= end for item in pdf.comparisons)
    )
    revision = (
        COHORT_PDF_PRESENTATION_REVISION
        if selected_pdf is not None
        and selected_pdf.current is not None
        and selected_pdf.current.income_presentation is not None
        else COHORT_PDF_COMPARISON_REVISION
        if pdf is not None
        else COHORT_COMPARISON_REVISION
    )
    if any(
        value.reason == "currency_basis_unconfirmed"
        for state in states
        for item in state.observations
        for value in item.metrics.values()
    ):
        revision += CASH_CURRENCY_SUFFIX
    return result.model_copy(
        update={
            "status": "available" if available else "unavailable",
            "reason": None if available else "accounting_period_not_observed",
            "pdf_supplement": pdf,
            "pdf_selection": selected_pdf,
            "pdf_input_reason": pdf_input_reason,
            "calculation_method": revision,
            "input_release": input_release,
            "periods": displayed,
            "changes": tuple(c for c in changes if window_start <= c.to_end <= end),
            "coverage": Coverage(
                observed_start=observed[0] if observed else None,
                observed_end=observed[-1] if observed else None,
                observed_period_ends=observed,
                gaps_between_observations=tuple(
                    (a, b) for a, b in pairwise(observed) if (b - a).days > 110
                ),
                excluded_document_count=sum(period_days(row) is None for row in documents),
            ),
        }
    )
