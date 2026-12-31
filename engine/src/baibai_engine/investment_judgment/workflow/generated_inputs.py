"""固定したモデル生成をL3へ渡す。再計算・旧ERへのfallback・候補再選定はしない。"""

from __future__ import annotations

from collections.abc import Sequence, Set
from copy import deepcopy
from datetime import date, datetime, time
from math import isfinite
from typing import cast

from pydantic import JsonValue

from baibai_engine.investment_judgment.cash_flow_use import (
    GENERATED_CASH_FLOW_RATIOS,
    CashFlowLimit,
    cash_flow_limit,
    label_reported_cash,
)
from baibai_engine.machine_analysis.generation.contracts import (
    GeneratedModel,
    GenerationMetadata,
    ModelInputSlice,
)
from baibai_engine.machine_analysis.models.company_financials.metrics.capital import (
    ENTITY_SCALE_MISMATCH,
)
from baibai_engine.machine_analysis.observations.financials.financial_periods import (
    is_annual_period,
)
from baibai_engine.primitives.jquants_calendar import cash_equity_close_time
from baibai_engine.primitives.time import JST

_AFTER_PPE_AND_INTANGIBLE = "operating_cash_flow_after_ppe_and_intangible"
_AFTER_REPORTED_LEASE = "operating_cash_flow_after_ppe_intangible_and_lease_repayments"
_AFTER_CAPEX_AND_NCI = "operating_cash_flow_after_ppe_intangible_and_nci_dividends"
_AFTER_PPE_REPORTED_LEASE = "operating_cash_flow_after_ppe_and_lease_repayments"
_AFTER_INTANGIBLE = "operating_cash_flow_after_intangible"
_AFTER_INTANGIBLE_REPORTED_LEASE = "operating_cash_flow_after_intangible_and_lease_repayments"
_WC_EFFECT_KEYS = (
    "ocf_receivables_cash_effect",
    "ocf_inventories_cash_effect",
    "ocf_payables_cash_effect",
)
_AFTER_CAPEX_EXCLUDING_THREE_WC = (
    "operating_cash_flow_after_ppe_and_intangible_excluding_receivables_inventory_payables_effect"
)
_AFTER_PPE_EXCLUDING_THREE_WC = (
    "operating_cash_flow_after_ppe_excluding_receivables_inventory_payables_effect"
)
_WC_TIMING_NOTE = (
    "売上債権（契約資産との合算開示を含む）・棚卸資産・仕入債務の3項目の報告済み増減額を除いた感応度も示す。"
    "その他の運転資金・税・一時要因は未調整であり、継続的な現金創出額の推定ではない。"
)

_AFTER_CAPEX_EXCLUDING_CONSTRUCTION_WC = (
    "operating_cash_flow_after_ppe_and_intangible_"
    "excluding_receivables_payables_construction_advances_effect"
)
_AFTER_PPE_EXCLUDING_CONSTRUCTION_WC = (
    "operating_cash_flow_after_ppe_excluding_receivables_payables_construction_advances_effect"
)
_CONSTRUCTION_WC_TIMING_NOTE = (
    "棚卸資産の増減額は未確認。売上債権（契約資産との合算開示を含む）・仕入債務・未成工事受入金の"
    "3項目の報告済み増減額を除いた感応度も示す。"
    "未成工事支出金等・その他の運転資金・税・一時要因は未調整であり、"
    "継続的な現金創出額の推定ではない。"
)


def _valuation_price_warning(model: dict[str, JsonValue]) -> dict[str, str] | None:
    if not isinstance(price := model.get("earnings_price"), dict):
        return None
    observed, expected = price.get("price_date"), model.get("expected_price_date")
    if not isinstance(observed, str) or not isinstance(expected, str):
        return None
    try:
        observed_day, expected_day = date.fromisoformat(observed), date.fromisoformat(expected)
    except ValueError:
        return None
    if observed_day == expected_day:
        return None
    return {
        "observed_price_date": observed_day.isoformat(),
        "expected_price_date": expected_day.isoformat(),
        "interpretation": "The recorded price is from the observed session, not the expected one; "
        "do not compare any price-based valuation metrics as same-session ratios.",
    }


def _positive_ratio(value: JsonValue) -> bool:
    return (type(value) is int and value > 0) or (
        type(value) is float and isfinite(value) and value > 0
    )


def _reported_forecast_per_field(
    financial: dict[str, JsonValue], forecast: dict[str, JsonValue]
) -> str | None:
    if forecast.get("status") == "confirmed" and _positive_ratio(financial.get("per_forward")):
        return "per_forward"
    if forecast.get("status") == "range":
        ranges = financial.get("earnings_forecast_ranges")
        bounds = ranges.get("per_forward") if isinstance(ranges, dict) else None
        if (
            isinstance(bounds, list)
            and len(bounds) == 2
            and all(_positive_ratio(value) for value in bounds)
        ):
            return "earnings_forecast_ranges.per_forward"
    return None


def _nonannual_reported_period(source: dict[str, JsonValue]) -> dict[str, object] | None:
    start, end = source.get("period_start"), source.get("period_end")
    if not isinstance(start, str) or not isinstance(end, str):
        return None
    try:
        start_day, end_day = date.fromisoformat(start), date.fromisoformat(end)
    except ValueError:
        return None
    if start_day > end_day or is_annual_period(start_day, end_day):
        return None
    return {
        "period_start": start_day.isoformat(),
        "period_end": end_day.isoformat(),
        "period_days": (end_day - start_day).days + 1,
    }


def _reported_forecast_period_basis(financial: dict[str, JsonValue]) -> dict[str, object] | None:
    forecast = financial.get("earnings_forecast_source")
    if (
        not isinstance(forecast, dict)
        or (affected := _reported_forecast_per_field(financial, forecast)) is None
        or (period := _nonannual_reported_period(forecast)) is None
    ):
        return None
    return {
        **period,
        "affected_ratios": [affected],
        "interpretation": (
            "会社予想の変則決算期間のEPSを分母とした倍率。"
            "12か月の利益倍率ではなく、通常の通期・TTMのPERと直接比較しない。年率換算は行わない。"
        ),
    }


