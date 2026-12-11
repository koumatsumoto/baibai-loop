"""会計期間を整列し、TTMと前年比較の対象を選ぶ。"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta

from baibai_engine.machine_analysis.models.company_financials.metrics.models import TTMRules
from baibai_engine.machine_analysis.observations.financials.financial_documents import (
    AccountingPeriodKey,
    accounting_period_identity,
    accounting_standard,
    comparable_reporting_basis,
    disclosure_revision,
    is_financial_statement,
    latest_disclosure_candidates,
    latest_reporting_basis_matches,
    reporting_basis_rows,
    statement_basis,
)
from baibai_engine.machine_analysis.observations.financials.financial_periods import (
    ACTUAL_FIELDS,
    annual_cumulative_periods,
    annual_ttm_start,
    compose_ttm_amount,
    is_annual_period,
    period_days,
    prior_year_period_matches,
)
from baibai_engine.machine_analysis.observations.financials.jquants_models import (
    JQuantsFinancialSummary,
)
from baibai_engine.machine_analysis.observations.financials.metric_quality import TTMQuality

_AccountingObservationKey = tuple[AccountingPeriodKey, tuple[date, str]]
_ISSUER_CAPITAL_FIELDS = frozenset({"shares_outstanding", "treasury_shares"})


def _accounting_observation_key(summary: JQuantsFinancialSummary) -> _AccountingObservationKey:
    return accounting_period_identity(summary), disclosure_revision(summary)


def _latest_consistent_actual(
    candidates: Sequence[JQuantsFinancialSummary], fields: Sequence[str]
) -> JQuantsFinancialSummary | None:
    if not candidates:
        return None
    period = max(map(accounting_period_identity, candidates))
    period_rows = [row for row in candidates if accounting_period_identity(row) == period]
    basis_rows = reporting_basis_rows(period_rows)
    latest = latest_disclosure_candidates(
        basis_rows
        if basis_rows and (not fields or not set(fields) <= _ISSUER_CAPITAL_FIELDS)
        else period_rows
    )
    if (not fields or not set(fields) <= _ISSUER_CAPITAL_FIELDS) and len(
        {(statement_basis(row), accounting_standard(row)) for row in latest}
    ) != 1:
        return None
    for field in fields:
        if any(field in row.unresolved_actual_fields for row in latest):
            return None
        values = {getattr(row, field) for row in latest if getattr(row, field) is not None}
        if len(values) > 1:
            return None
    # Availability chooses a representative only after numeric agreement. It does
    # not establish a publication order, and never fills a capital pair across rows.
    return max(
        latest,
        key=lambda row: sum(getattr(row, field) is not None for field in (fields or ACTUAL_FIELDS)),
    )


def _actual_rows(
    summaries: Sequence[JQuantsFinancialSummary],
) -> list[JQuantsFinancialSummary]:
    return [
        summary
        for summary in summaries
        if summary.unresolved_actual_fields
        or any(getattr(summary, field_name) is not None for field_name in ACTUAL_FIELDS)
    ]


def _statement_basis_is_current(
    summaries: Sequence[JQuantsFinancialSummary], selected: JQuantsFinancialSummary
) -> bool:
    # An amountless statement can revise the scope of an observed amount, not supply one.
    period = accounting_period_identity(selected)
    statements = [
        row
        for row in summaries
        if row is not selected
        and is_financial_statement(row)
        and accounting_period_identity(row) == period
    ]
    return not statements or latest_reporting_basis_matches([selected, *statements], selected)


def _latest_actual_row(
    summaries: Sequence[JQuantsFinancialSummary],
    *,
    field_names: Sequence[str] = (),
) -> JQuantsFinancialSummary | None:
    required = tuple(field_names) or ACTUAL_FIELDS
    candidates = [
        summary
        for summary in summaries
        if (
            all(
                getattr(summary, field_name) is not None
                or field_name in summary.unresolved_actual_fields
                for field_name in required
            )
            if field_names
            else bool(summary.unresolved_actual_fields)
            or any(getattr(summary, field_name) is not None for field_name in required)
        )
    ]
    selected = _latest_consistent_actual(candidates, required if field_names else ())
    if selected is not None and field_names and not set(field_names) <= _ISSUER_CAPITAL_FIELDS:
        # Partial corrections may omit this field while changing its basis.
        # Check the source period, not a newer quarter that legitimately carries it.
        period_rows = [
            row
            for row in summaries
            if accounting_period_identity(row) == accounting_period_identity(selected)
        ]
        if not latest_reporting_basis_matches(period_rows, selected):
            return None
    return selected


def _latest_period_operating_profit(
    summaries: Sequence[JQuantsFinancialSummary],
) -> float | None:
    """Use only observed operating profit for the latest actual accounting period."""
    latest = _latest_actual_row(summaries)
    if latest is None:
        return None
    period_key = accounting_period_identity(latest)
    period_rows = [
        summary for summary in summaries if accounting_period_identity(summary) == period_key
    ]
    # An omitted actual can survive a same-basis partial correction in this period,
    # but neither an older period nor a different profit line can supply it.
    operating = _latest_actual_row(period_rows, field_names=("operating_profit",))
    return operating.operating_profit if operating is not None else None


def _latest_non_null_row(
    summaries: Sequence[JQuantsFinancialSummary], field_name: str
) -> JQuantsFinancialSummary | None:
    """指定 field を観測した最新行を返す。値だけでなく資本状態の出所行を保持する。"""

    return _latest_actual_row(summaries, field_names=(field_name,))


def _latest_complete_row(
    summaries: Sequence[JQuantsFinancialSummary], field_names: Sequence[str]
) -> JQuantsFinancialSummary | None:
    """同じ開示で揃った値が、その会計期でなお有効な行を返す。"""
    selected = _latest_actual_row(summaries, field_names=field_names)
    if selected is None:
        return None
    period = accounting_period_identity(selected)
    rows = [row for row in summaries if accounting_period_identity(row) == period]
    if len(rows) > 1:
        # 片側だけの訂正で旧組を使い続けず、別開示の値同士も掛け合わせない。
        for field in field_names:
            current = _latest_non_null_row(rows, field)
            if current is None or getattr(current, field) != getattr(selected, field):
                return None
    return selected


# 1 株当たりで開示される field。期をまたぐ和・差を作れないので TTM 合成へ渡さない。
_PER_SHARE_FIELDS = frozenset(
    {
        "cumulative_eps",
        "forecast_eps",
        "bps",
        "dps_actual_annual",
        "dps_forecast_annual",
        "dividend_q1",
        "dividend_interim",
        "dividend_q3",
        "dividend_year_end",
    }
)


def _carry_forward(
    summaries: Sequence[JQuantsFinancialSummary],
    field_name: str,
    latest: JQuantsFinancialSummary | None,
) -> tuple[float | None, int | None]:
    """直近の非null行から値を取り、実績の基準行が確定した場合だけ開示日の差を添える。"""
    source = _latest_actual_row(summaries, field_names=(field_name,))
    if source is None:
        return None, None
    value = getattr(source, field_name)
    assert value is not None
    lag = max(0, (latest.disclosed_at - source.disclosed_at).days) if latest is not None else None
    return float(value), lag


def _latest_summary(summaries: Sequence[JQuantsFinancialSummary]) -> JQuantsFinancialSummary | None:
    return summaries[-1] if summaries else None


def _prior_year_summary(
    summaries: Sequence[JQuantsFinancialSummary],
    ttm_rules: TTMRules,
    *,
    field_name: str | None = None,
) -> JQuantsFinancialSummary | None:
    """Return the same fiscal period in the previous fiscal year.

    Assumes summaries are ordered oldest-first; revisions of the same fiscal
    period are resolved by taking the most recent occurrence.
    """
    latest = (
        _latest_actual_row(summaries, field_names=(field_name,))
        if field_name is not None
        else _latest_summary(summaries)
    )
    if latest is None:
        return None
    # Native accounting dates own comparability; FY/Q labels cannot replace them.
    prior = _matched_prior_period_summary(
        summaries,
        latest,
        ttm_rules,
        field_name=field_name,
    )
    # Issued shares describe the issuer, not its consolidated reporting scope.
    # Financial YoY must not compare individual amounts with group amounts, and
    # a mismatching latest revision must not revive an older convenient basis.
    if (
        prior is not None
        and field_name != "shares_outstanding"
        and not comparable_reporting_basis((prior, latest))
    ):
        return None
    return prior


@dataclass(frozen=True, slots=True)
class _ReportedTTM:
    """額・期間・原典のすべてが、同じ選択済みの開示行を参照する。"""

    field: str
    components: tuple[JQuantsFinancialSummary, ...]

    def value_and_quality(self) -> tuple[float | None, TTMQuality]:
        if not self.components:
            return None, TTMQuality.UNAVAILABLE
        values = [getattr(row, self.field) for row in self.components]
        if len(values) == 1:
            return values[0], TTMQuality.EXACT
        return compose_ttm_amount(*values), TTMQuality.EXACT

    def period_payload(self) -> dict[str, object] | None:
        """構成要素が実際に覆う区間。最新開示日や年度末で代用しない。"""
        if not self.components:
            return None
        latest = self.components[0]
        reported_annual = len(self.components) == 1
        start = latest.period_start if reported_annual else annual_ttm_start(*self.components)
        return {
            "start": start.isoformat() if start is not None else None,
            "end": latest.period_end.isoformat() if latest.period_end is not None else None,
            "method": "reported_annual"
            if reported_annual
            else "fy_plus_current_ytd_minus_prior_ytd",
            "statement_basis": statement_basis(latest),
            "accounting_standard": accounting_standard(latest),
            "components": [
                {
                    "coefficient": -1 if index == 2 else 1,
                    "amount_yen": getattr(row, self.field),
                    "period_start": row.period_start.isoformat() if row.period_start else None,
                    "period_end": row.period_end.isoformat() if row.period_end else None,
                    "disclosed_at": row.disclosed_at.isoformat(),
                    "disclosed_time": row.disclosed_time,
                    "disclosure_number": row.disclosure_number,
                    "document_type": row.document_type,
                }
                for index, row in enumerate(self.components)
            ],
        }


def _reported_ttm(
    summaries: Sequence[JQuantsFinancialSummary], field: str, ttm_rules: TTMRules
) -> _ReportedTTM:
    return _ReportedTTM(field, _ttm_components(summaries, field, ttm_rules))


def _ttm_value(
    summaries: Sequence[JQuantsFinancialSummary], field: str, ttm_rules: TTMRules
) -> tuple[float | None, TTMQuality]:
    return _reported_ttm(summaries, field, ttm_rules).value_and_quality()


def _ttm_components(
    summaries: Sequence[JQuantsFinancialSummary],
    field: str,
    ttm_rules: TTMRules,
) -> tuple[JQuantsFinancialSummary, ...]:
    """実際に用いた年間額、または直近累計・前期通期・前年同期の原典を返す。

    期ごとに株数の異なる一株当たりの値は加減できない。円の総額を合成してから株数で割る。
    """
    if field in _PER_SHARE_FIELDS:
        raise ValueError(f"{field} is per share; compose the yen line and convert once at the end")
    # 実績配当を含む予想修正も、決算の訂正ではない。
    actuals = reporting_basis_rows(_actual_rows(summaries))
    latest = _latest_consistent_actual(actuals, (field,))
    if latest is None or latest.period_start is None or latest.period_end is None:
        return ()
    latest_value = getattr(latest, field)
    if latest_value is None or not _statement_basis_is_current(summaries, latest):
        return ()
    latest_days = period_days(latest)
    if latest_days is None:
        return ()
    if ttm_rules.full_year_min_days <= latest_days <= ttm_rules.full_year_max_days:
        return (latest,) if is_annual_period(latest.period_start, latest.period_end) else ()
    prior_fy_end = latest.period_start - timedelta(days=1)
    prior_fy = _latest_full_year_summary(actuals, prior_fy_end, ttm_rules, field_name=field)
    if prior_fy is None:
        return ()
    prior_same = _matched_prior_period_summary(
        actuals,
        latest,
        ttm_rules,
        value_field=field,
        annual_operand=prior_fy,
    )
    if prior_same is None:
        return ()
    if annual_ttm_start(latest, prior_fy, prior_same) is None:
        return ()
    # A fiscal-date match cannot make individual and consolidated amounts additive.
    # Keep each reported operand intact rather than searching older revisions for
    # a convenient basis. Matching labels alone do not prove unchanged group scope.
    if not comparable_reporting_basis((latest, prior_fy, prior_same)) or not all(
        _statement_basis_is_current(summaries, row) for row in (prior_fy, prior_same)
    ):
        return ()
    prior_fy_value = getattr(prior_fy, field)
    prior_same_value = getattr(prior_same, field)
    if prior_fy_value is None or prior_same_value is None:
        return ()
    return latest, prior_fy, prior_same


def _latest_full_year_summary(
    summaries: Sequence[JQuantsFinancialSummary],
    fiscal_year_end: date,
    ttm_rules: TTMRules,
    *,
    field_name: str | None = None,
) -> JQuantsFinancialSummary | None:
    candidates = [
        summary
        for summary in summaries
        if summary.fiscal_year_end == fiscal_year_end
        and (days := period_days(summary)) is not None
        and ttm_rules.full_year_min_days <= days <= ttm_rules.full_year_max_days
    ]
    return _latest_consistent_actual(candidates, (field_name,) if field_name else ())


def _matched_prior_period_summary(
    summaries: Sequence[JQuantsFinancialSummary],
    latest: JQuantsFinancialSummary,
    ttm_rules: TTMRules,
    *,
    field_name: str | None = None,
    value_field: str | None = None,
    annual_operand: JQuantsFinancialSummary | None = None,
) -> JQuantsFinancialSummary | None:
    if latest.period_start is None or latest.period_end is None:
        return None
    latest_days = period_days(latest)
    if latest_days is None:
        return None
    candidates: list[JQuantsFinancialSummary] = []
    for summary in _actual_rows(summaries):
        if summary.period_start is None or summary.period_end is None:
            continue
        if not prior_year_period_matches(
            summary,
            latest,
            length_tolerance_ratio=ttm_rules.period_length_tolerance_ratio,
            end_tolerance_days=ttm_rules.period_end_tolerance_days,
        ):
            continue
        candidates.append(summary)
    period = max(
        annual_cumulative_periods(candidates, annual_operand)
        if annual_operand is not None
        else map(accounting_period_identity, candidates),
        default=None,
    )
    if period is None:
        return None
    period_rows = [row for row in candidates if accounting_period_identity(row) == period]
    comparison_field = value_field or field_name
    # YoY keeps the last observed field within its fixed prior period. TTM
    # operands use value_field and retain their stricter latest-revision barrier.
    if field_name is not None:
        observed_rows = [
            row
            for row in period_rows
            if getattr(row, field_name) is not None or field_name in row.unresolved_actual_fields
        ]
    else:
        observed_rows = period_rows
    selected = _latest_consistent_actual(
        observed_rows, (comparison_field,) if comparison_field is not None else ()
    )
    if (
        selected is not None
        and field_name is not None
        and comparison_field != "shares_outstanding"
        and (
            not latest_reporting_basis_matches(period_rows, selected)
            or not _statement_basis_is_current(summaries, selected)
        )
    ):
        return None
    return selected
