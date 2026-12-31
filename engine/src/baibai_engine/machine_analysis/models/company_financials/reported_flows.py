"""現行モデルの報告残高・フロー契約。保存済み世代や物理列は変更しない。"""

from __future__ import annotations

from dataclasses import asdict

from baibai_engine.machine_analysis.models.company_financials.metrics.capital import (
    ENTITY_SCALE_MISMATCH,
)
from baibai_engine.machine_analysis.models.company_financials.metrics.models import (
    FinancialSnapshot,
)
from baibai_engine.machine_analysis.observations.financials.edinet_models import EdinetMetricRecord
from baibai_engine.machine_analysis.observations.financials.metric_quality import TTMQuality


def financial_observation_payload(
    snapshot: FinancialSnapshot, edinet: EdinetMetricRecord | None
) -> dict[str, object]:
    """報告値を残し、12か月が成立しない額を年間倍率の分母・分子にしない。"""
    result: dict[str, object] = asdict(snapshot)
    if snapshot.reported_jquants_cash_currency is None:
        result.pop("reported_jquants_cash_currency")
    if snapshot.earnings_forecast_ranges is None:
        result.pop("earnings_forecast_ranges")
    if snapshot.capital_basis_source is None:
        result.pop("capital_basis_source")
    if snapshot.same_state_equity_source is None:
        result.pop("same_state_equity_source")
    result["edinet_reported_flows"] = _reported_flows(edinet)
    result["edinet_reported_balances"] = _reported_balances(snapshot, edinet)
    if snapshot.ttm_quality_fcf_yield != TTMQuality.EXACT:
        result["fcf_yield"] = None
    if snapshot.ttm_quality_ev_ebitda != TTMQuality.EXACT:
        result["ev_ebitda"] = None
    return result


def _reported_balances(
    snapshot: FinancialSnapshot, record: EdinetMetricRecord | None
) -> dict[str, object] | None:
    if record is None:
        return None
    lower_bound = (
        record.reported_debt_lower_bound
        if ENTITY_SCALE_MISMATCH not in (snapshot.edinet_failure_reasons or "").split(",")
        else None
    )
    measured = (
        record.balance_sheet_date
        if any(
            value is not None
            for value in (snapshot.cash, snapshot.debt, snapshot.investment_securities, lower_bound)
        )
        else None
    )
    return {
        "amount_unit": "JPY",
        "amounts": {
            "cash": snapshot.cash,
            "debt": snapshot.debt,
            **({"reported_debt_lower_bound": lower_bound} if lower_bound is not None else {}),
            "net_cash": snapshot.net_cash,
            "investment_securities": snapshot.investment_securities,
        },
        "consolidation_basis": record.consolidation_basis,
        "source_doc_id": record.source_doc_id,
        "source_submit_datetime": record.source_submit_datetime,
        "document_type": record.document_type,
        "measurement_date": {
            "date": measured.isoformat() if measured is not None else None,
            "reason": None if measured is not None else "fact_date_not_retained",
        },
        "filing_fiscal_period": {
            "start": record.source_period_start,
            "end": record.source_period_end,
        },
        "failure_reasons": snapshot.edinet_failure_reasons,
        "interpretation": (
            "reported_debt_components_lower_bound_not_total_debt"
            if lower_bound is not None
            else "selected_debt_components_not_proof_of_total_debt_or_distributable_cash"
        ),
    }


def _reported_flows(record: EdinetMetricRecord | None) -> dict[str, object] | None:
    if record is None:
        return None
    kind = {
        "120": "annual",
        "130": "annual",
        "140": "year_to_date",
        "150": "year_to_date",
        "160": "interim",
        "170": "interim",
    }.get(record.document_type or "", "unknown")
    return {
        "period_kind": kind,
        "amount_unit": "JPY",
        "amounts": {
            "sales": record.sales_ttm,
            "operating_cash_flow": record.ocf_ttm,
            "operating_profit": record.operating_profit_ttm,
            "depreciation_and_amortization": record.depreciation_and_amortization_ttm,
            "ebitda": record.ebitda_ttm,
            "capex": record.capex_ttm,
            "free_cash_flow": record.fcf_ttm,
            # OCF・財務CFの内訳は報告符号を保持し、欠測を補わない。
            "ocf_receivables_cash_effect": record.ocf_receivables_cash_effect,
            "ocf_inventories_cash_effect": record.ocf_inventories_cash_effect,
            "ocf_payables_cash_effect": record.ocf_payables_cash_effect,
            "ocf_contract_liabilities_cash_effect": record.ocf_contract_liabilities_cash_effect,
            "ocf_advances_received_cash_effect": record.ocf_advances_received_cash_effect,
            "ocf_unearned_revenue_cash_effect": record.ocf_unearned_revenue_cash_effect,
            "ocf_construction_advances_cash_effect": record.ocf_construction_advances_cash_effect,
            "ocf_other_payables_cash_effect": record.ocf_other_payables_cash_effect,
            # 設備取得の内訳は支出額の大きさ。原本のCF符号ではない。
            "capex_ppe_reported": record.capex_ppe_reported,
            "capex_intangible_reported": record.capex_intangible_reported,
            "financing_lease_repayments_cash_effect": record.financing_lease_repayments_cash_effect,
            "financing_noncontrolling_dividends_cash_effect": (
                record.financing_noncontrolling_dividends_cash_effect
            ),
        },
        # 既存metricはcontext日付を持たず、年度metadataのexactを実測期間へ読み替えない。
        "measurement_period": {
            "start": None,
            "end": None,
            "reason": "fact_dates_not_retained",
        },
        "filing_fiscal_period": {
            "start": record.source_period_start,
            "end": record.source_period_end,
        },
        "consolidation_basis": record.consolidation_basis,
        "source_doc_id": record.source_doc_id,
        **(
            {
                "reported_cash_flow_evidence": [
                    fact.evidence_payload() for fact in record.reported_cash_flow_evidence
                ]
            }
            if record.reported_cash_flow_evidence is not None
            else {}
        ),
        "annual_quality": {
            "sales": record.ttm_quality_p_s,
            "operating_cash_flow": record.ttm_quality_pcfr,
            "ebitda": record.ttm_quality_ev_ebitda,
            "free_cash_flow": record.ttm_quality_fcf,
        },
        "annual_quality_basis": "annual_filing_metadata_not_native_fact_dates",
    }