def _reported_forecast_profit_basis(
    financial: dict[str, JsonValue],
) -> dict[str, object] | None:
    """Separate the reported net-forecast multiple from recurring earnings."""

    forecast = financial.get("earnings_forecast_source")
    if not isinstance(forecast, dict) or forecast.get("status") != "confirmed":
        return None
    number = forecast.get("disclosure_number")
    if (
        forecast.get("basis") not in ("consolidated", "nonconsolidated")
        or forecast.get("target_basis") != forecast.get("basis")
        or not isinstance(number, str)
        or not number
        or any(
            forecast.get(field) != number
            for field in (
                "forecast_eps_source_records",
                "forecast_profit_source_records",
                "forecast_ordinary_profit_source_records",
            )
        )
    ):
        return None
    start, end = forecast.get("period_start"), forecast.get("period_end")
    if not isinstance(start, str) or not isinstance(end, str):
        return None
    try:
        if date.fromisoformat(start) > date.fromisoformat(end):
            return None
    except ValueError:
        return None
    ordinary, profit = (
        financial.get("forecast_ordinary_profit_yen"),
        financial.get("forecast_profit_yen"),
    )
    if (
        _reported_forecast_per_field(financial, forecast) != "per_forward"
        or not _positive_ratio(financial.get("forecast_eps_yen"))
        or not _positive_ratio(profit)
        or not (
            (type(ordinary) is int and ordinary <= 0)
            or (type(ordinary) is float and isfinite(ordinary) and ordinary <= 0)
        )
    ):
        return None
    return {
        "forecast_disclosure_number": number,
        "period_start": start,
        "period_end": end,
        "forecast_profit_yen": profit,
        "forecast_ordinary_profit_yen": ordinary,
        "affected_ratios": ["per_forward"],
        "interpretation": (
            "会社予想の純利益は黒字だが経常利益はゼロ以下。"
            "予想PERの低さだけで継続収益力を判断せず、利益差額の内訳を確認する。"
        ),
    }


def _reported_dividend_period_basis(financial: dict[str, JsonValue]) -> dict[str, object] | None:
    """Keep actual and forecast reported dividend periods separate from the annual label."""
    periods: dict[str, object] = {}
    for role in ("actual", "forecast"):
        source_field = f"dividend_{role}_source"
        amount_field = f"dps_{role}_annual"
        source, amount = financial.get(source_field), financial.get(amount_field)
        if (
            not isinstance(source, dict)
            or source.get("basis") != "issuer_dividend"
            or not (
                (type(amount) is int and amount >= 0)
                or (type(amount) is float and isfinite(amount) and amount >= 0)
            )
        ):
            continue
        if role == "actual":
            if (
                financial.get("dividend_actual_basis") != "actual_reported"
                or source.get("period_type") != "FY"
            ):
                continue
        elif source.get("status") != "confirmed" or source.get("target_basis") != "issuer_dividend":
            continue
        if (period := _nonannual_reported_period(source)) is not None:
            periods[role] = {
                **period,
                "reported_field": amount_field,
                "source_field": source_field,
            }
    if not periods:
        return None
    return {
        **periods,
        "interpretation": (
            "ここに示す配当実績・会社予想は変則決算期間の報告額。通常の1年分とはしない。"
            "期間や株式単位の違いを無視した配当比較・年率換算・権利や入金・将来配当の推定は行わない。"
        ),
    }


def _valuation_forecast_price_warning(model: dict[str, JsonValue]) -> dict[str, object] | None:
    price, financial = model.get("earnings_price"), model.get("financial")
    if not isinstance(price, dict) or not isinstance(financial, dict):
        return None
    forecast = financial.get("earnings_forecast_source")
    if not isinstance(forecast, dict):
        return None
    observed, disclosed = price.get("price_date"), forecast.get("disclosed_at")
    number = forecast.get("disclosure_number")
    if (
        not isinstance(observed, str)
        or not isinstance(disclosed, str)
        or not isinstance(number, str)
        or not number
        or forecast.get("forecast_eps_source_records") != number
        or not _positive_ratio(price.get("price_yen"))
        or price.get("price_yen") != financial.get("market_price_yen")
    ):
        return None
    if (affected := _reported_forecast_per_field(financial, forecast)) is None:
        return None
    try:
        price_day, disclosure_day = date.fromisoformat(observed), date.fromisoformat(disclosed)
    except ValueError:
        return None
    if disclosure_day < price_day:
        return None
    # J-Quants discloses a local Japanese time. A later disclosure day is
    # enough evidence by itself, but an unknown clock cannot prove same-day
    # publication after the close.
    clock = forecast.get("disclosed_time")
    try:
        disclosed_time = time.fromisoformat(clock) if isinstance(clock, str) else None
    except ValueError:
        disclosed_time = None
    if disclosed_time is not None and disclosed_time.tzinfo is not None:
        disclosed_time = None
    if disclosure_day == price_day and (
        disclosed_time is None or disclosed_time <= cash_equity_close_time(price_day)
    ):
        return None
    return {
        "observed_price_date": observed,
        "forecast_disclosed_at": disclosed,
        "forecast_disclosed_time": clock if disclosed_time is not None else None,
        "forecast_disclosure_number": number,
        "affected_ratios": [affected],
        "interpretation": (
            "会社予想の公表前の終値で計算した参考PER。"
            "公表後の株価で成立した倍率とはみなさず、次の立会の価格を確認する。"
        ),
    }


def _edinet_balance_ratios(financial: dict[str, JsonValue]) -> list[str]:
    return [
        name
        for name in ("ev_ebitda", "net_cash_to_market_cap")
        if type(value := financial.get(name)) is int or (type(value) is float and isfinite(value))
    ]


def _valuation_scope_warning(model: dict[str, JsonValue]) -> dict[str, object] | None:
    financial = model.get("financial")
    if not isinstance(financial, dict):
        return None
    balances, book = financial.get("edinet_reported_balances"), financial.get("book_equity")
    if not isinstance(balances, dict) or not isinstance(book, dict):
        return None
    edinet, jquants = balances.get("consolidation_basis"), book.get("statement_basis")
    if edinet == "non_consolidated":
        edinet = "nonconsolidated"
    scopes = ("consolidated", "nonconsolidated")
    if edinet not in scopes or jquants not in scopes or edinet == jquants:
        return None
    ratios = _edinet_balance_ratios(financial)
    if not ratios:
        return None
    return {
        "edinet_balance_scope": edinet,
        "jquants_book_scope": jquants,
        "affected_ratios": ratios,
        "interpretation": (
            "EDINETの現金・負債と短信の簿価で連結範囲が異なります。"
            "記録された倍率を同じ範囲の資産・債務評価として比較しないでください。"
        ),
    }


