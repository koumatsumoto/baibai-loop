"""固定モデルから経済経路の観測を投影する。企業価値の仮定は作らない。"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from math import isclose, isfinite
from typing import cast

from pydantic import JsonValue

from baibai_engine.data_collection.providers.edinet.fields import filing_submitted_at
from baibai_engine.machine_analysis.models.company_financials.earnings import read_earnings_price
from baibai_engine.machine_analysis.models.company_financials.metrics.capital import (
    ENTITY_SCALE_MISMATCH,
)
from baibai_engine.machine_analysis.models.company_growth.models import (
    Change,
    Metric,
    Observation,
    PeriodState,
    is_current_calculation_method,
)
from baibai_engine.machine_analysis.models.company_growth.reading import (
    CompanyGrowthReader,
    metric_value,
    same_comparison_endpoints,
)
from baibai_engine.machine_analysis.observations.financials.edinet_models import (
    CASH_MARGIN_SCOPE_UNCONFIRMED,
)
from baibai_engine.machine_analysis.observations.financials.financial_periods import (
    is_annual_period,
)
from baibai_engine.machine_analysis.screening.discovery_contract import (
    REPORTED_ANNUAL_SALES_UNAVAILABLE,
    REPORTED_CASH_GENERATION,
    EconomicCoordinate,
)

_PATH_METRICS: tuple[Metric, ...] = (
    "sales",
    "operating_profit",
    "operating_margin",
)
_RECOVERY_METRICS: tuple[Metric, ...] = ("operating_profit", "operating_margin")
_INCOME_METRICS: tuple[Metric, ...] = ("operating_profit", "operating_margin", "parent_profit")
_AFTER_AS_OF = "financial_sources_not_observed_by_as_of"
_COMPARISON_AFTER_AS_OF = "comparison_sources_not_observed_by_as_of"
_OUTSIDE_WINDOW = "quarter_operand_outside_saved_window"
_UNRESOLVED_REVISIONS = (
    "conflicting_revisions",
    "inconsistent_cumulative_revision",
    "cumulative_revision_order_unresolved",
)


def read_policy_growth(payload: dict[str, JsonValue] | None) -> CompanyGrowthReader:
    return CompanyGrowthReader(_growth_policy_inputs(payload))


def project_economic_coordinates(
    financial_model: dict[str, JsonValue],
    *,
    sector: str | None,
    as_of: date,
    growth: CompanyGrowthReader,
    review_independent_price_gap: bool,
    reported_cash_cutoff: datetime | None = None,
) -> tuple[list[EconomicCoordinate], str | None]:
    # 業種不明は比較群ではない。元の財務モデルは照会できるが、座標は公表しない。
    if sector is None:
        return [], None
    financial = _object(financial_model.get("financial"))
    earnings = _object(financial_model.get("earnings_price"))
    earnings_read = read_earnings_price(earnings) if earnings else None
    cap = _positive(earnings.get("market_cap_yen"))
    expected = financial_model.get("expected_price_date")
    expected_date = _date(expected)
    price_on_expected_day = (
        expected_date is not None
        and expected_date <= as_of
        and earnings.get("price_date") == expected
    )
    pricing_valid = (
        cap is not None
        and _positive(earnings.get("price_yen")) is not None
        and _positive(earnings.get("shares_ex_treasury")) is not None
        and price_on_expected_day
    )
    if not pricing_valid:
        cap = None
    y = _number(earnings.get("earnings_yield")) if pricing_valid else None
    price_input_reason = independent_price_reason = None
    if earnings_read is not None and _positive(earnings_read.price_yen) is not None:
        share_gap = (
            earnings_read.unavailable_reason
            in {
                "missing_capital_basis",
                "indeterminate_treasury_after_later_issued_observation",
                "indeterminate_treasury_after_capital_action",
                "post_exchange_ordinary_attribution_unobserved",
            }
            and earnings_read.shares_ex_treasury is None
            and earnings_read.market_cap_yen is None
            and price_on_expected_day
        )
        older_price = (
            _positive(earnings_read.shares_ex_treasury) is not None
            and _positive(earnings_read.market_cap_yen) is not None
            and earnings_read.price_date is not None
            and expected_date is not None
            and earnings_read.price_date < expected_date <= as_of
        )
        reason = earnings_read.unavailable_reason
        if share_gap or (older_price and reason == "stale_price"):
            price_input_reason = reason
        # 親会社利益の未取得は、独立した営業回復や報告CFの価格確認を妨げない。
        independent_price_reason = (
            "stale_price"
            if older_price and reason == "unavailable_annual_profit"
            else price_input_reason
        )

    scope_on = earnings_read.consolidation_scope_boundary_on if earnings_read else None
    scope_reason = earnings_read.consolidation_scope_reason if earnings_read else None
    exchange_on = earnings_read.stock_exchange_effective_on if earnings_read else None
    anchor = growth.latest_period
    annual = growth.observation(anchor, "annual_ttm")
    full_fy = growth.latest_full_fy
    use_full_fy = _can_use_full_fy(anchor, annual, full_fy)
    annual_variant = "full_fy" if use_full_fy else "annual_ttm"
    if use_full_fy:
        annual = full_fy
    quarter = growth.observation(anchor, "quarter")
    if scope_on is not None and (
        annual is None
        or annual.period_start < scope_on
        or (earnings_read is not None and earnings_read.unavailable_reason == scope_reason)
    ):
        # Independent exact post-boundary annual reported cash is usable even
        # when the growth/earnings coordinates are not. It must still pass
        # the saved yield, cap, period, and receipt checks.
        if reported_cash_cutoff is not None:
            cash, _ = _reported_cash_coordinate(
                financial,
                sector=sector,
                cap=cap,
                as_of=as_of,
                cutoff=reported_cash_cutoff,
                price_review=None,
                scope_on=scope_on,
            )
            if cash is not None:
                return [cash], scope_reason
        return [], scope_reason
    # 保存した回顧Growth自体は変更せず、価格座標の根拠だけ基準日で確かめる。
    cutoff = as_of

    coordinates: list[EconomicCoordinate] = []
    review_reason = None
    uncertainty = _unconfirmed_source(annual, "operating_margin", as_of=as_of)
    margin = metric_value(annual, "operating_margin", disclosed_by=cutoff)
    if use_full_fy:
        # 古い好業績で、既知の直近の赤字・ゼロを埋めない。
        reported = growth.observation(anchor, "reported")
        adverse = has_disclosed_income_reversal(quarter, reported, as_of=as_of)
        # 採用済みの回顧値が後発訂正・矛盾なら、当時の赤字有無を推定しない。
        # 本当に観測がないだけなら従来の完全FY代替条件を変えない。
        quarter_uncertainty = next(
            (
                reason
                for observation in (quarter, reported)
                for metric in _INCOME_METRICS
                if (reason := _unconfirmed_quarter_source(growth, observation, metric, as_of=as_of))
                is not None
            ),
            None,
        )
        uncertainty = (
            quarter_uncertainty
            or uncertainty
            or _unconfirmed_source(annual, "parent_profit", as_of=as_of)
        )
        income_aligned = annual is not None and annual.statement_basis == "consolidated"
        profit = metric_value(annual, "parent_profit", disclosed_by=as_of)
        profit_yield = (
            _ratio(profit, cap)
            if exchange_on is None or (annual is not None and annual.period_start >= exchange_on)
            else None
        )
    else:
        adverse = False
        income_aligned = (
            annual is not None
            and earnings_read is not None
            and earnings_read.profit_period == (annual.period_start, annual.period_end)
            and earnings_read.statement_basis in {"consolidated", "nonconsolidated"}
            and earnings_read.statement_basis == annual.statement_basis
            and earnings_read.accounting_standard is not None
            and earnings_read.accounting_standard == annual.accounting_standard
        )
        profit = (
            earnings_read.profit_ttm_yen
            if price_input_reason is not None
            and earnings_read is not None
            and all(item.disclosed_at <= as_of for item in earnings_read.profit_components)
            else None
        )
        profit_yield = y
    if income_aligned and _is_positive(margin) and not adverse and uncertainty is None:
        if price_input_reason is not None and _is_positive(profit):
            review_reason = price_input_reason
        if _is_positive(profit_yield):
            coordinates.append(
                EconomicCoordinate(
                    path_id="earning_power",
                    variant=annual_variant,
                    price_value=profit_yield,
                    business_value=margin,
                    price_group=f"market:reported_{annual_variant}_earnings",
                    business_group=f"{sector}:{annual_variant}_margin",
                )
            )

    # 既知の四半期悪化を、もう一つの指標の欠測や好調な年次で隠さない。
    def relevant_change(observation: Observation | None, metric: Metric) -> dict[str, JsonValue]:
        change = _change(growth, observation, metric, disclosed_by=cutoff)
        if scope_on is not None and any(
            (day := _date(change.get(key))) is None or day < scope_on
            for key in ("from_start", "to_start")
        ):
            return {"reason": scope_reason}
        return change

    quarter_changes = {metric: relevant_change(quarter, metric) for metric in _PATH_METRICS}
    quarter_issues = {
        metric: _unconfirmed_quarter_source(growth, quarter, metric, as_of=as_of)
        or _comparison_cutoff_issue(quarter_changes[metric])
        for metric in _PATH_METRICS
    }
    expansion_issue = quarter_issues["sales"] or _unconfirmed_source(annual, "sales", as_of=as_of)
    recovery_issue = quarter_issues["operating_profit"] or quarter_issues["operating_margin"]
    quarter_sales = quarter_changes["sales"]
    quarter_sales_difference = _number(quarter_sales.get("difference"))
    expansion_variant = (
        "quarter"
        if _number(quarter_sales.get("rate")) is not None
        or (quarter_sales_difference is not None and quarter_sales_difference <= 0)
        else annual_variant
    )
    recovery = _recovery_pair(quarter_changes)
    keep_quarter = recovery is not None or any(
        (delta := _number(quarter_changes[metric].get("difference"))) is not None and delta <= 0
        for metric in _RECOVERY_METRICS
    )
    recovery_variant = "quarter" if keep_quarter else annual_variant
    # 先に採用期間を選び、保存しない期間の座標は計算しない。公開配列は従来の期間順を保つ。
    for variant in ("quarter", annual_variant):
        if variant == expansion_variant and expansion_issue is None:
            sale_change = (
                quarter_sales if variant == "quarter" else relevant_change(annual, "sales")
            )
            if sale_change.get("reason") == _COMPARISON_AFTER_AS_OF:
                expansion_issue = _AFTER_AS_OF
            rate = _number(sale_change.get("rate"))
            if _is_positive(rate):
                sales = metric_value(annual, "sales", disclosed_by=cutoff)
                if price_input_reason is not None and _is_positive(sales):
                    review_reason = price_input_reason
                sales_price = _ratio(sales, cap)
                if _is_positive(sales_price):
                    coordinates.append(
                        EconomicCoordinate(
                            path_id="business_expansion",
                            variant=variant,
                            price_value=sales_price,
                            business_value=rate,
                            price_group=f"{sector}:{annual_variant}_sales_price",
                            business_group=f"{sector}:{variant}:sales_growth",
                        )
                    )
        if variant == recovery_variant and recovery_issue is None:
            changes = quarter_changes
            if variant != "quarter":
                changes = {metric: relevant_change(annual, metric) for metric in _RECOVERY_METRICS}
                recovery = _recovery_pair(changes)
            if any(change.get("reason") == _COMPARISON_AFTER_AS_OF for change in changes.values()):
                recovery_issue = _AFTER_AS_OF
            if recovery is not None:
                improvement, margin_improvement = recovery
                if improvement > 0 and margin_improvement > 0:
                    recovery_price = _ratio(improvement, cap)
                    recovery_period = quarter if variant == "quarter" else annual
                    if (
                        review_independent_price_gap
                        and cap is None
                        and independent_price_reason is not None
                        and expected_date is not None
                        and expected_date <= as_of
                        and recovery_period is not None
                        and recovery_period.period_end <= as_of
                    ):
                        review_reason = independent_price_reason
                    if _is_positive(recovery_price):
                        coordinates.append(
                            EconomicCoordinate(
                                path_id="operating_recovery",
                                variant=variant,
                                price_value=recovery_price,
                                business_value=margin_improvement,
                                price_group=f"{sector}:{variant}:operating_change_price",
                                business_group=f"{sector}:{variant}:margin_change",
                            )
                        )

    # 利益と同じ期間の普通株/平均資本を実測したROEではない。
    pbr = _positive(financial.get("pbr"))
    financial_cap = _positive(financial.get("market_cap"))
    book_basis = _text(_object(financial.get("book_equity")).get("statement_basis"))
    profit_basis = earnings_read.statement_basis if earnings_read is not None else None
    # 同じ時価総額でも、連結利益と単体簿価、または単体利益と連結簿価は比較できない。
    mixed_scope = {profit_basis, book_basis} == {"consolidated", "nonconsolidated"}
    if (
        not mixed_scope
        and pbr is not None
        and y is not None
        and cap is not None
        and financial_cap is not None
        and isclose(cap, financial_cap, rel_tol=1e-12, abs_tol=0)
    ):
        book_price, implied_profit_book = _ratio(1.0, pbr), _number(pbr * y)
        if book_price is not None and _is_positive(implied_profit_book):
            coordinates.append(
                EconomicCoordinate(
                    path_id="capital_productivity",
                    variant="reported_profit_latest_book",
                    price_value=book_price,
                    business_value=implied_profit_book,
                    price_group=f"{sector}:book_price",
                    business_group=f"{sector}:reported_profit_book",
                )
            )
    if reported_cash_cutoff is not None:
        cash, cash_review = _reported_cash_coordinate(
            financial,
            sector=sector,
            cap=cap,
            as_of=as_of,
            cutoff=reported_cash_cutoff,
            price_review=independent_price_reason if review_independent_price_gap else None,
            scope_on=scope_on,
        )
        if cash is not None:
            coordinates.append(cash)
        review_reason = review_reason or cash_review
    return coordinates, review_reason or uncertainty or expansion_issue or recovery_issue


def _reported_cash_coordinate(
    financial: dict[str, JsonValue],
    *,
    sector: str,
    cap: float | None,
    as_of: date,
    cutoff: datetime,
    price_review: str | None,
    scope_on: date | None = None,
) -> tuple[EconomicCoordinate | None, str | None]:
    """同じ年次の設備取得後報告CF。持続的な普通株主CFではない。"""
    flows = _object(financial.get("edinet_reported_flows"))
    scope = _text(flows.get("consolidation_basis"))
    period = _object(flows.get("filing_fiscal_period"))
    start, end = _date(period.get("start")), _date(period.get("end"))
    submitted = _text(financial.get("edinet_source_submit_datetime"))
    try:
        stamp = filing_submitted_at(submitted) if submitted else None
    except ValueError:
        return None, None
    doc_id = _text(financial.get("edinet_source_doc_id"))
    reasons = (_text(financial.get("edinet_failure_reasons")) or "").split(",")
    if (
        flows.get("period_kind") != "annual"
        or flows.get("amount_unit") != "JPY"
        or scope not in {"consolidated", "non_consolidated"}
        or scope != financial.get("consolidation_basis")
        or not doc_id
        or flows.get("source_doc_id") != doc_id
        or start is None
        or (scope_on is not None and start < scope_on)
        or end is None
        or end > as_of
        or not is_annual_period(start, end)
        or period.get("start") != financial.get("edinet_source_period_start")
        or period.get("end") != financial.get("edinet_source_period_end")
        or stamp is None
        or not end <= stamp.date() <= as_of
        or stamp > cutoff
        or ENTITY_SCALE_MISMATCH in reasons
    ):
        return None, None
    quality = _object(flows.get("annual_quality"))
    if any(quality.get(key) != "exact" for key in ("operating_cash_flow", "free_cash_flow")):
        return None, None
    amounts = _object(flows.get("amounts"))
    # A missing annual sales observation removes only the margin coordinate.
    # An invalid, contradictory or unproven sales amount is not this case.
    sales_unavailable = (
        "sales" in amounts
        and amounts["sales"] is None
        and quality.get("sales") == "unavailable"
        and "metric_unavailable:sales" in reasons
    )
    if not sales_unavailable and quality.get("sales") != "exact":
        return None, None
    sales = _positive(amounts.get("sales"))
    cfo = _number(amounts.get("operating_cash_flow"))
    capex = _number(amounts.get("capex"))
    fcf = _positive(amounts.get("free_cash_flow"))
    margin = _ratio(fcf, sales)
    if (
        cfo is None
        or capex is None
        or capex < 0
        or fcf is None
        or cfo - capex != fcf
        or (margin is None and not sales_unavailable)
    ):
        return None, None
    # 価格座標だけが不足したとき、原額の根拠から既存の不足理由を引き継ぐ。
    # 未確定な時価や利回りの代わりに推定値を作らない。
    if cap is None:
        return None, None if sales_unavailable else price_review
    financial_cap = _positive(financial.get("market_cap"))
    saved_yield = _positive(financial.get("fcf_yield"))
    price_value = _ratio(fcf, cap)
    if (
        financial.get("ttm_quality_fcf_yield") != "exact"
        or financial_cap is None
        or not isclose(cap, financial_cap, rel_tol=1e-12, abs_tol=0)
        or saved_yield is None
        or price_value is None
        or not isclose(saved_yield, price_value, rel_tol=1e-12, abs_tol=0)
    ):
        return None, None
    scope_unconfirmed = scope == "consolidated" and CASH_MARGIN_SCOPE_UNCONFIRMED in reasons
    coordinate = EconomicCoordinate(
        path_id=REPORTED_CASH_GENERATION,
        variant=f"reported_annual_{scope}",
        price_value=price_value,
        business_value=None if scope_unconfirmed else margin,
        price_group=f"market:reported_annual_fcf:{scope}",
        business_group=f"{sector}:reported_annual_fcf_margin:{scope}",
    )
    if scope_unconfirmed:
        coordinate["business_value_reason"] = CASH_MARGIN_SCOPE_UNCONFIRMED
    elif sales_unavailable:
        coordinate["business_value_reason"] = REPORTED_ANNUAL_SALES_UNAVAILABLE
    return coordinate, None


def _unconfirmed_source(
    observation: Observation | None, metric: Metric, *, as_of: date
) -> str | None:
    value = observation.metrics.get(metric) if observation is not None else None
    if value is None:
        return None
    if value.reason in _UNRESOLVED_REVISIONS:
        return value.reason
    if any(document.disclosed_at > as_of for document in value.documents):
        return _AFTER_AS_OF
    return None


def _comparison_cutoff_issue(change: dict[str, JsonValue]) -> str | None:
    reason = _text(change.get("reason"))
    if reason == _COMPARISON_AFTER_AS_OF:
        return _AFTER_AS_OF
    return reason if reason in (*_UNRESOLVED_REVISIONS, _OUTSIDE_WINDOW) else None


def _prior_cumulative_end(
    cumulative_start: date | None, observed_end: date | None, quarter_start: date | None
) -> date | None:
    if cumulative_start is None or observed_end is None or quarter_start is None:
        return None
    if not cumulative_start < quarter_start <= observed_end:
        return None
    end = quarter_start - timedelta(days=1)
    return end if 70 <= (observed_end - end).days <= 110 else None


def _unconfirmed_quarter_source(
    growth: CompanyGrowthReader, observation: Observation | None, metric: Metric, *, as_of: date
) -> str | None:
    issue = _unconfirmed_source(observation, metric, as_of=as_of)
    if issue is not None or observation is None or growth.model is None:
        return issue
    value = observation.metrics.get(metric)
    if (
        value is None
        or value.reason != "operand_unavailable"
        or observation.measurement != "quarter"
        or observation.period_status != "available"
    ):
        return None
    operands: tuple[Metric, ...] = (
        ("sales", "operating_profit") if metric == "operating_margin" else (metric,)
    )
    # The selected discrete quarter records the preceding cumulative's end as
    # its start minus one day, even when subtraction did not produce a value.
    # Inspect only those native reports, never a date-near alternative or a value.
    owner = next(
        (
            state
            for state in growth.model.periods
            if any(o is observation for o in state.observations)
        ),
        None,
    )
    if owner is None:
        return None
    reports = [growth.observation(owner, "reported")]
    preceding_end = _prior_cumulative_end(
        owner.period_start, owner.period_end, observation.period_start
    )
    if preceding_end is not None:
        if (
            growth.model.requested_start is not None
            and preceding_end < growth.model.requested_start
        ):
            # The discrete interval proves an operand existed when built, unlike
            # a genuinely unobserved period. Display trimming is not evidence
            # that it lacked a conflicting correction.
            return _OUTSIDE_WINDOW
        reports.extend(
            growth.observation(state, "reported")
            for state in growth.model.periods
            if (state.period_start, state.fiscal_year_end, state.period_end)
            == (owner.period_start, owner.fiscal_year_end, preceding_end)
        )
    return next(
        (
            reason
            for report in reports
            for operand in operands
            if (reason := _unconfirmed_source(report, operand, as_of=as_of)) is not None
        ),
        None,
    )


def _quarter_predecessors(
    states: list[dict[str, JsonValue]],
) -> set[tuple[str | None, str | None, str | None]]:
    keys: set[tuple[str | None, str | None, str | None]] = set()
    for state in states:
        for obs in cast(list[dict[str, JsonValue]], state["observations"]):
            if obs["measurement"] != "quarter" or obs.get("period_status") != "available":
                continue
            metrics = _object(obs.get("metrics"))
            if not any(
                _object(metrics.get(metric)).get("reason") == "operand_unavailable"
                for metric in (*_PATH_METRICS, "parent_profit")
            ):
                continue
            prev = _prior_cumulative_end(
                _date(state.get("period_start")),
                _date(state.get("period_end")),
                _date(obs.get("period_start")),
            )
            if prev is not None:
                keys.add(
                    (
                        _text(state.get("period_start")),
                        _text(state.get("fiscal_year_end")),
                        prev.isoformat(),
                    )
                )
    return keys


def _growth_policy_inputs(payload: dict[str, JsonValue] | None) -> dict[str, JsonValue] | None:
    if payload is None:
        return None
    if not is_current_calculation_method(payload.get("calculation_method")):
        raise ValueError("unsupported company growth calculation method")
    periods = cast(list[dict[str, JsonValue]], payload.get("periods", []))
    latest = periods[-1] if periods else None
    full_fy = next((item for item in reversed(periods) if item["fiscal_period"] == "FY"), None)
    # 同じ決算日でも会計期は一意とは限らない。比較元は生成時に選んだものだけを残す。
    targets = [
        (state["cohort"], item["measurement"])
        for state in (latest, full_fy)
        if state is not None and state.get("cohort") is not None
        for item in cast(list[dict[str, JsonValue]], state["observations"])
        if item["measurement"] == "annual_ttm"
        or (state is latest and item["measurement"] == "quarter")
    ]
    changes = [
        item
        for item in cast(list[dict[str, JsonValue]], payload.get("changes", []))
        if item["metric"] in _PATH_METRICS
        and (item.get("target_cohort"), item["measurement"]) in targets
    ]
    priors: list[JsonValue] = []
    quarter_priors: list[JsonValue] = []
    for change in changes:
        keys = cast(list[JsonValue], change.get("native_prior_cohorts") or [])
        priors.extend(keys)
        if change["measurement"] == "quarter":
            quarter_priors.extend(keys)
    selected = [
        state
        for state in periods
        if state is latest or state is full_fy or state.get("cohort") in priors
    ]
    predecessors = _quarter_predecessors(
        [state for state in selected if state is latest or state.get("cohort") in quarter_priors]
    )
    if predecessors:
        retained = {id(state) for state in selected}
        selected = [
            state
            for state in periods
            if id(state) in retained
            or (
                _text(state.get("period_start")),
                _text(state.get("fiscal_year_end")),
                _text(state.get("period_end")),
            )
            in predecessors
        ]
    return {**payload, "periods": list(selected), "changes": list(changes)}


def has_disclosed_income_reversal(
    quarter: Observation | None, reported: Observation | None, *, as_of: date
) -> bool:
    """最新四半期または累計の公表済みゼロ・赤字を、以前の通期利益で覆わない。"""
    return any(
        (value := metric_value(observation, metric, disclosed_by=as_of)) is not None and value <= 0
        for observation in (quarter, reported)
        for metric in _INCOME_METRICS
    )


def _can_use_full_fy(
    anchor: PeriodState | None, annual: Observation | None, full_fy: Observation | None
) -> bool:
    if (
        anchor is None
        or annual is None
        or full_fy is None
        or annual.statement_basis != full_fy.statement_basis
        or annual.accounting_standard is None
        or annual.accounting_standard != full_fy.accounting_standard
    ):
        return False
    # 既知の悪化や科目欠測を古い好業績で埋めない。TTMの期間自体の未観測だけを補う。
    # 旧モデルの科目欠測から、保存されていない期間statusを推定しない。
    if annual.period_status != "matching_period_not_observed":
        return False
    # 中間期の遡及比較を確認できても、旧通期と同じ基準である証明にはならない。
    if any(
        v.reason
        in {
            "known_restated_annual_operand_conflict",
            "jp_interim_annual_restatement_basis_unverified",
        }
        for v in annual.metrics.values()
    ):
        return False
    current_start = full_fy.period_end + timedelta(days=1)
    return (
        anchor.period_start == current_start
        and anchor.fiscal_year_end is not None
        and is_annual_period(current_start, anchor.fiscal_year_end)
    )


def _comparison_with_available_evidence(
    growth: CompanyGrowthReader,
    observation: Observation,
    change: Change,
    saved: dict[str, JsonValue],
    disclosed_by: date | None,
) -> dict[str, JsonValue]:
    if change.difference is None:
        if (
            disclosed_by is not None
            and change.measurement == "quarter"
            and change.reason == "operand_unavailable"
        ):
            for prior_operand in growth.comparison_prior(observation, change):
                issue = _unconfirmed_quarter_source(
                    growth, prior_operand, change.metric, as_of=disclosed_by
                )
                if issue is not None:
                    return {
                        **saved,
                        "reason": _COMPARISON_AFTER_AS_OF if issue == _AFTER_AS_OF else issue,
                    }
        return saved
    prior = growth.comparison_prior(observation, change)
    reason = None
    if (
        change.to_value is None
        or change.from_value is None
        or metric_value(observation, change.metric) != change.to_value
        or not prior
        or any(metric_value(item, change.metric) != change.from_value for item in prior)
    ):
        reason = "saved_comparison_operands_unavailable"
    elif disclosed_by is not None and (
        metric_value(observation, change.metric, disclosed_by=disclosed_by) is None
        or not prior
        or any(
            metric_value(item, change.metric, disclosed_by=disclosed_by) is None for item in prior
        )
    ):
        reason = _COMPARISON_AFTER_AS_OF
    if reason is not None:
        return {
            **saved,
            "from_value": None,
            "to_value": None,
            "difference": None,
            "rate": None,
            "margin_points": None,
            "sign_change": None,
            "reason": reason,
        }
    return saved


def _positive(value: JsonValue | None) -> float | None:
    number = _number(value)
    return number if _is_positive(number) else None


def _is_positive(value: float | None) -> bool:
    return value is not None and value > 0


def _ratio(numerator: float | None, denominator: float | None) -> float | None:
    return (
        _number(numerator / denominator)
        if numerator is not None and denominator is not None and denominator > 0
        else None
    )


def _date(value: JsonValue | None) -> date | None:
    try:
        return date.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None


def _change(
    growth: CompanyGrowthReader,
    observation: Observation | None,
    metric: Metric,
    *,
    disclosed_by: date | None = None,
) -> dict[str, JsonValue]:
    matches = growth.year_over_year(observation, metric)
    if not matches or observation is None:
        return {}
    saved = growth.saved_change(matches[0])
    if any(growth.saved_change(item) != saved for item in matches[1:]):
        return {
            "metric": metric,
            "measurement": observation.measurement,
            "comparison": "year_over_year",
            "to_start": observation.period_start.isoformat(),
            "to_end": observation.period_end.isoformat(),
            "reason": "ambiguous_growth_comparison",
            "matching_comparison_count": len(matches),
        }
    return _comparison_with_available_evidence(growth, observation, matches[0], saved, disclosed_by)


def _recovery_pair(changes: dict[Metric, dict[str, JsonValue]]) -> tuple[float, float] | None:
    op = changes["operating_profit"]
    margin = changes["operating_margin"]
    amount, margin_delta = _number(op.get("difference")), _number(margin.get("difference"))
    if amount is None or margin_delta is None:
        return None
    return (amount, margin_delta) if same_comparison_endpoints(op, margin) else None


def _object(value: JsonValue | None) -> dict[str, JsonValue]:
    return value if isinstance(value, dict) else {}


def _number(value: JsonValue | None) -> float | None:
    return (
        float(value)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value)
        else None
    )


def _text(value: JsonValue | None) -> str | None:
    return value if isinstance(value, str) else None
