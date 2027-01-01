"""共有された財務・価格入力をモデルへ組み立てる。候補選択・取得・保存はしない。"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict, replace
from datetime import date

from baibai_engine.machine_analysis.generation.contracts import GeneratedModel
from baibai_engine.machine_analysis.models.company_financials import REPORTED_PROFIT_BASIS
from baibai_engine.machine_analysis.models.company_financials.earnings import earnings_price
from baibai_engine.machine_analysis.models.company_financials.metrics.cash_currency import (
    select_cash_currency_basis,
)
from baibai_engine.machine_analysis.models.company_financials.metrics.financial_snapshot import (
    VALUATION_CALCULATION_REVISION,
    build_financial_snapshot,
)
from baibai_engine.machine_analysis.models.company_financials.metrics.models import TTMRules
from baibai_engine.machine_analysis.models.company_financials.reported_comparisons import (
    reported_filing_comparisons,
)
from baibai_engine.machine_analysis.models.company_financials.reported_flows import (
    financial_observation_payload,
)
from baibai_engine.machine_analysis.models.company_growth.generation import generate_company_growth
from baibai_engine.machine_analysis.models.company_growth.models import InputRelease
from baibai_engine.machine_analysis.models.technical_analysis.calculations import (
    TECHNICAL_CALCULATION_REVISION,
)
from baibai_engine.machine_analysis.models.technical_analysis.generation import (
    generate_technical_analysis,
)
from baibai_engine.machine_analysis.observations.financials.capital_action_pdf import (
    CAPITAL_ACTION_REVISION,
    CompletedCapitalAction,
    CompletedOrdinaryTreasuryPurchase,
    CompletedStockExchange,
    EdinetCompletedOrdinaryIssueAction,
    EdinetCompletedTreasuryDisposalAction,
)
from baibai_engine.machine_analysis.observations.financials.edinet_cash_bridge import (
    CashBridgeSources,
)
from baibai_engine.machine_analysis.observations.financials.edinet_comparison_models import (
    FilingComparisons,
)
from baibai_engine.machine_analysis.observations.financials.edinet_models import (
    EdinetCompletedOrdinaryIssueTotalReport,
    EdinetCompletedOrdinaryPairReport,
    EdinetMetricRecord,
    EdinetPaidPairCorrectionBarrier,
)
from baibai_engine.machine_analysis.observations.financials.financial_documents import (
    FinancialDocumentsAt,
)
from baibai_engine.machine_analysis.observations.financials.forecast_pdf import (
    REVISION as FORECAST_PDF_REVISION,
)
from baibai_engine.machine_analysis.observations.financials.forecast_pdf import (
    ForecastPdfEvidence,
)
from baibai_engine.machine_analysis.observations.financials.jquants_models import (
    JQuantsFinancialSummary,
)
from baibai_engine.machine_analysis.observations.financials.pdf_selection import (
    prepare_pdf_financials,
)
from baibai_engine.machine_analysis.observations.financials.pdf_statements import PdfStatement
from baibai_engine.machine_analysis.observations.prices.price_models import (
    JQuantsAdjustmentFactorEvent,
    PriceBar,
)
from baibai_engine.primitives.json import normalize_json_object
from baibai_engine.primitives.stocks import normalize_ticker


def generate_financial_and_price_models(
    *,
    ticker: str,
    documents: Sequence[JQuantsFinancialSummary],
    adjusted_bars: Sequence[PriceBar],
    adjustment_events: Sequence[JQuantsAdjustmentFactorEvent],
    trading_dates: Sequence[date],
    expected_price_date: date | None,
    sector: str | None,
    as_of: date,
    input_release: InputRelease,
    ttm_rules: TTMRules,
    growth_start: date | None = None,
    edinet: EdinetMetricRecord | None = None,
    cash_bridge_sources: CashBridgeSources | None = None,
    price_path: dict[str, object] | None = None,
    comparisons: Sequence[FilingComparisons] = (),
    pdf_statements: Sequence[PdfStatement] = (),
    forecast_pdfs: Sequence[ForecastPdfEvidence] = (),
    capital_actions: Sequence[CompletedCapitalAction] = (),
) -> tuple[GeneratedModel, ...]:
    """同じ個社入力から企業財務・企業成長・テクニカル分析を生成する。

    barsはas_ofと同じ調整基準。財務原本の全履歴を受け取り、企業成長の振り返りと
    企業財務の開示日cutoffは各ownerの意味を保つ。EDINETによる詳細調査はL3へ委ねる。
    市場環境・外部評価はそれぞれの共有読取から別途同じgenerationへ組み込む。
    """
    ticker = normalize_ticker(ticker)
    if (
        any(row.ticker != ticker for row in documents)
        or any(event.ticker != ticker for event in adjustment_events)
        or any(item.ticker != ticker for item in forecast_pdfs)
        or any(action.ticker != ticker or action.after_as_of(as_of) for action in capital_actions)
    ):
        raise ValueError("company model inputs contain a different ticker")
    if edinet is not None and edinet.ticker != ticker:
        raise ValueError("company model inputs contain a different ticker")
    bars = sorted(
        (bar for bar in adjusted_bars if bar.traded_at <= as_of), key=lambda bar: bar.traded_at
    )
    latest = bars[-1] if bars else None
    pdf_input = prepare_pdf_financials(documents, pdf_statements, as_of=as_of)
    pdf_selection = pdf_input.selection if pdf_input is not None else None
    pdf_supplement = pdf_input.supplement if pdf_input is not None else None
    forecast_pdfs = tuple(
        item for item in forecast_pdfs if item.published_on is None or item.published_on <= as_of
    )
    financial_documents = FinancialDocumentsAt(documents, as_of, forecast_pdfs=forecast_pdfs)
    cash_currency_basis = select_cash_currency_basis(
        FinancialDocumentsAt.rows_for(financial_documents, as_of), edinet
    )
    earnings = earnings_price(
        financial_documents,
        adjusted_price=latest,
        adjustment_events=adjustment_events,
        as_of=as_of,
        ttm_rules=ttm_rules,
        pdf_selection=pdf_selection,
        capital_actions=capital_actions,
        edinet=edinet,
    )
    if earnings.earnings_yield is not None and earnings.price_date != expected_price_date:
        earnings = replace(
            earnings,
            earnings_yield=None,
            unavailable_reason="insufficient_calendar"
            if expected_price_date is None
            else "stale_price",
        )
    earnings_payload = asdict(earnings)
    if earnings.capital_basis_source is None:
        earnings_payload.pop("capital_basis_source")
    if earnings.stock_exchange_effective_on is None:
        earnings_payload.pop("stock_exchange_effective_on")
    if earnings.consolidation_scope_boundary_on is None:
        earnings_payload.pop("consolidation_scope_boundary_on")
        earnings_payload.pop("consolidation_scope_reason")
    price = latest.price if latest is not None and latest.price > 0 else None
    financial = financial_observation_payload(
        build_financial_snapshot(
            price,
            financial_documents,
            edinet,
            ttm_rules,
            adjustment_events=adjustment_events,
            asof_date=as_of,
            pdf_selection=pdf_selection,
            capital_actions=capital_actions,
            cash_currency_basis=cash_currency_basis,
        ),
        edinet,
    )
    capital_action_payloads = []
    for action in capital_actions:
        payload = (
            {**action.model_dump(mode="json"), "description": "completed_edinet_ordinary_paid_pair"}
            if isinstance(action, EdinetCompletedOrdinaryPairReport)
            else {
                **action.model_dump(mode="json"),
                "description": "completed_edinet_ordinary_issue_total",
            }
            if isinstance(action, EdinetCompletedOrdinaryIssueTotalReport)
            else {
                **action.model_dump(mode="json"),
                "description": "edinet_paid_pair_correction_unresolved",
            }
            if isinstance(action, EdinetPaidPairCorrectionBarrier)
            else asdict(action)
        )
        if (
            isinstance(action, CompletedStockExchange)
            and action.existing_consolidation_evidence is None
        ):
            payload.pop("existing_consolidation_evidence")
        capital_action_payloads.append(payload)
    growth = generate_company_growth(
        documents,
        ticker=ticker,
        sector=sector,
        as_of=as_of,
        input_release=input_release,
        start=growth_start,
        pdf_input=pdf_input,
        unqualified_cfo_unit=cash_currency_basis.unqualified_cfo_unit
        if cash_currency_basis
        else None,
    )
    reported = reported_filing_comparisons(comparisons, ticker=ticker, as_of=as_of)
    if reported:
        financial["reported_comparisons"] = [item.model_dump(mode="json") for item in reported]
    if cash_bridge_sources is not None:
        financial["cash_bridge_sources"] = cash_bridge_sources.model_dump(mode="json")
    if forecast_pdfs:
        financial["forecast_pdf_evidence"] = [
            item.model_dump(mode="json") for item in forecast_pdfs
        ]
    if pdf_supplement is not None:
        financial["pdf_supplement"] = pdf_supplement.model_dump(mode="json")
    if pdf_selection is not None:
        financial["pdf_selection"] = pdf_selection.model_dump(mode="json")
    technical = generate_technical_analysis(
        bars, ticker=ticker, as_of=as_of, trading_dates=trading_dates, price_path=price_path
    )
    return (
        GeneratedModel(
            model_id="company_financials",
            subject=ticker,
            calculation_revision=(
                f"{VALUATION_CALCULATION_REVISION}-observations-v19-pdf-native-cohort"
                if pdf_supplement is not None
                else f"{VALUATION_CALCULATION_REVISION}-observations-v8-reported-flow-periods"
            )
            + (
                "-jp-presentation"
                if pdf_selection is not None
                and pdf_selection.current is not None
                and pdf_selection.current.income_presentation is not None
                else ""
            )
            + "-accounting-flags-v3"
            "-cf-details-v2-book-source-v6-balance-context-v4-cfo-source-v1"
            f"-{CAPITAL_ACTION_REVISION}-issuer-capital-sources-v4"
            + (
                "-edinet-completed-post-period-ordinary-issue-v1"
                if any(
                    isinstance(action, EdinetCompletedOrdinaryIssueAction)
                    for action in capital_actions
                )
                else ""
            )
            + (
                "-completed-ordinary-treasury-purchase-v1"
                if any(
                    isinstance(action, CompletedOrdinaryTreasuryPurchase)
                    for action in capital_actions
                )
                else ""
            )
            + (
                "-edinet-completed-post-period-treasury-disposal-v1"
                if any(
                    isinstance(action, EdinetCompletedTreasuryDisposalAction)
                    for action in capital_actions
                )
                else ""
            )
            + (
                "-edinet-completed-ordinary-paid-pair-v1"
                if any(
                    isinstance(action, EdinetCompletedOrdinaryPairReport)
                    for action in capital_actions
                )
                else ""
            )
            + (
                "-edinet-completed-ordinary-issue-total-v1"
                if any(
                    isinstance(action, EdinetCompletedOrdinaryIssueTotalReport)
                    for action in capital_actions
                )
                else ""
            )
            + (
                "-edinet-paid-pair-correction-barrier-v1"
                if any(
                    isinstance(action, EdinetPaidPairCorrectionBarrier)
                    for action in capital_actions
                )
                else ""
            )
            + ("-completed-stock-exchange-v2" if earnings.stock_exchange_effective_on else "")
            + (
                "-edinet-existing-consolidation-v1"
                if any(
                    isinstance(action, CompletedStockExchange)
                    and action.existing_consolidation_evidence is not None
                    for action in capital_actions
                )
                else ""
            )
            + (f"-{FORECAST_PDF_REVISION}" if forecast_pdfs else "")
            + ("-edinet-comparisons-v2" if reported else "")
            + ("-edinet-cash-bridge-sources-v2" if cash_bridge_sources else "")
            + (
                "-edinet-reported-cash-evidence-v1"
                if edinet is not None and edinet.reported_cash_flow_evidence
                else ""
            )
            + (
                "-mixed-cash-currency-v2" if financial.get("reported_jquants_cash_currency") else ""
            ),
            payload=normalize_json_object(
                {
                    "as_of": as_of,
                    "read_semantics": "retained_disclosures_through_as_of_not_receipt_vintage",
                    "earnings_price": earnings_payload,
                    "capital_action_evidence": capital_action_payloads,
                    "earnings_basis": REPORTED_PROFIT_BASIS,
                    "earnings_composition_basis": (
                        "selected_retained_pdf_restated_display_amounts"
                        if pdf_selection is not None
                        and pdf_selection.current is not None
                        and not pdf_selection.native_parent_profit_unchanged
                        else "latest_reported_period_amounts_not_restatement_reconciled"
                    ),
                    "expected_price_date": expected_price_date,
                    "financial": financial,
                    "ttm_rules": ttm_rules.model_dump(mode="json"),
                }
            ),
        ),
        GeneratedModel(
            model_id="company_growth",
            subject=ticker,
            calculation_revision=growth.calculation_method,
            payload=growth.model_dump(mode="json"),
        ),
        GeneratedModel(
            model_id="technical_analysis",
            subject=ticker,
            calculation_revision=TECHNICAL_CALCULATION_REVISION,
            payload=normalize_json_object(technical),
        ),
    )