def _reported_cash_balance_comparison(
    payload: dict[str, JsonValue], financial: dict[str, JsonValue]
) -> dict[str, object] | None:
    """Expose material differences between reported cash definitions, not a new valuation."""
    balances, equivalents = (
        financial.get("edinet_reported_balances"),
        financial.get("cash_eq_source"),
    )
    if (
        not isinstance(balances, dict)
        or not isinstance(equivalents, dict)
        or "net_cash_to_market_cap" not in _edinet_balance_ratios(financial)
        or balances.get("amount_unit") != "JPY"
    ):
        return None
    scope = balances.get("consolidation_basis")
    if scope == "non_consolidated":
        scope = "nonconsolidated"
    measurement, amounts = balances.get("measurement_date"), balances.get("amounts")
    day = measurement.get("date") if isinstance(measurement, dict) else None
    doc, disclosure = balances.get("source_doc_id"), equivalents.get("disclosure_number")
    if (
        scope not in ("consolidated", "nonconsolidated")
        or scope != equivalents.get("statement_basis")
        or not isinstance(day, str)
        or day != equivalents.get("period_end")
        or not isinstance(doc, str)
        or not doc
        or not isinstance(disclosure, str)
        or not disclosure
        or not isinstance(amounts, dict)
    ):
        return None
    cash, debt, cash_eq = amounts.get("cash"), amounts.get("debt"), financial.get("cash_eq")
    if not all(
        type(value) in (int, float) and isfinite(cast(float, value)) and cast(float, value) >= 0
        for value in (cash, debt, cash_eq)
    ):
        return None
    reported_difference = cast(float, cash) - cast(float, debt)
    equivalents_difference = cast(float, cash_eq) - cast(float, debt)
    price_context: dict[str, object] = {}
    interpretation = (
        "同じ期末・連単表示でも、現金の区分を変えると抽出債務との差の正負が反転します。"
    )
    if not (
        reported_difference > 0 > equivalents_difference
        or equivalents_difference > 0 > reported_difference
    ):
        price, cap = payload.get("earnings_price"), financial.get("market_cap")
        if (
            not isinstance(price, dict)
            or not _positive_ratio(cap)
            or cap != price.get("market_cap_yen")
            or not _positive_ratio(price.get("price_yen"))
            or price.get("price_yen") != financial.get("market_price_yen")
            or not _positive_ratio(price.get("shares_ex_treasury"))
            or not 0
            < min(reported_difference, equivalents_difference)
            < cast(float, cap)
            < max(reported_difference, equivalents_difference)
        ):
            return None
        observed, as_of = price.get("price_date"), payload.get("as_of")
        if (
            not isinstance(observed, str)
            or not isinstance(as_of, str)
            or (observed != payload.get("expected_price_date"))
        ):
            return None
        try:
            if (
                not date.fromisoformat(day)
                <= date.fromisoformat(observed)
                <= date.fromisoformat(as_of)
            ):
                return None
        except ValueError:
            return None
        price_context = {"market_cap_yen": cap, "market_cap_price_date": observed}
        interpretation = (
            "同じ期末・連単表示の抽出債務との差が、現金区分によって"
            "基準終値の時価総額を上回る場合と下回る場合があります。"
        )
    return {
        **price_context,
        "measurement_date": day,
        "statement_basis": scope,
        "edinet_source_doc_id": doc,
        "jquants_cash_equivalents_disclosure_number": disclosure,
        "edinet_cash_yen": cash,
        "jquants_cash_equivalents_yen": cash_eq,
        "reported_debt_yen": debt,
        "edinet_cash_minus_reported_debt_yen": reported_difference,
        "jquants_cash_equivalents_minus_reported_debt_yen": equivalents_difference,
        "interpretation": (
            interpretation + "原本の現預金・現金同等物の調整注記と債務範囲を確認してください。"
            "いずれも全債務の確認や自由に配れる現金ではありません。"
        ),
    }


def _reported_cash_timing_comparison(
    payload: dict[str, JsonValue], financial: dict[str, JsonValue]
) -> dict[str, object] | None:
    """Disclose an old cash-equivalents ratio, not a newer cash valuation."""
    balances, equivalents, price = (
        financial.get("edinet_reported_balances"),
        financial.get("cash_eq_source"),
        payload.get("earnings_price"),
    )
    if (
        not isinstance(balances, dict)
        or not isinstance(equivalents, dict)
        or not isinstance(price, dict)
        or balances.get("amount_unit") != "JPY"
        or equivalents.get("accounting_standard") != "JP"
    ):
        return None
    # Restrict this comparison to the yen-denominated Japanese-standard source
    # observed in the actual cohort; a different currency basis is not implied.
    scope = balances.get("consolidation_basis")
    if scope == "non_consolidated":
        scope = "nonconsolidated"
    measurement, amounts = balances.get("measurement_date"), balances.get("amounts")
    doc, disclosure = balances.get("source_doc_id"), equivalents.get("disclosure_number")
    if (
        scope not in ("consolidated", "nonconsolidated")
        or scope != equivalents.get("statement_basis")
        or not isinstance(measurement, dict)
        or not isinstance(amounts, dict)
        or not isinstance(doc, str)
        or not doc
        or not isinstance(disclosure, str)
        or not disclosure
    ):
        return None
    observed, expected = price.get("price_date"), payload.get("expected_price_date")
    dates = (
        equivalents.get("period_end"),
        measurement.get("date"),
        observed,
        payload.get("as_of"),
        equivalents.get("disclosed_at"),
        balances.get("source_submit_datetime"),
    )
    if observed != expected or not all(isinstance(value, str) for value in dates):
        return None
    try:
        old_day, new_day, quote_day, as_of, old_disclosed = (
            date.fromisoformat(cast(str, value)) for value in dates[:5]
        )
        submitted = datetime.fromisoformat(cast(str, dates[5]))
    except ValueError:
        return None
    new_disclosed = (
        submitted.astimezone(JST).date() if submitted.tzinfo is not None else submitted.date()
    )
    if not (
        old_day < new_day <= quote_day <= as_of
        and old_day <= old_disclosed <= as_of
        and new_day <= new_disclosed <= as_of
    ):
        return None
    cash_eq, cash, ratio, cap = (
        financial.get("cash_eq"),
        amounts.get("cash"),
        financial.get("cash_to_market_cap"),
        financial.get("market_cap"),
    )
    quote, shares = price.get("price_yen"), price.get("shares_ex_treasury")
    if (
        not all(
            (type(value) is int and value >= 0)
            or (type(value) is float and isfinite(value) and value >= 0)
            for value in (cash_eq, cash, ratio)
        )
        or cash != financial.get("cash")
        or not all(_positive_ratio(value) for value in (cap, quote, shares))
        or cap != price.get("market_cap_yen")
        or quote != financial.get("market_price_yen")
        or shares != financial.get("shares_ex_treasury")
        or cap != cast(float, quote) * cast(float, shares)
        or ratio != cast(float, cash_eq) / cast(float, cap)
        or not min(cast(float, cash_eq), cast(float, cash))
        < cast(float, cap)
        < max(cast(float, cash_eq), cast(float, cash))
    ):
        return None
    return {
        "statement_basis": scope,
        "jquants_cash_equivalents_disclosure_number": disclosure,
        "jquants_cash_equivalents_measurement_date": old_day.isoformat(),
        "jquants_cash_equivalents_yen": cash_eq,
        "edinet_source_doc_id": doc,
        "edinet_cash_measurement_date": new_day.isoformat(),
        "edinet_cash_yen": cash,
        "market_cap_yen": cap,
        "market_cap_price_date": quote_day.isoformat(),
        "recorded_cash_to_market_cap": ratio,
        "interpretation": (
            "記録された現金比率は以前の短信の現金同等物で計算されています。"
            "基準終値の時価総額に対する上下関係が、より新しい期末のEDINET報告現金と逆になります。"
            "現金の区分と測定日が異なり、増減・自由に使える資金・純現金・割安を確定しません。"
        ),
    }


