"""財務snapshotの生成本体。対象銘柄・母集団・設定読込はcallerが所有する。"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict
from datetime import date
from math import isclose
from typing import Literal

from baibai_engine.machine_analysis.models.company_financials.metrics.capital import (
    ENTITY_SCALE_MISMATCH,
    _book_period_shares,
    _can_use_reported_equity,
    _capital_action_units,
    _edinet_passes_entity_scale_check,
    _normalize_summaries_with_status,
    _period_capital_basis,
    _resolve_capital_basis,
    stock_exchange_boundaries,
)
from baibai_engine.machine_analysis.models.company_financials.metrics.cash_currency import (
    CashCurrencyBasis,
    select_cash_currency_basis,
)
from baibai_engine.machine_analysis.models.company_financials.metrics.dividends import (
    _reported_dividend,
)
from baibai_engine.machine_analysis.models.company_financials.metrics.models import (
    FinancialSnapshot,
    TTMRules,
)
from baibai_engine.machine_analysis.models.company_financials.metrics.periods import (
    _latest_actual_row,
    _latest_complete_row,
    _latest_non_null_row,
    _latest_period_operating_profit,
    _latest_summary,
    _prior_year_summary,
    _reported_ttm,
    _ReportedTTM,
    _ttm_value,
)
from baibai_engine.machine_analysis.models.company_financials.metrics.ratios import (
    _safe_positive_ratio,
    _safe_ratio,
    _yoy_ratio,
)
from baibai_engine.machine_analysis.observations.financials.capital_action_pdf import (
    CompletedCapitalAction,
    CompletedOrdinaryTreasuryPurchase,
    EdinetCompletedTreasuryDisposalAction,
)
from baibai_engine.machine_analysis.observations.financials.edinet_models import (
    EdinetCompletedOrdinaryIssueTotalReport,
    EdinetCompletedOrdinaryPairReport,
    EdinetMetricRecord,
    EdinetPaidPairCorrectionBarrier,
)
from baibai_engine.machine_analysis.observations.financials.financial_documents import (
    FinancialDocumentsAt,
    accounting_period_identity,
    accounting_standard,
    forecast_source_trace,
    latest_forecast_source,
    latest_reporting_basis_matches,
    reporting_basis_rows,
    statement_basis,
)
from baibai_engine.machine_analysis.observations.financials.financial_periods import (
    is_annual_period,
)
from baibai_engine.machine_analysis.observations.financials.jquants_models import (
    JQuantsFinancialSummary,
)
from baibai_engine.machine_analysis.observations.financials.metric_quality import (
    TTMQuality,
)
from baibai_engine.machine_analysis.observations.financials.pdf_selection import (
    PdfFinancialSelection,
)
from baibai_engine.machine_analysis.observations.prices.price_basis import share_unit_factor
from baibai_engine.machine_analysis.observations.prices.price_models import (
    JQuantsAdjustmentFactorEvent,
    JQuantsDailyBar,
)

VALUATION_CALCULATION_REVISION = "continuous-annual-input-v70-reported-scope-price-basis"


def _reported_source(
    row: JQuantsFinancialSummary | None, field: Literal["cfo", "cash_eq"]
) -> dict[str, str | None] | None:
    if row is None or getattr(row, field) is None:
        return None
    return {
        "period_type": row.fiscal_period,
        "period_start": row.period_start.isoformat() if row.period_start else None,
        "period_end": row.period_end.isoformat() if row.period_end else None,
        "statement_basis": statement_basis(row),
        "accounting_standard": accounting_standard(row),
        "disclosure_number": row.disclosure_number,
        "disclosed_at": row.disclosed_at.isoformat(),
        "disclosed_time": row.disclosed_time,
        "document_type": row.document_type,
    }


def _unconfirmed_cash_currency(
    basis: CashCurrencyBasis | None,
    cfo: JQuantsFinancialSummary | None,
    cash: JQuantsFinancialSummary | None,
    ttm: _ReportedTTM,
) -> tuple[bool, bool, bool, dict[str, object] | None]:
    empty = (False, False, False, None)
    if basis is None:
        return empty
    edinet, contrast = basis.record, basis.contrast
    start, end = edinet.source_period_start, edinet.source_period_end
    blocked_cfo = basis.not_proven_yen(cfo)
    blocked_cash = basis.not_proven_yen(cash, "cash_eq")
    blocked_ttm = any(basis.not_proven_yen(row) for row in ttm.components)
    if not (blocked_cfo or blocked_cash or blocked_ttm):
        return empty

    def observed(
        row: JQuantsFinancialSummary, field: Literal["cfo", "cash_eq"]
    ) -> dict[str, object]:
        # Other periods' currencies cannot be read off the amount or the issuer.
        unit = basis.known_unit(row, field)
        return {
            "source": _reported_source(row, field),
            "raw_amount": getattr(row, field),
            "edinet_matched_unit": unit,
        }

    values: dict[str, object] = {}
    if blocked_cfo and cfo is not None:
        values["cfo"] = observed(cfo, "cfo")
    if blocked_cash and cash is not None:
        values["cash_eq"] = observed(cash, "cash_eq")
    if blocked_ttm:
        values["ocf_ttm_operands"] = [
            {**observed(row, "cfo"), "coefficient": -1 if i == 2 else 1}
            for i, row in enumerate(ttm.components)
        ]
    return (
        blocked_cfo,
        blocked_cash,
        blocked_ttm,
        {
            "reason": "reported_cash_currency_unconfirmed_yen_basis",
            "edinet_source_doc_id": edinet.source_doc_id,
            "edinet_source_submit_datetime": edinet.source_submit_datetime,
            "source_fiscal_period": {"start": start, "end": end},
            "statement_basis": "consolidated",
            "accounting_standard": "IFRS",
            "reported_currency_contrast": asdict(contrast),
            "interim_witness": {
                "source": _reported_source(basis.interim, "cfo"),
                "matched_unit": basis.interim_unit,
            }
            if basis.interim_unit is not None
            else None,
            "prior_fy_witness": {
                "source": _reported_source(basis.prior, "cfo"),
                "matched_unit": basis.prior_unit,
            }
            if basis.prior_unit is not None
            else None,
            "raw_observations": values,
        },
    )


def _book_source(
    row: JQuantsFinancialSummary,
    *,
    method: Literal["assets_times_equity_ratio", "bps_times_reported_period_shares"],
    operands: dict[str, object],
) -> dict[str, object]:
    return {
        "method": method,
        "measurement_date": row.period_end,
        "statement_basis": statement_basis(row),
        "accounting_standard": accounting_standard(row),
        "disclosure_number": row.disclosure_number,
        "disclosed_at": row.disclosed_at,
        "disclosed_time": row.disclosed_time,
        "document_type": row.document_type,
        "operands": operands,
    }


def _forecast_eps_on_price_basis(
    forecast: JQuantsFinancialSummary | None,
    adjustment_events: Sequence[JQuantsAdjustmentFactorEvent | JQuantsDailyBar],
    as_of: date,
) -> tuple[float | None, str | None]:
    if forecast is None or forecast.forecast_eps_split_basis is None:
        return (forecast.forecast_eps if forecast else None), None
    if forecast.forecast_eps is None:
        return None, "unresolved_split_basis"
    note = forecast.forecast_eps_split_basis
    # Prices are rebased through as_of, even when the last traded close is earlier.
    # The legal effective date is not an ex-rights trading session.
    changes = [
        (event.traded_at, factor)
        for event in adjustment_events
        if forecast.disclosed_at < event.traded_at <= as_of
        and (factor := share_unit_factor(event)) != 1.0
    ]
    if not changes and as_of < note.effective_on:
        return note.before_eps_yen, "issuer_before_split_unit"
    # A matching quoted share unit is not proof that this named legal action occurred.
    if len(changes) == 1:
        day, factor = changes[0]
        if (
            day <= note.effective_on
            and factor is not None
            and isclose(factor, note.before_units / note.after_units)
        ):
            return note.after_eps_yen, "issuer_after_split_unit"
    return None, "unresolved_split_basis"


def build_financial_snapshot(
    latest_price: float | None,
    summaries: Sequence[JQuantsFinancialSummary] | FinancialDocumentsAt,
    edinet: EdinetMetricRecord | None,
    ttm_rules: TTMRules,
    *,
    adjustment_events: Sequence[JQuantsAdjustmentFactorEvent | JQuantsDailyBar],
    asof_date: date,
    pdf_selection: PdfFinancialSelection | None = None,
    capital_actions: Sequence[CompletedCapitalAction] = (),
    cash_currency_basis: CashCurrencyBasis | None = None,
) -> FinancialSnapshot:
    if any(action.after_as_of(asof_date) for action in capital_actions):
        raise ValueError("capital action is after the model as-of date")
    projected = FinancialDocumentsAt.rows_for(summaries, asof_date)
    cash_currency_basis = cash_currency_basis or select_cash_currency_basis(projected, edinet)
    normalization = _normalize_summaries_with_status(
        projected,
        adjustment_events,
        asof_date,
    )
    summaries = normalization.summaries
    exchange_on, scope_on, _scope_reason = stock_exchange_boundaries(capital_actions, summaries)
    profit_boundary = max((d for d in (exchange_on, scope_on) if d is not None), default=None)

    def flow_after(field: str, boundary: date | None, *, pdf: bool = False) -> bool:
        if boundary is None:
            return True
        if (
            pdf
            and pdf_selection is not None
            and (pdf_selection.current is not None or pdf_selection.blocks_summary_ttm_fallback)
        ):
            current = pdf_selection.current
            return (
                current is not None
                and pdf_selection.status == "available"
                and current.current_start is not None
                and current.current_start >= boundary
                and (
                    pdf_selection.annual is None
                    or (
                        pdf_selection.annual.current_start is not None
                        and pdf_selection.annual.current_start >= boundary
                        and current.comparative_start is not None
                        and current.comparative_start >= boundary
                    )
                )
            )
        components = _reported_ttm(summaries, field, ttm_rules).components
        return bool(components) and all(
            row.period_start is not None and row.period_start >= boundary for row in components
        )

    historical_capital = normalization.historical_capital_rows()
    capital_basis_barrier = normalization.capital_basis_barrier
    latest_disclosure = _latest_summary(summaries)
    forecast = latest_forecast_source(summaries)
    forecast_eps, eps_price_basis = _forecast_eps_on_price_basis(
        forecast, adjustment_events, asof_date
    )
    forecast_profit = forecast.forecast_profit if forecast is not None else None
    forecast_ordinary_profit = forecast.forecast_ordinary_profit if forecast is not None else None
    forecasts = (forecast_profit, forecast_ordinary_profit)
    forecast_full_year_loss_flag = (
        True
        if any(value is not None and value < 0 for value in forecasts)
        else False
        if all(value is not None for value in forecasts)
        else None
    )
    forecast_ranges: dict[str, object] | None = None
    if forecast is not None and forecast.forecast_status == "range":
        bounds = {name: (low, high) for name, low, high in forecast.forecast_bounds}
        forecast_ranges = {
            name + ("_yen_reported" if name == "eps" else "_yen"): (
                [low, high] if name == "eps" else [low * 1_000_000, high * 1_000_000]
            )
            for name, (low, high) in bounds.items()
        }
        # 幅の端点はissuer表示の株式単位。期内の株式換算が必要なら比率の比較だけを保留する。
        eps_bounds = bounds.get("eps")
        period_start = forecast.forecast_period_start
        if (
            latest_price is not None
            and latest_price > 0
            and eps_bounds is not None
            and eps_bounds[0] > 0
            and period_start is not None
            and not capital_basis_barrier
            and not any(
                period_start <= event.traded_at <= asof_date and share_unit_factor(event) != 1.0
                for event in adjustment_events
            )
            and not any(
                period_start <= action.effective_date <= asof_date for action in capital_actions
            )
        ):
            forecast_ranges["per_forward"] = [
                latest_price / eps_bounds[1],
                latest_price / eps_bounds[0],
            ]
        else:
            forecast_ranges["per_forward"] = None
        profit_ranges = [bounds.get(name) for name in ("profit", "ordinary_profit")]
        forecast_full_year_loss_flag = (
            True
            if any(value is not None and value[1] < 0 for value in profit_ranges)
            else False
            if all(value is not None and value[0] >= 0 for value in profit_ranges)
            else None
        )
    # 期中累計は円額でTTM合成する。株数の異なるEPSは足せない。
    sales_row = _latest_actual_row(summaries, field_names=("sales",))
    cfo_row = _latest_actual_row(summaries, field_names=("cfo",))
    # 予想通知や遅れて届いた旧期の訂正は、当期BSの繰越基準を進めない。
    latest_actual = _latest_actual_row(reporting_basis_rows(summaries))

    def older_opposite_scope(basis: str | None, day: date | None) -> bool:
        # A strictly newer, unambiguous reported basis can disqualify an old
        # amount as a current price ratio, without erasing the old observation.
        if (
            latest_actual is None
            or latest_actual.period_end is None
            or day is None
            or not day < latest_actual.period_end <= latest_actual.disclosed_at
            or {statement_basis(latest_actual), basis} != {"consolidated", "nonconsolidated"}
        ):
            return False
        period = accounting_period_identity(latest_actual)
        return latest_reporting_basis_matches(
            [row for row in summaries if accounting_period_identity(row) == period],
            latest_actual,
        )

    # 欠測項目ごとに繰越元が異なる。値・経過日数・出典は必ず同じ行から取る。
    cash_eq_row = _latest_non_null_row(summaries, "cash_eq")
    assets_row = _latest_non_null_row(summaries, "total_assets")
    ratio_row = _latest_non_null_row(summaries, "equity_to_asset_ratio")
    bps_row = _latest_non_null_row(summaries, "bps")
    cash_eq = cash_eq_row.cash_eq if cash_eq_row else None
    total_assets = assets_row.total_assets if assets_row else None
    carried_lags = {
        name: max(0, (latest_actual.disclosed_at - row.disclosed_at).days)
        for name, row in (
            ("bps", bps_row),
            ("cash_eq", cash_eq_row),
            ("total_assets", assets_row),
            ("equity_to_asset_ratio", ratio_row),
        )
        if latest_actual is not None and row is not None
    }
    bs_carry_forward_fields = ",".join(
        sorted(name for name, lag in carried_lags.items() if lag > 0)
    )
    bs_carry_forward_lag_days = max(carried_lags.values(), default=None)
    reported_dividend = _reported_dividend(summaries, adjustment_events, asof_date)
    dividend_forecast = latest_forecast_source(summaries, dividend=True)
    per_forward = (
        latest_price / forecast_eps
        if latest_price is not None and forecast_eps is not None and forecast_eps > 0
        else None
    )
    action_units = _capital_action_units(capital_actions, adjustment_events, asof_date)
    capital_basis = _resolve_capital_basis(
        summaries,
        capital_basis_barrier=capital_basis_barrier,
        capital_actions=action_units,
        edinet=edinet,
        adjustment_events=adjustment_events,
        as_of=asof_date,
    )
    if forecast is not None and (
        any(action.effective_date > forecast.disclosed_at for action in capital_actions)
        or (
            exchange_on is not None
            and (
                forecast.forecast_period_start is None
                or forecast.forecast_period_start < exchange_on
            )
        )
    ):
        # Later complete capital establishes today's share count, not the
        # basis of a pre-event forecast. Keep its amounts and source, not EPS.
        forecast_eps = None
        per_forward = None
    earnings_source = forecast_source_trace(forecast)
    purchase_after_forecast = forecast is not None and any(
        isinstance(action, CompletedOrdinaryTreasuryPurchase)
        and action.effective_date > forecast.disclosed_at
        for action in capital_actions
    )
    disposal_after_forecast = forecast is not None and any(
        isinstance(action, EdinetCompletedTreasuryDisposalAction)
        and action.effective_date > forecast.disclosed_at
        for action in capital_actions
    )
    paid_reports_after_forecast = tuple(
        action
        for action in capital_actions
        if forecast is not None
        and isinstance(
            action,
            (
                EdinetCompletedOrdinaryPairReport,
                EdinetCompletedOrdinaryIssueTotalReport,
                EdinetPaidPairCorrectionBarrier,
            ),
        )
        and (
            action.effective_date >= forecast.disclosed_at
            or capital_basis.shares_ex_treasury is None
        )
    )
    if paid_reports_after_forecast:
        forecast_eps = per_forward = None
        if forecast_ranges is not None:
            forecast_ranges["per_forward"] = None
    if (
        (
            exchange_on is not None
            or purchase_after_forecast
            or disposal_after_forecast
            or paid_reports_after_forecast
        )
        and forecast is not None
        and forecast.forecast_eps is not None
        and forecast_eps is None
        and earnings_source is not None
    ):
        # Keep the issuer-reported EPS; it is not a verified comparable current
        # price-basis EPS even when a post-event forecast was already published.
        earnings_source["reported_eps_yen"] = str(forecast.forecast_eps)
        earnings_source["eps_price_basis"] = (
            "post_exchange_basis_unconfirmed"
            if exchange_on is not None
            else "post_ordinary_issue_total_basis_unconfirmed"
            if any(
                isinstance(action, EdinetCompletedOrdinaryIssueTotalReport)
                for action in paid_reports_after_forecast
            )
            else "post_paid_pair_basis_unconfirmed"
            if paid_reports_after_forecast
            else "post_treasury_disposal_basis_unconfirmed"
            if disposal_after_forecast
            else "post_treasury_purchase_basis_unconfirmed"
        )
    elif eps_price_basis is not None and earnings_source is not None:
        earnings_source["eps_price_basis"] = (
            eps_price_basis if forecast_eps is not None else "unresolved_split_basis"
        )
    shares_outstanding = capital_basis.issued
    # 自己株式が不明なとき、発行済株数で代用すると時価総額を過大評価する。
    shares_ex_treasury = capital_basis.shares_ex_treasury
    if pdf_selection is not None and (
        pdf_selection.current is not None or pdf_selection.blocks_summary_ttm_fallback
    ):
        if pdf_selection.native_parent_profit_unchanged:
            profit_ttm, profit_quality = _ttm_value(summaries, "profit", ttm_rules)
        else:
            profit_ttm = pdf_selection.amounts_yen.get("parent_profit")
            profit_quality = (
                TTMQuality.APPROXIMATED if profit_ttm is not None else TTMQuality.UNAVAILABLE
            )
        operating_profit_ttm: float | None = pdf_selection.amounts_yen.get("operating_profit")
        sales_ttm: float | None = pdf_selection.amounts_yen.get("sales")
        sales_quality = TTMQuality.APPROXIMATED if sales_ttm is not None else TTMQuality.UNAVAILABLE
    else:
        profit_ttm, profit_quality = _ttm_value(summaries, "profit", ttm_rules)
        operating_profit_ttm, _ = _ttm_value(summaries, "operating_profit", ttm_rules)
        sales_ttm, sales_quality = _ttm_value(summaries, "sales", ttm_rules)
    reported_ocf_ttm = _reported_ttm(summaries, "cfo", ttm_rules)
    # EDINETと短信の大きな規模差を検出する。通過しても同一時点・範囲の証明にはならない。
    edinet_usable = _edinet_passes_entity_scale_check(edinet, total_assets)
    edinet_metrics = edinet if edinet_usable else None
    block_cfo, block_cash, block_ttm, cash_currency = _unconfirmed_cash_currency(
        cash_currency_basis, cfo_row, cash_eq_row, reported_ocf_ttm
    )
    ocf_ttm, ocf_quality = (
        (None, TTMQuality.UNAVAILABLE) if block_ttm else reported_ocf_ttm.value_and_quality()
    )
    if block_cash:
        cash_eq = None
    debt_is_lower_bound = bool(edinet_metrics and edinet_metrics.debt_is_lower_bound)
    debt = edinet_metrics.debt if edinet_metrics and not debt_is_lower_bound else None
    cash = edinet_metrics.cash if edinet_metrics else None
    ebitda_ttm = edinet_metrics.ebitda_ttm if edinet_metrics else None
    fcf_ttm = edinet_metrics.fcf_ttm if edinet_metrics else None
    net_cash = edinet_metrics.net_cash if edinet_metrics and not debt_is_lower_bound else None
    investment_securities = edinet_metrics.investment_securities if edinet_metrics else None
    edinet_failure_reasons = (
        ",".join((*edinet.failure_reasons, *(() if edinet_usable else (ENTITY_SCALE_MISMATCH,))))
        if edinet
        else None
    )
    if net_cash is None and cash is not None and debt is not None:
        net_cash = cash - debt
    latest_market_cap = (
        latest_price * shares_ex_treasury
        if latest_price is not None and shares_ex_treasury
        else None
    )
    # Raw amounts and filing dates remain historical evidence; a current
    # price ratio must use a scope-compatible actual balance or flow.
    edinet_balance_current = scope_on is None or (
        edinet_metrics is not None
        and edinet_metrics.balance_sheet_date is not None
        and edinet_metrics.balance_sheet_date >= scope_on
    )
    edinet_scope = edinet_metrics.consolidation_basis if edinet_metrics is not None else None
    if edinet_scope == "non_consolidated":
        edinet_scope = "nonconsolidated"
    if edinet_metrics is not None:
        edinet_balance_current = edinet_balance_current and not older_opposite_scope(
            edinet_scope, edinet_metrics.balance_sheet_date
        )
    # The EDINET selected period alone is not proof that a reconstructed TTM
    # uses only post-combination operands. Only its full annual period clears.
    edinet_flow_current = scope_on is None or (
        edinet_balance_current
        and edinet_metrics is not None
        and edinet_metrics.source_period_start is not None
        and edinet_metrics.source_period_start >= scope_on
        and edinet_metrics.source_period_end is not None
        and edinet_metrics.document_type in {"120", "130"}
        and is_annual_period(edinet_metrics.source_period_start, edinet_metrics.source_period_end)
    )
    if edinet_metrics is not None and edinet_metrics.document_type in {"120", "130"}:
        edinet_flow_current = edinet_flow_current and not older_opposite_scope(
            edinet_scope, edinet_metrics.source_period_end
        )
    latest_enterprise_value = (
        (latest_market_cap + debt - cash)
        if latest_market_cap is not None
        and debt is not None
        and cash is not None
        and edinet_balance_current
        else None
    )
    ev_ebitda = _safe_positive_ratio(
        latest_enterprise_value, ebitda_ttm if edinet_flow_current else None
    )
    per_trailing = _safe_positive_ratio(
        latest_market_cap,
        profit_ttm
        if flow_after(
            "profit",
            profit_boundary,
            pdf=pdf_selection is not None and not pdf_selection.native_parent_profit_unchanged,
        )
        else None,
    )
    # 同じ開示の総資産と自己資本比率の積は、PBRに採用しないときも観測値として残す。
    common_equity_row = _latest_complete_row(summaries, ("total_assets", "equity_to_asset_ratio"))
    same_state_equity_yen = None
    same_state_equity_source = None
    if common_equity_row is not None:
        assert common_equity_row.total_assets is not None
        assert common_equity_row.equity_to_asset_ratio is not None
        same_state_equity_yen = (
            common_equity_row.total_assets * common_equity_row.equity_to_asset_ratio
        )
        same_state_equity_source = _book_source(
            common_equity_row,
            method="assets_times_equity_ratio",
            operands={
                "total_assets_yen": common_equity_row.total_assets,
                "equity_to_asset_ratio": common_equity_row.equity_to_asset_ratio,
            },
        )
    # 同一期のBPS訂正と独立した新しい期末簿価を区別する。
    equity_yen = None
    book_source = None
    if common_equity_row is not None and _can_use_reported_equity(
        summaries, historical_capital, bps_row, common_equity_row
    ):
        equity_yen = same_state_equity_yen
        book_source = same_state_equity_source
        same_state_equity_source = None
    elif (
        bps_row is not None
        and bps_row.bps is not None
        and (bps_period_shares := _book_period_shares(historical_capital, bps_row)) is not None
        and not any(
            not isinstance(
                action.source,
                CompletedOrdinaryTreasuryPurchase | EdinetCompletedTreasuryDisposalAction,
            )
            and action.supersedes(bps_row.period_end, bps_row.shares_outstanding)
            for action in action_units
        )
    ):
        equity_yen = bps_row.bps * bps_period_shares
        book_source = _book_source(
            bps_row,
            method="bps_times_reported_period_shares",
            operands={
                "bps_yen": bps_row.bps,
                "shares_ex_treasury": bps_period_shares,
                "share_measurement_date": bps_row.period_end,
                "share_unit_basis_as_of": asof_date,
            },
        )
    book_equity = (
        {"amount_yen": equity_yen, **book_source}
        if equity_yen is not None and book_source is not None
        else None
    )
    book_current = exchange_on is None or (
        book_source is not None
        and isinstance((book_date := book_source.get("measurement_date")), date)
        and book_date >= exchange_on
    )
    pbr = _safe_positive_ratio(latest_market_cap, equity_yen if book_current else None)
    shares_prior = _prior_year_summary(
        historical_capital, ttm_rules, field_name="shares_outstanding"
    )
    net_share_change_yoy = _yoy_ratio(
        shares_outstanding,
        shares_prior.shares_outstanding if shares_prior else None,
    )
    # 発行済株数が同じでも、前年同期の自己株式訂正で控除後の分母は変わり得る。
    tradable_share_change_yoy = _yoy_ratio(
        shares_ex_treasury,
        _period_capital_basis(historical_capital, shares_prior).shares_ex_treasury
        if shares_ex_treasury is not None and shares_prior is not None
        else None,
    )
    return FinancialSnapshot(
        latest_financial_disclosure_date=latest_disclosure.disclosed_at
        if latest_disclosure is not None
        else None,
        per_forward=per_forward,
        forecast_eps_yen=forecast_eps,
        forecast_profit_yen=forecast_profit,
        forecast_ordinary_profit_yen=forecast_ordinary_profit,
        earnings_forecast_source=earnings_source,
        earnings_forecast_ranges=forecast_ranges,
        dividend_forecast_source=forecast_source_trace(dividend_forecast, dividend=True),
        per_trailing=per_trailing,
        pbr=pbr,
        ev_ebitda=ev_ebitda,
        p_s=_safe_ratio(
            latest_market_cap, sales_ttm if flow_after("sales", scope_on, pdf=True) else None
        ),
        pcfr=_safe_ratio(
            latest_market_cap,
            ocf_ttm if ocf_ttm and ocf_ttm > 0 and flow_after("cfo", scope_on) else None,
        ),
        dps_actual_annual=reported_dividend.amount,
        dividend_actual_source=reported_dividend.source,
        dividend_actual_basis=reported_dividend.basis,
        dividend_split_factor=reported_dividend.split_factor,
        dps_forecast_annual=dividend_forecast.dps_forecast_annual if dividend_forecast else None,
        sales_ttm=sales_ttm,
        ocf_ttm=ocf_ttm,
        ocf_ttm_period=None if block_ttm else reported_ocf_ttm.period_payload(),
        reported_jquants_cash_currency=cash_currency,
        sales=sales_row.sales if sales_row else None,
        cfo=cfo_row.cfo if cfo_row is not None and not block_cfo else None,
        cfo_source=_reported_source(cfo_row, "cfo"),
        cash_eq=cash_eq,
        cash_eq_source=_reported_source(cash_eq_row, "cash_eq"),
        total_assets=total_assets,
        same_state_equity_yen=same_state_equity_yen,
        same_state_equity_source=same_state_equity_source,
        book_equity=book_equity,
        market_price_yen=latest_price,
        shares_ex_treasury=shares_ex_treasury,
        capital_basis_failure_reason=capital_basis.failure_reason,
        capital_basis_source=capital_basis.source,
        market_cap=latest_market_cap,
        cash_to_market_cap=_safe_ratio(
            cash_eq
            if cash_eq_row is not None
            and not older_opposite_scope(statement_basis(cash_eq_row), cash_eq_row.period_end)
            and (
                scope_on is None
                or (cash_eq_row.period_end is not None and cash_eq_row.period_end >= scope_on)
            )
            else None,
            latest_market_cap,
        ),
        # 開示された自己資本比率をそのまま使う。`equity` は非支配株主持分を含む純資産なので
        # `equity / total_assets` は自己資本比率にならない。比率が観測できないときは None へ
        # 落とし、純資産比率で代用しない。非支配株主持分が大きい銘柄ほど過大評価になる。
        equity_ratio=ratio_row.equity_to_asset_ratio if ratio_row else None,
        ocf_yield=_safe_ratio(ocf_ttm if flow_after("cfo", scope_on) else None, latest_market_cap),
        net_cash=net_cash,
        net_cash_to_market_cap=_safe_ratio(
            net_cash if edinet_balance_current else None, latest_market_cap
        ),
        investment_securities=investment_securities,
        fcf_yield=_safe_ratio(fcf_ttm if edinet_flow_current else None, latest_market_cap),
        debt=debt,
        cash=cash,
        consolidation_basis=edinet.consolidation_basis if edinet else None,
        edinet_snapshot_asof=edinet.snapshot_asof if edinet else None,
        edinet_snapshot_recorded_at_utc=edinet.snapshot_recorded_at_utc if edinet else None,
        edinet_source_doc_id=edinet.source_doc_id if edinet else None,
        edinet_document_type=edinet.document_type if edinet else None,
        edinet_source_submit_datetime=edinet.source_submit_datetime if edinet else None,
        edinet_source_period_start=edinet.source_period_start if edinet else None,
        edinet_source_period_end=edinet.source_period_end if edinet else None,
        edinet_capex_source=edinet.capex_source if edinet else None,
        edinet_failure_reasons=edinet_failure_reasons or None,
        operating_profit=_latest_period_operating_profit(summaries),
        operating_profit_ttm=operating_profit_ttm,
        ttm_quality_ev_ebitda=(edinet_metrics.ttm_quality_ev_ebitda if edinet_metrics else None),
        ttm_quality_per_trailing=profit_quality,
        ttm_quality_p_s=sales_quality,
        ttm_quality_pcfr=ocf_quality,
        ttm_quality_ocf_yield=ocf_quality,
        ttm_quality_sales=sales_quality,
        ttm_quality_fcf_yield=(edinet_metrics.ttm_quality_fcf if edinet_metrics else None),
        shares_outstanding=shares_outstanding,
        net_share_change_yoy=net_share_change_yoy,
        tradable_share_change_yoy=tradable_share_change_yoy,
        bs_carry_forward_fields=bs_carry_forward_fields or None,
        bs_carry_forward_lag_days=bs_carry_forward_lag_days,
        forecast_full_year_loss_flag=forecast_full_year_loss_flag,
    )
