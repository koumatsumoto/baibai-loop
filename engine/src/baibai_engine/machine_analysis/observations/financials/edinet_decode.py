"""Pure EDINET field decoding for retained document observations, CSV and SQLite reads."""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import date
from typing import Any, cast

from pydantic import TypeAdapter

from baibai_engine.data_collection.providers.edinet.fields import (
    parse_optional_date,
    parse_sec_code,
    text_or_none,
)
from baibai_engine.machine_analysis.observations.financials.edinet_cash_evidence import (
    EdinetReportedCashFact,
    canonical_cash_evidence,
)
from baibai_engine.machine_analysis.observations.financials.edinet_models import (
    EdinetCashCurrencyContrast,
    EdinetMetricRecord,
    EdinetOrdinaryShareEvidence,
)
from baibai_engine.machine_analysis.observations.financials.metric_quality import TTMQuality


def normalize_metric_record(record: Mapping[str, Any]) -> EdinetMetricRecord:
    """Decode the canonical extracted-metric columns, not a native EDINET response."""
    return EdinetMetricRecord(
        ticker=parse_sec_code(record.get("ticker")),
        sales_ttm=to_float(record.get("sales_ttm")),
        ocf_ttm=to_float(record.get("ocf_ttm")),
        debt=to_float(record.get("debt")),
        cash=to_float(record.get("cash")),
        investment_securities=to_float(record.get("investment_securities")),
        ebitda_ttm=to_float(record.get("ebitda_ttm")),
        consolidation_basis=text_or_none(record.get("consolidation_basis")),
        ttm_quality_ev_ebitda=_parse_optional_ttm_quality(record.get("ttm_quality_ev_ebitda")),
        ttm_quality_p_s=_parse_ttm_quality(record.get("ttm_quality_p_s")),
        ttm_quality_pcfr=_parse_ttm_quality(record.get("ttm_quality_pcfr")),
        operating_profit_ttm=to_float(record.get("operating_profit_ttm")),
        depreciation_and_amortization_ttm=to_float(record.get("depreciation_and_amortization_ttm")),
        capex_ttm=to_float(record.get("capex_ttm")),
        ocf_receivables_cash_effect=to_float(record.get("ocf_receivables_cash_effect")),
        ocf_inventories_cash_effect=to_float(record.get("ocf_inventories_cash_effect")),
        ocf_payables_cash_effect=to_float(record.get("ocf_payables_cash_effect")),
        ocf_contract_liabilities_cash_effect=to_float(
            record.get("ocf_contract_liabilities_cash_effect")
        ),
        ocf_advances_received_cash_effect=to_float(record.get("ocf_advances_received_cash_effect")),
        ocf_unearned_revenue_cash_effect=to_float(record.get("ocf_unearned_revenue_cash_effect")),
        ocf_construction_advances_cash_effect=to_float(
            record.get("ocf_construction_advances_cash_effect")
        ),
        ocf_other_payables_cash_effect=to_float(record.get("ocf_other_payables_cash_effect")),
        capex_ppe_reported=to_float(record.get("capex_ppe_reported")),
        capex_intangible_reported=to_float(record.get("capex_intangible_reported")),
        financing_lease_repayments_cash_effect=to_float(
            record.get("financing_lease_repayments_cash_effect")
        ),
        financing_noncontrolling_dividends_cash_effect=to_float(
            record.get("financing_noncontrolling_dividends_cash_effect")
        ),
        fcf_ttm=to_float(record.get("fcf_ttm")),
        net_cash=to_float(record.get("net_cash")),
        equity=to_float(record.get("equity")),
        total_assets=to_float(record.get("total_assets")),
        ttm_quality_fcf=_parse_optional_ttm_quality(record.get("ttm_quality_fcf")),
        ttm_quality_net_cash=_parse_ttm_quality(record.get("ttm_quality_net_cash")),
        source_doc_id=text_or_none(record.get("source_doc_id")),
        document_type=text_or_none(record.get("document_type")),
        source_submit_datetime=text_or_none(record.get("source_submit_datetime")),
        source_period_start=parse_optional_date(record.get("source_period_start")),
        source_period_end=parse_optional_date(record.get("source_period_end")),
        capex_source=text_or_none(record.get("capex_source")),
        failure_reasons=record.get("failure_reasons") or (),
        reported_ordinary_share_basis=decode_ordinary_share_basis(
            record.get("reported_ordinary_share_basis")
        ),
        reported_cash_flow_evidence=decode_reported_cash_flow_evidence(
            record.get("reported_cash_flow_evidence")
        ),
        balance_sheet_date=decode_balance_sheet_date(record.get("balance_sheet_date")),
        reported_cash_currency_contrast=decode_cash_currency_contrast(
            record.get("reported_cash_currency_contrast")
        ),
    )


def decode_balance_sheet_date(value: str | date | None) -> date | None:
    if value is None or type(value) is date:
        return value
    if not isinstance(value, str):
        raise ValueError("invalid EDINET balance sheet date")
    parsed = date.fromisoformat(value)
    if parsed.isoformat() != value:
        raise ValueError("invalid EDINET balance sheet date")
    return parsed


_ORDINARY_SHARE_BASIS: TypeAdapter[EdinetOrdinaryShareEvidence] = TypeAdapter(
    EdinetOrdinaryShareEvidence
)
_CASH_FLOW_EVIDENCE = TypeAdapter(tuple[EdinetReportedCashFact, ...])
_CASH_CURRENCY_CONTRAST = TypeAdapter(EdinetCashCurrencyContrast)


def decode_cash_currency_contrast(value: Any) -> EdinetCashCurrencyContrast | None:
    if value is None:
        return None
    return _CASH_CURRENCY_CONTRAST.validate_json(
        value if isinstance(value, str) else json.dumps(value)
    )


def encode_cash_currency_contrast(value: EdinetCashCurrencyContrast) -> dict[str, Any]:
    return cast(dict[str, Any], _CASH_CURRENCY_CONTRAST.dump_python(value, mode="json"))


def decode_reported_cash_flow_evidence(value: Any) -> tuple[EdinetReportedCashFact, ...] | None:
    if value is None:
        return None
    return canonical_cash_evidence(
        _CASH_FLOW_EVIDENCE.validate_json(value if isinstance(value, str) else json.dumps(value))
    )


def decode_ordinary_share_basis(value: Any) -> EdinetOrdinaryShareEvidence | None:
    if value is None:
        return None
    return _ORDINARY_SHARE_BASIS.validate_json(
        value if isinstance(value, str) else json.dumps(value)
    )


def encode_ordinary_share_basis(value: EdinetOrdinaryShareEvidence) -> dict[str, Any]:
    return cast(dict[str, Any], _ORDINARY_SHARE_BASIS.dump_python(value, mode="json"))


def _parse_optional_ttm_quality(value: Any) -> TTMQuality | None:
    try:
        return TTMQuality(value)
    except (ValueError, TypeError):
        return None


def _parse_ttm_quality(value: Any) -> TTMQuality:
    raw = str(value or TTMQuality.UNAVAILABLE.value)
    try:
        return TTMQuality(raw)
    except ValueError:
        return TTMQuality.UNAVAILABLE


def to_float(value: Any) -> float | None:
    if value in (None, "", "-", "null"):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None