def _reported_debt_lower_bound_context(financial: dict[str, JsonValue]) -> dict[str, object] | None:
    """A dated debt floor can exceed the same reported cash, without pricing net debt."""
    balances = financial.get("edinet_reported_balances")
    if not isinstance(balances, dict) or balances.get("amount_unit") != "JPY":
        return None
    scope, doc = balances.get("consolidation_basis"), balances.get("source_doc_id")
    measurement, amounts = balances.get("measurement_date"), balances.get("amounts")
    day = measurement.get("date") if isinstance(measurement, dict) else None
    if (
        scope not in ("consolidated", "non_consolidated")
        or not isinstance(doc, str)
        or not doc
        or not isinstance(day, str)
        or not isinstance(amounts, dict)
    ):
        return None
    try:
        measured = date.fromisoformat(day)
    except ValueError:
        return None
    cash, floor = amounts.get("cash"), amounts.get("reported_debt_lower_bound")
    if not all(
        type(value) in (int, float) and isfinite(cast(float, value)) and cast(float, value) >= 0
        for value in (cash, floor)
    ) or cast(float, floor) <= cast(float, cash):
        return None
    return {
        "measurement_date": measured.isoformat(),
        "consolidation_basis": scope,
        "edinet_source_doc_id": doc,
        "reported_cash_yen": cash,
        "reported_debt_lower_bound_yen": floor,
        "interpretation": (
            "この報告期末の現金額では確認済みの債務下限を賄えない。"
            "全債務額や現在の純現金・自由資金を確定するものではない。"
        ),
    }


def annual_flow_basis(values: dict[str, JsonValue]) -> dict[str, JsonValue] | None:
    flows = values.get("edinet_reported_flows")
    if not isinstance(flows, dict) or flows.get("period_kind") != "annual":
        return None
    period = flows.get("filing_fiscal_period")
    if not isinstance(period, dict) or not period.get("start") or not period.get("end"):
        return None
    basis: dict[str, JsonValue] = {"filing_fiscal_period": period}
    scope = flows.get("consolidation_basis")
    if scope in ("consolidated", "non_consolidated"):
        basis["consolidation_basis"] = scope
    return basis


def valuation_warnings(payload: dict[str, JsonValue]) -> dict[str, object]:
    """比較上の注意は調査用の表示に添え、保存した財務モデル自体は変えない。"""
    warnings: dict[str, object] = {}
    if (price := _valuation_price_warning(payload)) is not None:
        warnings["valuation_price_warning"] = price
    if (forecast := _valuation_forecast_price_warning(payload)) is not None:
        warnings["valuation_forecast_price_warning"] = forecast
    if (scope := _valuation_scope_warning(payload)) is not None:
        warnings["valuation_scope_warning"] = scope
    financial = payload.get("financial")
    if isinstance(financial, dict):
        if (period := _reported_forecast_period_basis(financial)) is not None:
            warnings["reported_forecast_period_basis"] = period
        if (profit_basis := _reported_forecast_profit_basis(financial)) is not None:
            warnings["reported_forecast_profit_basis"] = profit_basis
        if (dividends := _reported_dividend_period_basis(financial)) is not None:
            warnings["reported_dividend_period_basis"] = dividends
        if (filing := reported_balance_filing(financial)) is not None:
            warnings["reported_balance_filing"] = filing
        if (comparison := _reported_cash_balance_comparison(payload, financial)) is not None:
            warnings["reported_cash_balance_comparison"] = comparison
        if (timing := _reported_cash_timing_comparison(payload, financial)) is not None:
            warnings["reported_cash_timing_comparison"] = timing
        if (debt_floor := _reported_debt_lower_bound_context(financial)) is not None:
            warnings["reported_debt_lower_bound_context"] = debt_floor
    return warnings


def reported_balance_filing(financial: dict[str, JsonValue]) -> dict[str, object] | None:
    """Prefer a source-proven balance date; filing clocks remain only bounds."""
    balances, book = financial.get("edinet_reported_balances"), financial.get("book_equity")
    if (
        not isinstance(balances, dict)
        or not isinstance(book, dict)
        or not (ratios := _edinet_balance_ratios(financial))
    ):
        return None
    doc_id, book_date = balances.get("source_doc_id"), book.get("measurement_date")
    if not isinstance(doc_id, str) or not doc_id or not isinstance(book_date, str):
        return None
    try:
        book_day = date.fromisoformat(book_date)
    except ValueError:
        return None

    document_type = balances.get("document_type")
    measurement = balances.get("measurement_date")
    measured = measurement.get("date") if isinstance(measurement, dict) else None
    if isinstance(measured, str):
        edinet_scope, book_scope = balances.get("consolidation_basis"), book.get("statement_basis")
        if edinet_scope == "non_consolidated":
            edinet_scope = "nonconsolidated"
        if edinet_scope not in ("consolidated", "nonconsolidated") or edinet_scope != book_scope:
            return None
        try:
            source_day = date.fromisoformat(measured)
        except ValueError:
            return None
        date_key = "edinet_balance_measurement_date"
    elif document_type == "160":
        edinet_scope, book_scope = balances.get("consolidation_basis"), book.get("statement_basis")
        if edinet_scope == "non_consolidated":
            edinet_scope = "nonconsolidated"
        submitted_at = balances.get("source_submit_datetime")
        if (
            edinet_scope not in ("consolidated", "nonconsolidated")
            or edinet_scope != book_scope
            or not isinstance(submitted_at, str)
        ):
            return None
        try:
            submitted = datetime.fromisoformat(submitted_at)
        except ValueError:
            return None
        # The filing day bounds its actual balances; it is not their measurement date.
        source_day = (
            submitted.astimezone(JST).date() if submitted.tzinfo is not None else submitted.date()
        )
        date_key = "edinet_source_submit_date"
    elif document_type in ("120", "130"):
        period = balances.get("filing_fiscal_period")
        fiscal_end = period.get("end") if isinstance(period, dict) else None
        if not isinstance(fiscal_end, str):
            return None
        try:
            source_day = date.fromisoformat(fiscal_end)
        except ValueError:
            return None
        date_key = "edinet_fiscal_year_end"
    else:
        return None

    if source_day >= book_day:
        return None
    return {
        "edinet_source_doc_id": doc_id,
        date_key: source_day.isoformat(),
        "jquants_book_measurement_date": book_day.isoformat(),
        "ratios": ratios,
    }


