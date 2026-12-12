"""固定モデルから経済経路の観測を投影する。企業価値の仮定は作らない。"""

from __future__ import annotations

from datetime import date, timedelta
from math import isclose, isfinite
from typing import cast

from pydantic import JsonValue

from baibai_engine.machine_analysis.models.company_financials.earnings import read_earnings_price
from baibai_engine.machine_analysis.models.company_growth.models import (
    Change,
    Metric,
    Observation,
    PeriodState,
    has_cohort_comparisons,
)
from baibai_engine.machine_analysis.models.company_growth.reading import (
    CompanyGrowthReader,
    metric_value,
    same_comparison_endpoints,
)
from baibai_engine.machine_analysis.observations.financials.financial_periods import (
    is_annual_period,
)
from baibai_engine.machine_analysis.screening.discovery_contract import EconomicCoordinate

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
    review_unmatched_recovery: bool,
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
    price_input_reason = None
    if earnings_read is not None and _positive(earnings_read.price_yen) is not None:
        share_gap = (
            earnings_read.unavailable_reason
            in {
                "missing_capital_basis",
                "indeterminate_treasury_after_later_issued_observation",
                "indeterminate_treasury_after_capital_action",
            }
            and earnings_read.shares_ex_treasury is None
            and earnings_read.market_cap_yen is None
            and price_on_expected_day
        )
        stale_price = (
            earnings_read.unavailable_reason == "stale_price"
            and _positive(earnings_read.shares_ex_treasury) is not None
            and _positive(earnings_read.market_cap_yen) is not None
            and earnings_read.price_date is not None
            and expected_date is not None
            and earnings_read.price_date < expected_date <= as_of
        )
        if share_gap or stale_price:
            price_input_reason = earnings_read.unavailable_reason

    anchor = growth.latest_period
    annual = growth.observation(anchor, "annual_ttm")
    full_fy = growth.latest_full_fy
    use_full_fy = _can_use_full_fy(anchor, annual, full_fy)
    annual_variant = "full_fy" if use_full_fy else "annual_ttm"
    if use_full_fy:
        annual = full_fy
    quarter = growth.observation(anchor, "quarter")
    # 現行Growthは採用operandを固定する。旧rawにない比較元を現在の値で補わない。
    # 保存した回顧Growth自体は変更せず、価格座標の根拠だけ基準日で確かめる。
    cutoff = as_of if growth.cohort_bound else None
    annual_cutoff = as_of if use_full_fy else cutoff

    coordinates: list[EconomicCoordinate] = []
    review_reason = None
    uncertainty = _unconfirmed_source(annual, "operating_margin", as_of=as_of)
    margin = metric_value(annual, "operating_margin", disclosed_by=annual_cutoff)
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
        profit_yield = _ratio(profit, cap)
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
    quarter_changes = {
        metric: _change(growth, quarter, metric, disclosed_by=cutoff) for metric in _PATH_METRICS
    }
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
    quarter_deterioration = any(
        value is not None and value <= 0
        for value in (
            _number(quarter_changes[metric].get("difference"))
            for metric in ("operating_profit", "operating_margin")
        )
    )
    recovery_variant = (
        "quarter"
        if _recovery_available(quarter_changes, cohort_bound=growth.cohort_bound)
        or quarter_deterioration
        else annual_variant
    )
    # 先に採用期間を選び、保存しない期間の座標は計算しない。公開配列は従来の期間順を保つ。
    for variant in ("quarter", annual_variant):
        if variant == expansion_variant and expansion_issue is None:
            sale_change = (
                quarter_sales
                if variant == "quarter"
                else _change(growth, annual, "sales", disclosed_by=annual_cutoff)
            )
            if sale_change.get("reason") == _COMPARISON_AFTER_AS_OF:
                expansion_issue = _AFTER_AS_OF
            rate = _number(sale_change.get("rate"))
            if _is_positive(rate):
                sales = metric_value(annual, "sales", disclosed_by=annual_cutoff)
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
            changes = (
                quarter_changes
                if variant == "quarter"
                else {
                    metric: _change(growth, annual, metric, disclosed_by=annual_cutoff)
                    for metric in _RECOVERY_METRICS
                }
            )
            if any(change.get("reason") == _COMPARISON_AFTER_AS_OF for change in changes.values()):
                recovery_issue = _AFTER_AS_OF
            if _recovery_available(changes, cohort_bound=growth.cohort_bound):
                improvement = _number(changes["operating_profit"].get("difference"))
                margin_improvement = _number(changes["operating_margin"].get("difference"))
                if _is_positive(improvement) and _is_positive(margin_improvement):
                    recovery_price = _ratio(improvement, cap)
                    recovery_period = quarter if variant == "quarter" else annual
                    if (
                        review_unmatched_recovery
                        and cap is None
                        and price_input_reason is not None
                        and expected_date is not None
                        and expected_date <= as_of
                        and recovery_period is not None
                        and recovery_period.period_end <= as_of
                    ):
                        review_reason = price_input_reason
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
    return coordinates, review_reason or uncertainty or expansion_issue or recovery_issue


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
        or not growth.cohort_bound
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
    periods = cast(list[dict[str, JsonValue]], payload.get("periods", []))
    latest = periods[-1] if periods else None
    full_fy = next((item for item in reversed(periods) if item["fiscal_period"] == "FY"), None)
    target_observations = [
        (state, item)
        for state in (latest, full_fy)
        if state is not None
        for item in cast(list[dict[str, JsonValue]], state["observations"])
        if item["measurement"] == "annual_ttm"
        or (state is latest and item["measurement"] == "quarter")
    ]
    changes = [
        item
        for item in cast(list[dict[str, JsonValue]], payload.get("changes", []))
        if item["metric"] in _PATH_METRICS
    ]
    if has_cohort_comparisons(payload.get("calculation_method")):
        targets = [
            (state["cohort"], item["measurement"])
            for state, item in target_observations
            if state.get("cohort") is not None
        ]
        changes = [
            item for item in changes if (item.get("target_cohort"), item["measurement"]) in targets
        ]
        priors = [
            key
            for item in changes
            for key in cast(list[JsonValue], item.get("native_prior_cohorts") or [])
        ]
        selected = [
            state
            for state in periods
            if state is latest or state is full_fy or state.get("cohort") in priors
        ]
        quarter_priors = [
            key
            for item in changes
            if item["measurement"] == "quarter"
            for key in cast(list[JsonValue], item.get("native_prior_cohorts") or [])
        ]
        predecessors = _quarter_predecessors(
            [
                state
                for state in selected
                if state is latest or state.get("cohort") in quarter_priors
            ]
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
    legacy_targets = {
        (item["measurement"], item["period_start"], item["period_end"])
        for _, item in target_observations
    }
    changes = [
        item
        for item in changes
        if (item["measurement"], item["to_start"], item["to_end"]) in legacy_targets
    ]
    prior = {
        (item["measurement"], item.get("from_start"), item.get("from_end")) for item in changes
    }
    # Only the policy's temporary typed read is bounded. Keep every matching prior
    # and duplicate comparison, plus untouched coverage/PDF evidence and saved bytes.
    return {
        **payload,
        "periods": [
            state
            for state in periods
            if state is latest
            or state is full_fy
            or any(
                (item["measurement"], item["period_start"], item["period_end"]) in prior
                for item in cast(list[dict[str, JsonValue]], state["observations"])
            )
        ],
        "changes": list(changes),
    }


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
    # 前年同期が欠けても、遡及修正と矛盾する旧通期を探索に使わない。
    if any(v.reason == "known_restated_annual_operand_conflict" for v in annual.metrics.values()):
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
    if growth.cohort_bound and (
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
    if growth.cohort_bound or disclosed_by is not None:
        return _comparison_with_available_evidence(
            growth, observation, matches[0], saved, disclosed_by
        )
    return saved


def _recovery_available(changes: dict[Metric, dict[str, JsonValue]], *, cohort_bound: bool) -> bool:
    op = changes["operating_profit"]
    margin = changes["operating_margin"]
    return (
        _number(op.get("difference")) is not None
        and _number(margin.get("difference")) is not None
        and same_comparison_endpoints(op, margin, cohort_bound=cohort_bound)
    )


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
