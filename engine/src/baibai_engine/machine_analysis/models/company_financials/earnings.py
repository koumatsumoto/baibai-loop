"""符号付きの実績利益・価格観測。期待収益率や購入判断ではない。"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from math import isfinite

from pydantic import JsonValue, TypeAdapter

from baibai_engine.machine_analysis.models.company_financials.metrics.capital import (
    POST_EXCHANGE_ATTRIBUTION_UNOBSERVED,
    _capital_action_units,
    _normalize_summaries_with_status,
    _resolve_capital_basis,
    stock_exchange_boundaries,
)
from baibai_engine.machine_analysis.models.company_financials.metrics.models import TTMRules
from baibai_engine.machine_analysis.models.company_financials.metrics.periods import (
    _actual_rows,
    _ttm_components,
)
from baibai_engine.machine_analysis.observations.financials.capital_action_pdf import (
    CompletedCapitalAction,
)
from baibai_engine.machine_analysis.observations.financials.edinet_models import EdinetMetricRecord
from baibai_engine.machine_analysis.observations.financials.financial_documents import (
    AccountingPeriodKey,
    FinancialDocumentsAt,
    accounting_period_identity,
    accounting_standard,
    latest_disclosure_candidates,
    reporting_basis_rows,
    statement_basis,
)
from baibai_engine.machine_analysis.observations.financials.jquants_models import (
    JQuantsFinancialSummary,
)
from baibai_engine.machine_analysis.observations.financials.pdf_selection import (
    PdfFinancialSelection,
)
from baibai_engine.machine_analysis.observations.prices.price_models import (
    JQuantsAdjustmentFactorEvent,
    JQuantsDailyBar,
    PriceBar,
)


@dataclass(frozen=True, slots=True)
class ProfitComponent:
    coefficient: int
    amount_yen: float
    period_start: date | None
    period_end: date | None
    disclosed_at: date
    disclosed_time: str | None
    disclosure_number: str | None
    document_type: str | None


@dataclass(frozen=True, slots=True)
class EarningsPrice:
    as_of: date
    price_date: date | None
    price_yen: float | None
    shares_ex_treasury: float | None
    market_cap_yen: float | None
    profit_ttm_yen: float | None
    statement_basis: str | None
    profit_components: tuple[ProfitComponent, ...]
    earnings_yield: float | None
    unavailable_reason: str | None
    accounting_standard: str | None = None
    accounting_disclosures: tuple[dict[str, JsonValue], ...] = ()
    share_basis_adjustments: tuple[dict[str, JsonValue], ...] = ()
    capital_basis_source: dict[str, JsonValue] | None = None
    stock_exchange_effective_on: date | None = None
    consolidation_scope_boundary_on: date | None = None
    consolidation_scope_reason: str | None = None

    @property
    def profit_period(self) -> tuple[date | None, date | None]:
        positive = [part for part in self.profit_components if part.coefficient == 1]
        negative = [part for part in self.profit_components if part.coefficient == -1]
        if len(positive) == 1 and not negative:
            return positive[0].period_start, positive[0].period_end
        if len(positive) == 2 and len(negative) == 1:
            prior_end = negative[0].period_end
            endpoints = [part.period_end for part in positive]
            if prior_end is not None and all(end is not None for end in endpoints):
                return prior_end + timedelta(days=1), max(
                    end for end in endpoints if end is not None
                )
        return None, None


_EARNINGS_PRICE = TypeAdapter(EarningsPrice)


def read_earnings_price(payload: dict[str, JsonValue]) -> EarningsPrice:
    return _EARNINGS_PRICE.validate_python(payload)


def _accounting_disclosures(
    rows: Sequence[JQuantsFinancialSummary],
) -> tuple[dict[str, JsonValue], ...]:
    # Native flags are evidence for the particular disclosure, not proof of
    # period comparability (including changes in the consolidation scope).
    # RetroRst="false" does not negate a policy change in ChgNoASRev="true".
    # Keep the two scope fields distinct; blank/missing are not false.
    disclosures: dict[str, dict[str, JsonValue]] = {}
    for row in rows:
        if row.document_payload is None:
            continue
        payload = json.loads(row.document_payload)
        digest = hashlib.sha256(row.document_payload.encode()).hexdigest()
        disclosures[digest] = {
            "disclosure_number": row.disclosure_number,
            "disclosed_at": row.disclosed_at.isoformat(),
            "disclosed_time": row.disclosed_time,
            "period_start": row.period_start.isoformat() if row.period_start else None,
            "period_end": row.period_end.isoformat() if row.period_end else None,
            "document_payload_sha256": digest,
            "flags": {
                key: payload.get(key)
                for key in (
                    "ChgByASRev",
                    "ChgNoASRev",
                    "ChgAcEst",
                    "RetroRst",
                    "SigChgInC",
                    "MatChgSub",
                )
            },
        }
    return tuple(disclosures[key] for key in sorted(disclosures))


def earnings_price(
    summaries: Sequence[JQuantsFinancialSummary] | FinancialDocumentsAt,
    *,
    adjusted_price: PriceBar | None,
    adjustment_events: Sequence[JQuantsAdjustmentFactorEvent | JQuantsDailyBar],
    as_of: date,
    ttm_rules: TTMRules,
    pdf_selection: PdfFinancialSelection | None = None,
    capital_actions: Sequence[CompletedCapitalAction] = (),
    edinet: EdinetMetricRecord | None = None,
) -> EarningsPrice:
    """同一基準へ揃えた株数と価格で時価総額を作り、年間利益を一度だけ割る。

    adjusted_priceはas_of基準へ調整済みの価格。開示EPSの足し算やPERの逆数は使わない。
    連結/単体が不明なら原額は保持するが選定用利回りを確定しない。
    """
    if any(action.after_as_of(as_of) for action in capital_actions):
        raise ValueError("capital action is after the model as-of date")
    projected = sorted(
        FinancialDocumentsAt.rows_for(summaries, as_of),
        key=lambda row: (row.disclosed_at, row.disclosed_time or "", row.disclosure_number or ""),
    )
    normalized = _normalize_summaries_with_status(projected, adjustment_events, as_of)
    capital = _resolve_capital_basis(
        normalized.summaries,
        capital_basis_barrier=normalized.capital_basis_barrier,
        capital_actions=_capital_action_units(capital_actions, adjustment_events, as_of),
        edinet=edinet,
        adjustment_events=adjustment_events,
        as_of=as_of,
    )
    rows = _ttm_components(normalized.summaries, "profit", ttm_rules)
    components = tuple(
        ProfitComponent(
            coefficient=-1 if index == 2 else 1,
            amount_yen=row.profit,
            period_start=row.period_start,
            period_end=row.period_end,
            disclosed_at=row.disclosed_at,
            disclosed_time=row.disclosed_time,
            disclosure_number=row.disclosure_number,
            document_type=row.document_type,
        )
        for index, row in enumerate(rows)
        if row.profit is not None
    )
    profit = sum(part.coefficient * part.amount_yen for part in components) if components else None
    basis = statement_basis(rows[0]) if rows else None
    standard = accounting_standard(rows[0]) if rows else None
    if (
        pdf_selection is not None
        and pdf_selection.current is not None
        and not pdf_selection.native_parent_profit_unchanged
    ):
        current = pdf_selection.current
        parts = []
        if pdf_selection.status == "available":
            documents = [(current, False, 1)]
            if pdf_selection.annual is not None:
                documents += [(pdf_selection.annual, False, 1), (current, True, -1)]
            for document, comparative, coefficient in documents:
                if document.annual_reference is not None:
                    assert document.published_on is not None
                    parts.append(
                        ProfitComponent(
                            coefficient=coefficient,
                            amount_yen=document.annual_reference.amounts["parent_profit"]
                            * 1_000_000,
                            period_start=current.comparative_start,
                            period_end=document.annual_reference.fiscal_year_end,
                            disclosed_at=document.published_on,
                            disclosed_time=None,
                            disclosure_number=document.disclosure_number,
                            document_type="PDFDisplayAnnualReference_Consolidated_JP",
                        )
                    )
                    continue
                pair = next(pair for pair in document.pairs if pair.metric == "parent_profit")
                assert document.published_on is not None
                parts.append(
                    ProfitComponent(
                        coefficient=coefficient,
                        amount_yen=(pair.comparative if comparative else pair.current) * 1_000_000,
                        period_start=document.comparative_start
                        if comparative
                        else document.current_start,
                        period_end=document.comparative_end
                        if comparative
                        else document.current_end,
                        disclosed_at=document.published_on,
                        disclosed_time=None,
                        disclosure_number=document.disclosure_number,
                        document_type=f"PDFDisplayFinancialStatements_Consolidated_{document.accounting_standard}",
                    )
                )
        components = tuple(parts)
        profit = pdf_selection.amounts_yen.get("parent_profit")
        basis, standard = current.statement_basis, current.accounting_standard
    if (
        pdf_selection is not None
        and pdf_selection.blocks_summary_ttm_fallback
        and not pdf_selection.native_parent_profit_unchanged
    ):
        components, profit = (), None
    actual_rows = _actual_rows(normalized.summaries)
    anchor_period = max(map(accounting_period_identity, actual_rows), default=None)
    reporting = reporting_basis_rows(actual_rows)

    def candidates_in(period: AccountingPeriodKey | None) -> list[JQuantsFinancialSummary]:
        return latest_disclosure_candidates(
            [row for row in reporting if accounting_period_identity(row) == period]
        )

    anchor_candidates = candidates_in(anchor_period)
    component_candidates = [candidates_in(accounting_period_identity(row)) for row in rows]
    basis_conflict = len({statement_basis(row) for row in anchor_candidates}) > 1 or any(
        {statement_basis(candidate) for candidate in candidates} != {statement_basis(row)}
        for row, candidates in zip(rows, component_candidates, strict=True)
    )
    standard_conflict = len({accounting_standard(row) for row in anchor_candidates}) > 1 or any(
        {accounting_standard(candidate) for candidate in candidates} != {accounting_standard(row)}
        for row, candidates in zip(rows, component_candidates, strict=True)
    )
    price = adjusted_price.price if adjusted_price is not None else None
    price_date = adjusted_price.traded_at if adjusted_price is not None else None
    shares = capital.shares_ex_treasury
    market_cap = None
    reason = None
    if price is None or price_date is None:
        reason = "missing_price"
    elif price_date > as_of or not isfinite(price) or price <= 0:
        reason = "invalid_price"
    elif shares is None or shares <= 0:
        reason = capital.failure_reason or "missing_capital_basis"
    else:
        market_cap = price * shares
        if not isfinite(market_cap) or market_cap <= 0:
            market_cap = None
            reason = "invalid_market_cap"
    if reason in (None, "missing_capital_basis") and basis_conflict:
        reason = "conflicting_statement_basis"
    if reason in (None, "missing_capital_basis") and standard_conflict:
        reason = "conflicting_accounting_standard"
    if reason is None and profit is None:
        reason = "unavailable_annual_profit"
    if reason is None and basis not in ("consolidated", "nonconsolidated"):
        reason = "unknown_statement_basis"
    exchange_on, scope_on, scope_reason = stock_exchange_boundaries(capital_actions, projected)
    if (
        exchange_on is not None
        and (
            not components
            or any(
                part.period_start is None or part.period_start < exchange_on for part in components
            )
        )
        and reason not in {"missing_price", "invalid_price", "invalid_market_cap"}
    ):
        reason = scope_reason or POST_EXCHANGE_ATTRIBUTION_UNOBSERVED
    if (
        scope_on is not None
        and any(part.period_start is None or part.period_start < scope_on for part in components)
        and reason not in {"missing_price", "invalid_price", "invalid_market_cap"}
    ):
        reason = scope_reason
    value = profit / market_cap if reason is None and profit is not None and market_cap else None
    if value is not None and not isfinite(value):
        value = None
        reason = "invalid_earnings_yield"
    return EarningsPrice(
        as_of=as_of,
        price_date=price_date,
        price_yen=price,
        shares_ex_treasury=shares,
        market_cap_yen=market_cap,
        profit_ttm_yen=profit,
        statement_basis=None if basis_conflict else basis,
        profit_components=components,
        earnings_yield=value,
        unavailable_reason=reason,
        share_basis_adjustments=normalized.basis_adjustments,
        capital_basis_source=capital.source,
        accounting_standard=None if standard_conflict else standard,
        accounting_disclosures=_accounting_disclosures([*rows, *anchor_candidates]),
        stock_exchange_effective_on=exchange_on,
        consolidation_scope_boundary_on=scope_on,
        consolidation_scope_reason=scope_reason,
    )