def _reported_lease_adjustment(
    amounts: dict[str, JsonValue],
    after_capex: float,
    *,
    after_lease_key: str = _AFTER_REPORTED_LEASE,
) -> dict[str, float | int]:
    lease = amounts.get("financing_lease_repayments_cash_effect")
    # The signed outflow is separately reported in financing CF; add it once.
    if (type(lease) is int or (type(lease) is float and isfinite(lease))) and lease <= 0:
        return {
            "financing_lease_repayments_cash_effect": lease,
            after_lease_key: after_capex + lease,
        }
    return {}


def _reported_cash_timing_sensitivity(
    amounts: dict[str, JsonValue],
    after_capex: float,
    *,
    ppe_only: bool = False,
) -> tuple[dict[str, float | int], str]:
    # Only same-filing known signed cash effects. Construction advances are
    # another named timing effect, not a replacement value for inventory.
    keys = _WC_EFFECT_KEYS
    effect_key = "reported_receivables_inventory_payables_cash_effect"
    subtotal_key = _AFTER_PPE_EXCLUDING_THREE_WC if ppe_only else _AFTER_CAPEX_EXCLUDING_THREE_WC
    note = _WC_TIMING_NOTE
    if "ocf_inventories_cash_effect" in amounts and amounts["ocf_inventories_cash_effect"] is None:
        keys = (
            "ocf_receivables_cash_effect",
            "ocf_payables_cash_effect",
            "ocf_construction_advances_cash_effect",
        )
        effect_key = "reported_receivables_payables_construction_advances_cash_effect"
        subtotal_key = (
            _AFTER_PPE_EXCLUDING_CONSTRUCTION_WC
            if ppe_only
            else _AFTER_CAPEX_EXCLUDING_CONSTRUCTION_WC
        )
        note = _CONSTRUCTION_WC_TIMING_NOTE
    effects = [amounts.get(key) for key in keys]
    if not isfinite(after_capex) or not all(
        type(value) is int or (type(value) is float and isfinite(value)) for value in effects
    ):
        return {}, ""
    combined = sum(cast(float, value) for value in effects)
    adjusted = after_capex - combined
    if not isfinite(combined) or not isfinite(adjusted):
        return {}, ""
    return {effect_key: combined, subtotal_key: adjusted}, note


def reported_cash_notes(values: dict[str, JsonValue]) -> dict[str, dict[str, object]]:
    # 中間報告の書類年度は実測期間とは限らない。同じ原表内の報告額だけで差を示す。
    flows = values.get("edinet_reported_flows")
    if not isinstance(flows, dict) or flows.get("amount_unit") != "JPY":
        return {}
    amounts = flows.get("amounts")
    if (
        not isinstance(amounts, dict)
        or not isinstance(flows.get("source_doc_id"), str)
        or not flows["source_doc_id"]
        or flows.get("period_kind") not in ("annual", "interim")
        or flows.get("consolidation_basis") not in ("consolidated", "non_consolidated")
    ):
        return {}
    ocf, ppe = amounts.get("operating_cash_flow"), amounts.get("capex_ppe_reported")
    intangible = amounts.get("capex_intangible_reported")
    period_note = (
        "中間期の報告額（直近12か月ではない）。" if flows["period_kind"] == "interim" else ""
    )
    basis = {
        "source_doc_id": flows["source_doc_id"],
        "period_kind": flows["period_kind"],
        "consolidation_basis": flows["consolidation_basis"],
        "amount_unit": "JPY",
        "operating_cash_flow": ocf,
    }
    # 財務CFに別掲の同じ原本・報告範囲の実支払額だけを併記する。
    nci = amounts.get("financing_noncontrolling_dividends_cash_effect")
    if (
        flows["consolidation_basis"] == "consolidated"
        and (type(nci) is int or (type(nci) is float and isfinite(nci)))
        and nci <= 0
    ):
        basis["financing_noncontrolling_dividends_cash_effect"] = nci
        period_note += (
            "非支配株主への配当実支払は財務CFの報告符号のまま併記する。"
            "以下の部分額には未控除で、親会社普通株主への帰属額や将来の支払額ではない。"
        )
    # A filing year is not the interim cash-flow interval. Carry the saved source
    # clock and fiscal metadata without borrowing the model/price date.
    fiscal = flows.get("filing_fiscal_period")
    if isinstance(fiscal, dict) and (fiscal.get("start") or fiscal.get("end")):
        basis["filing_fiscal_period"] = fiscal
    balances = values.get("edinet_reported_balances")
    if isinstance(balances, dict) and balances.get("source_doc_id") == flows["source_doc_id"]:
        submitted = balances.get("source_submit_datetime")
        if isinstance(submitted, str) and submitted:
            basis["source_submit_datetime"] = submitted
    failures = values.get("edinet_failure_reasons")
    if (
        values.get("edinet_source_doc_id") == flows["source_doc_id"]
        and isinstance(failures, str)
        and ENTITY_SCALE_MISMATCH in failures.split(",")
    ):
        # The scale check rejects mixing these amounts with the current snapshot,
        # not the same-filing arithmetic itself. Keep the historical evidence.
        period_note += (
            "短信との総資産規模の照合不成立で現行財務の倍率に不採用。原本の報告額として読む。"
        )
    # The saved same-filing aggregate is the owner of total acquisition and
    # its cash difference. A rejected/absent total cannot be rebuilt from parts.
    capex, after_capex = amounts.get("capex"), amounts.get("free_cash_flow")
    aggregate_valid = (
        {"capex_ppe_reported", "capex_intangible_reported"} <= amounts.keys()
        and values.get("edinet_source_doc_id") == flows["source_doc_id"]
        and values.get("edinet_capex_source") == "purchase_of_fixed_assets"
        and all(
            type(value) is int or (type(value) is float and isfinite(value))
            for value in (ocf, capex, after_capex)
        )
        and cast(float, capex) >= 0
        and after_capex == cast(float, ocf) - cast(float, capex)
    )
    nci_cash: dict[str, float] = {}
    if (
        aggregate_valid
        and "financing_noncontrolling_dividends_cash_effect" in basis
        and cast(float, nci) < 0
    ):
        after_nci = cast(float, after_capex) + cast(float, nci)
        if isfinite(after_nci):
            nci_cash[_AFTER_CAPEX_AND_NCI] = after_nci
            period_note = period_note.replace(
                "以下の部分額には未控除", "設備・リース返済控除後の額には未控除"
            ) + (
                "設備控除後の額から非支配株主への配当実支払も控除した別の部分額を示す。"
                "この額にはリース・借入金・社債の元本返済を含めない。"
            )
    components_explain_total = aggregate_valid and (
        (type(ppe) is int or (type(ppe) is float and isfinite(ppe)))
        and (type(intangible) is int or (type(intangible) is float and isfinite(intangible)))
        and ppe >= 0
        and intangible >= 0
        and capex == ppe + intangible
    )
    if aggregate_valid and not components_explain_total:
        lease = _reported_lease_adjustment(amounts, cast(float, after_capex))
        timing, timing_note = _reported_cash_timing_sensitivity(amounts, cast(float, after_capex))
        scope = (
            "取得の内訳は示さず、財務CFに別掲のリース返済後の額も示す。"
            "借入金・社債の元本は含めない。"
            if lease
            else "取得の内訳、リース・借入返済を示すものではない。"
        )
        if ppe is not None or intangible is not None:
            scope = "個別の取得科目から採用合計は説明せず、採用額を使う。" + scope
        return {
            "reported_cash_after_capex": {
                **basis,
                "capex_ppe_and_intangible_reported": capex,
                _AFTER_PPE_AND_INTANGIBLE: after_capex,
                **lease,
                **nci_cash,
                **timing,
                "interpretation": (
                    f"{period_note}営業CFから同じ原本に基づく有形・無形固定資産の取得合計を控除。"
                    f"{scope}"
                    "維持投資額の推定・年率換算・FCF・分配余力ではない。" + timing_note
                ),
            },
        }
    if (
        ppe is None
        and {"capex_ppe_reported", "capex", "free_cash_flow"} <= amounts.keys()
        and amounts["capex"] is None
        and amounts["free_cash_flow"] is None
        and values.get("edinet_source_doc_id") == flows["source_doc_id"]
        and all(
            type(value) is int or (type(value) is float and isfinite(value))
            for value in (ocf, intangible)
        )
        and cast(float, intangible) >= 0
    ):
        # A reported intangible acquisition is observable even when PPE is unknown.
        # Do not make it the combined acquisition amount or a complete free cash flow.
        after_intangible = cast(float, ocf) - cast(float, intangible)
        lease = _reported_lease_adjustment(
            amounts, after_intangible, after_lease_key=_AFTER_INTANGIBLE_REPORTED_LEASE
        )
        scope = (
            "財務CFに別掲のリース返済も控除した部分額を示す。借入金・社債の元本は含めない。"
            if lease
            else "リース・借入金・社債の返済は未控除。"
        )
        return {
            "reported_cash_after_intangible": {
                **basis,
                "capex_intangible_reported": intangible,
                _AFTER_INTANGIBLE: after_intangible,
                **lease,
                "interpretation": (
                    f"{period_note}営業CFから同じ原本の無形固定資産の報告取得額だけを控除した部分額。"
                    f"有形固定資産の取得単独額は未確定。別掲・合算の取得支出も未控除。{scope}"
                    "維持投資額の推定・年率換算・FCF・分配余力ではない。"
                ),
            }
        }
    if (
        not isinstance(ocf, (int, float))
        or isinstance(ocf, bool)
        or not isinstance(ppe, (int, float))
        or isinstance(ppe, bool)
        or ppe < 0
    ):
        return {}
    result: dict[str, object] = {
        **basis,
        "capex_ppe_reported": ppe,
        "operating_cash_flow_after_ppe": ocf - ppe,
        "interpretation": (
            f"{period_note}営業CFから、原本で採用した有形固定資産の取得科目だけを差し引いた額。"
            "別掲の取得支出は加味していない。年率換算・FCF・分配余力ではない。"
        ),
    }
    # The three amounts come from the same selected filing, in reported JPY.
    # Unlike a separately reported zero, a missing/invalid component completes nothing.
    if (
        isinstance(intangible, (int, float))
        and not isinstance(intangible, bool)
        and (isinstance(intangible, int) or isfinite(intangible))
        and intangible >= 0
    ):
        result["capex_intangible_reported"] = intangible
        if not components_explain_total:
            result["interpretation"] = (
                cast(str, result["interpretation"])
                + "無形の個別報告額も併記するが、採用合計との一致は確認できないため"
                "合算控除後は示さない。"
            )
            return {"reported_cash_after_ppe": result}
        # Use the existing aggregate's adopted difference, not a second calculation.
        after_capex = cast(float, after_capex)
        measures = "有形のみの差と、開示された有形・無形取得控除後の営業CF"
        excluded = "リース・借入金・社債の返済は未控除。"
        lease = _reported_lease_adjustment(amounts, after_capex)
        timing, timing_note = _reported_cash_timing_sensitivity(amounts, after_capex)
        if lease:
            measures += "と、財務CFに別掲のリース返済後の額"
            excluded = "借入金・社債の元本は含めない。"
        result.update(lease)
        result.update(nci_cash)
        result.update(timing)
        result.update(
            {
                _AFTER_PPE_AND_INTANGIBLE: after_capex,
                "interpretation": (
                    f"{period_note}{measures}を同じ原本から示す。{excluded}"
                    "維持投資額の推定・年率換算・FCF・分配余力ではない。" + timing_note
                ),
            }
        )
    elif "capex_intangible_reported" in amounts and intangible is None:
        # A known financing cash outflow can refine this partial subtotal without
        # treating the missing intangible acquisition as a reported zero.
        lease = _reported_lease_adjustment(
            amounts, ocf - ppe, after_lease_key=_AFTER_PPE_REPORTED_LEASE
        )
        after_lease = lease.get(_AFTER_PPE_REPORTED_LEASE)
        if type(after_lease) is int or (type(after_lease) is float and isfinite(after_lease)):
            result.update(lease)
            result["interpretation"] = (
                f"{period_note}有形固定資産の取得を控除した額と、財務CFに別掲のリース返済も"
                "控除した部分額を同じ原本から示す。無形固定資産の取得額は不明で未控除。"
                "借入金・社債の元本は含めない。"
                "維持投資額の推定・年率換算・FCF・分配余力ではない。"
            )
        # The timing difference is still observable on the PPE-only subtotal.
        # Keep missing intangible acquisition and any reported lease separate.
        timing, timing_note = _reported_cash_timing_sensitivity(amounts, ocf - ppe, ppe_only=True)
        if timing:
            result.update(timing)
            result["interpretation"] = (
                cast(str, result["interpretation"])
                + ("無形固定資産の取得額は不明で未控除。" if not lease else "")
                + timing_note
            )
    return {"reported_cash_after_ppe": result}


def _reported_cash_flow_notes(
    scope: GenerationMetadata,
    model: GeneratedModel,
    values: dict[str, JsonValue],
    *,
    issuer_market_context: GeneratedModel | None = None,
) -> dict[str, object]:
    """報告CFの差分と業態に応じた意味を、個社照会・選抜詳細で同じように示す。"""
    cash_ratios = [k for k in ("fcf_yield", "ocf_yield", "pcfr") if values.get(k) is not None]
    cash_notes = reported_cash_notes(values)
    notes: dict[str, object] = dict(cash_notes)
    if cash_ratios or cash_notes:
        # 個社の業種で確認し、市場共通の観測で代用しない。
        issuer = (
            scope.result("market_context", model.subject)
            if isinstance(scope, ModelInputSlice)
            else issuer_market_context
        )
        limit = cash_flow_limit(
            issuer.payload if issuer is not None else None,
            ticker=model.subject,
            known_on=scope.evaluation_time.astimezone(JST).date(),
        )
        if limit is not None:
            warning = {**limit.explanation(), "affected_ratios": cash_ratios}
            if cash_notes:
                warning["affected_amounts"] = [
                    key
                    for key in (
                        "operating_cash_flow_after_ppe",
                        _AFTER_PPE_REPORTED_LEASE,
                        _AFTER_INTANGIBLE,
                        _AFTER_INTANGIBLE_REPORTED_LEASE,
                        _AFTER_PPE_AND_INTANGIBLE,
                        _AFTER_REPORTED_LEASE,
                        _AFTER_CAPEX_AND_NCI,
                        _AFTER_CAPEX_EXCLUDING_THREE_WC,
                        _AFTER_PPE_EXCLUDING_THREE_WC,
                        _AFTER_CAPEX_EXCLUDING_CONSTRUCTION_WC,
                        _AFTER_PPE_EXCLUDING_CONSTRUCTION_WC,
                    )
                    if any(key in note for note in cash_notes.values())
                ]
            notes["cash_flow_warning"] = warning
    return notes


def _issuer_financial_reliability_role(
    issuer: GeneratedModel | None, *, subject: str
) -> dict[str, object] | None:
    if issuer is None or issuer.model_id != "market_context" or issuer.subject != subject:
        return None
    interpretations = {
        "special_caution_designation": (
            "特別注意銘柄の保存一覧を根拠に、当該開示の対象範囲・訂正・監査等を原典で確認する。"
            "廃止・全数値の虚偽・売買の判断を示すものではない。"
        ),
        "filing_deadline_extensions": (
            "取引所の保存一覧で当該報告書の提出期限延長を確認した。延長期限は提出実績ではなく、"
            "最新決算・訂正・監査の状況を原典で確認する。数値の虚偽・売買の判断を示すものではない。"
        ),
    }
    fields = [key for key in interpretations if key in issuer.payload]
    if not fields:
        return None
    return {
        "subject": subject,
        "model_id": issuer.model_id,
        "payload_fields": fields,
        "interpretation": "".join(interpretations[key] for key in fields),
    }


def market_context_evidence_roles(
    scope: GenerationMetadata,
    *,
    subject: str,
    models: Sequence[GeneratedModel],
    shared_read: bool,
) -> dict[str, object]:
    """L2の同名modelでも、L3の観点と出典の役割は異なる。観測本文は変えない。"""
    observations = [model for model in models if model.model_id == "market_context"]
    issuer = next((model for model in observations if model.subject == subject), None)
    shared = [
        {"subject": model.subject, "scope": definition.scope, "model_id": model.model_id}
        for model in observations
        if (definition := scope.subject_plan.get(model.subject)) is not None
        and definition.scope in ("market", "sector")
    ]
    if issuer is None and not shared:
        return {}
    roles: dict[str, object] = {
        "shared_context_read": "stock_and_shared" if shared_read else "stock_only",
        "shared_observations": shared,
        "interpretation": (
            "個社の価格・相対値・売買代金はテクニカル/執行の観測で、単独では市場環境の強弱や事業価値を示さない。"
            "共有市場・業種の観測は、個社の需要・費用・資金調達・要求収益率に届く経路を確かめてから市場環境に使う。"
        ),
    }
    if issuer is not None:
        price_fields = [
            key for key in ("price", "relative", "price_path_relative") if key in issuer.payload
        ]
        if price_fields:
            roles["issuer_price_observation"] = {
                "subject": subject,
                "model_id": issuer.model_id,
                "payload_fields": price_fields,
                "perspective": "technical_analysis",
            }
        if reliability := _issuer_financial_reliability_role(issuer, subject=subject):
            roles["issuer_financial_reliability_observation"] = reliability
        event_fields = [
            key
            for key in ("nonpublic_event", "listing_exit_designation", "listed_successor_plan")
            if key in issuer.payload
        ]
        if event_fields:
            roles["issuer_event_observation"] = {
                "subject": subject,
                "model_id": issuer.model_id,
                "payload_fields": event_fields,
                "interpretation": (
                    "個社の権利・成立条件を別に評価し、マクロや価格時系列の観測と混同しない。"
                ),
            }
    return {"market_context_evidence_roles": roles}


def reported_jp_financial_notes(
    scope: GenerationMetadata,
    model: GeneratedModel,
    *,
    issuer_market_context: GeneratedModel | None = None,
) -> dict[str, object]:
    """Common interpretation for named JP financial research, without duplicating raw facts."""
    notes = valuation_warnings(model.payload)
    if reliability := _issuer_financial_reliability_role(
        issuer_market_context, subject=model.subject
    ):
        notes["issuer_financial_reliability_observation"] = reliability
    values = model.payload.get("financial")
    if isinstance(values, dict):
        notes.update(
            _reported_cash_flow_notes(
                scope, model, values, issuer_market_context=issuer_market_context
            )
        )
    return notes


def evidence_notes(
    scope: GenerationMetadata,
    model: GeneratedModel | None,
    *,
    issuer_market_context: GeneratedModel | None = None,
) -> dict[str, object]:
    """原数値を保ち、比較上の注意や調査での役割を添える。"""
    if model is None:
        return {}
    if model.model_id == "market_context":
        return market_context_evidence_roles(
            scope, subject=model.subject, models=(model,), shared_read=False
        )
    if model.model_id != "company_financials":
        return {}
    if scope.market == "US":
        from baibai_engine.investment_judgment.workflow.us_issuer_evidence import (
            reported_issuer_cash_notes,
        )

        return reported_issuer_cash_notes(model.payload)
    warnings = reported_jp_financial_notes(
        scope, model, issuer_market_context=issuer_market_context
    )
    # Selected-model evidence retains its inline market fact. Full and named
    # selection-detail views carry the original market model separately.
    if isinstance(reliability := warnings.get("issuer_financial_reliability_observation"), dict):
        assert issuer_market_context is not None
        fields = reliability["payload_fields"]
        assert isinstance(fields, list)
        reliability["observation"] = (
            issuer_market_context.payload[fields[0]]
            if len(fields) == 1
            else {field: issuer_market_context.payload[field] for field in fields}
        )
    values = model.payload.get("financial")
    if not isinstance(values, dict):
        return warnings
    if (basis := annual_flow_basis(values)) is not None:
        ratios = [k for k in ("fcf_yield", "ev_ebitda") if values.get(k) is not None]
        if ratios:
            warnings["reported_annual_basis"] = {
                **basis,
                "affected_ratios": ratios,
                "interpretation": "通期の開示に基づくFCF・EBITDA。exact は最新のTTMを保証しない。",
            }
    return warnings


def _project_market_context(
    source: dict[str, JsonValue], *, generation_id: str, subject: str
) -> dict[str, JsonValue]:
    """Keep the original reading and reference the exact current generated model."""
    payload = deepcopy(source)
    reading = payload.get("reading")
    if (
        isinstance(reading, dict)
        and isinstance(reading.get("read_semantics_inheritance"), str)
        and reading["read_semantics_inheritance"]
        and isinstance(reading.get("series"), list)
        and reading["series"]
    ):
        payload["generation_model_ref"] = {
            "generation_id": generation_id,
            "subject": subject,
            "model_id": "market_context",
        }
    return payload


def _analysis_source(saved: ModelInputSlice) -> dict[str, JsonValue]:
    """表示省略を入力欠測と混同しないよう、固定した完全入力への参照を残す。"""
    source = saved.model_dump(mode="json", exclude={"models", "inputs"})
    inputs = {}
    for name, identity in saved.inputs.items():
        entry = identity.model_dump(mode="json", exclude={"descriptor"})
        if identity.kind == "native_l1":
            descriptor = identity.descriptor
            entry["summary"] = deepcopy(
                descriptor.get("summary", {"status": "not_recorded"})
                if descriptor
                else {"status": "not_recorded"}
            )
            segment = name.replace("~", "~0").replace("/", "~1")
            entry["generation_input_ref"] = {
                "generation_id": saved.generation_id,
                "json_pointer": f"/inputs/{segment}/descriptor",
            }
        inputs[name] = entry
    source["inputs"] = inputs
    return source


def _label_financial_ratios(
    values: dict[str, JsonValue], limit: CashFlowLimit | None, *, detail: bool
) -> bool:
    """原本への参照が必要なときは True を返す。"""
    has_fcf = values.get("fcf_yield") is not None
    basis = annual_flow_basis(values) if detail or has_fcf else None
    needs_ref = False
    # 業種によってCFの表示先が変わる前に、通期の数値と連結範囲を合わせる。
    if has_fcf and basis is not None:
        annual = {
            "value": values.pop("fcf_yield"),
            "filing_fiscal_period": basis["filing_fiscal_period"],
            "reported_period_quality": values.pop("ttm_quality_fcf_yield", None),
        }
        if detail and "consolidation_basis" in basis:
            annual["consolidation_basis"] = basis["consolidation_basis"]
        values["reported_annual_fcf_yield"] = annual
        needs_ref = detail
    if limit is not None:
        label_reported_cash(values, limit, GENERATED_CASH_FLOW_RATIOS)
        needs_ref |= "reported_cash_flow_basis" in values
    if detail and basis is not None and values.get("ev_ebitda") is not None:
        # 書類の年度は分母のEBITDAにだけ掛かり、EVの時点ではない。
        values["ev_ebitda_denominator"] = {
            **basis,
            "reported_period_quality": values.pop("ttm_quality_ev_ebitda", None),
        }
        return True
    return needs_ref


def project_generated_inputs(
    saved: ModelInputSlice,
    *,
    detail_targets: Set[str] = frozenset(),
) -> dict[str, JsonValue]:
    """モデル固有の意味を維持し、未生成と生成内の欠測を区別して提示する。"""
    from baibai_engine.machine_analysis.models.company_growth.models import CompanyGrowth
    from baibai_engine.machine_analysis.models.external_assessment.models import ExternalAssessment

    securities: dict[str, object] = {}
    shared_subjects: dict[str, object] = {}
    plan = saved.subject_plan
    # 保存済みの銘柄別モデルを一度集め、参照にはその固定モデルIDを使う。
    by_subject: dict[str, list[GeneratedModel]] = {}
    for model in saved.models:
        by_subject.setdefault(model.subject, []).append(model)
    for ticker in saved.subjects:
        definition = plan.get(ticker)
        scope = "stock" if definition is None else definition.scope
        models: dict[str, JsonValue] = {}
        revisions: dict[str, str] = {}
        available: set[str] = set()
        for model in by_subject.get(ticker, ()):
            available.add(model.model_id)
            payload: dict[str, JsonValue]
            if scope == "stock" and model.model_id == "company_growth":
                # 銘柄調査は保存済みの成長モデルを読む。型を確かめても原文は再シリアライズしない。
                CompanyGrowth.model_validate(model.payload)
                payload = deepcopy(model.payload)
            elif model.model_id == "market_context":
                payload = _project_market_context(
                    model.payload, generation_id=saved.generation_id, subject=model.subject
                )
            elif scope == "stock" and model.model_id == "external_assessment":
                ExternalAssessment.model_validate(model.payload)
                payload = deepcopy(model.payload)
            else:
                payload = deepcopy(model.payload)
            models[model.model_id] = payload
            revisions[model.model_id] = model.calculation_revision
        expected = () if definition is None else definition.model_ids
        row: dict[str, object] = {
            "calculation_revisions": revisions,
            "not_generated": [name for name in expected if name not in available],
        }
        if scope == "stock" and "company_financials" in available:
            limit = cash_flow_limit(
                models.get("market_context"),
                ticker=ticker,
                known_on=saved.evaluation_time.astimezone(JST).date(),
            )
            financial = models.get("company_financials")
            values = financial.get("financial") if isinstance(financial, dict) else None
            if isinstance(financial, dict) and isinstance(values, dict):
                detail = saved.market == "JP" and ticker in detail_targets
                if _label_financial_ratios(values, limit, detail=detail):
                    financial["generation_model_ref"] = {
                        "generation_id": saved.generation_id,
                        "subject": ticker,
                        "model_id": "company_financials",
                    }
        row["generation_scope_status"] = (
            "outside_generation_scope" if definition is None else "planned"
        )
        row["models"] = models
        row["related_subjects"] = [] if definition is None else list(definition.related_subjects)
        if scope == "stock":
            securities[ticker] = row
        else:
            shared_subjects[ticker] = {"scope": scope, **row}
    return cast(
        dict[str, JsonValue],
        {
            "analysis_source": _analysis_source(saved),
            "securities": securities,
            "shared_subjects": shared_subjects,
        },
    )
