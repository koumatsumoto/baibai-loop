"""保存済み成長結果をL3へ薄く表示する。取得・財務再計算・保存入力変更はしない。"""

from __future__ import annotations

from typing import cast

from pydantic import JsonValue

from baibai_engine.machine_analysis.models.company_growth.models import (
    Metric,
    Observation,
    PeriodState,
    SourceDocument,
)
from baibai_engine.machine_analysis.models.company_growth.reading import CompanyGrowthReader

_METRICS: tuple[Metric, ...] = (
    "sales",
    "operating_profit",
    "parent_profit",
    "operating_margin",
    "reported_basic_eps",
)


def project_company_growth(
    saved: JsonValue, *, ticker: str, periods: int | None = 12
) -> dict[str, JsonValue]:
    if periods is not None and periods < 1:
        raise ValueError("company growth display periods must be positive or all")
    growth = CompanyGrowthReader(cast(dict[str, JsonValue], saved))
    result = growth.model
    if result is None:
        raise ValueError("company growth projection requires a saved result")
    shown = result.periods if periods is None else result.periods[-periods:]
    documents: dict[SourceDocument, str] = {}

    def references(sources: tuple[SourceDocument, ...]) -> list[str]:
        return [documents.setdefault(source, f"d{len(documents) + 1}") for source in sources]

    def project_row(
        period: PeriodState, observation: Observation, names: tuple[Metric, ...]
    ) -> dict[str, object]:
        metrics = {name: observation.metrics[name] for name in names if name in observation.metrics}
        unrecorded = [name for name in names if name not in metrics]
        sources = tuple(dict.fromkeys(d for value in metrics.values() for d in value.documents))
        row: dict[str, object] = {
            "period_start": observation.period_start.isoformat(),
            "period_end": observation.period_end.isoformat(),
            "fiscal_period": period.fiscal_period,
            "fiscal_year_end": None
            if period.fiscal_year_end is None
            else period.fiscal_year_end.isoformat(),
            "statement_basis": observation.statement_basis,
            "values": [metrics[name].value if name in metrics else None for name in names],
            "sources": references(sources),
        }
        if growth.cohort_bound and period.cohort is not None:
            row["cohort"] = period.model_dump(mode="json", include={"cohort"})["cohort"]
        if observation.accounting_standard is not None:
            row["accounting_standard"] = observation.accounting_standard
        if observation.period_status is not None:
            row["period_status"] = observation.period_status
        # A missing saved column says nothing about what the issuer disclosed.
        if unrecorded:
            row["unrecorded_metrics"] = unrecorded
        missing = {name: value.reason for name, value in metrics.items() if value.reason}
        if missing:
            row["missing"] = missing
        precision = {
            name: value.precision for name, value in metrics.items() if value.precision is not None
        }
        if precision:
            row["metric_precision"] = precision
        if (unrecorded and sources) or any(
            value.documents != sources for value in metrics.values()
        ):
            row["metric_sources"] = {
                name: references(metrics[name].documents) if name in metrics else []
                for name in names
            }
        return row

    reported = tuple(
        (period, observation)
        for period in shown
        for observation in period.observations
        if observation.measurement == "reported"
    )
    rows = [project_row(period, observation, _METRICS) for period, observation in reported]
    # Only the newest saved period is summarized. Do not search backwards for a
    # non-null result, derive a new TTM, or promote old balances to the current date.
    latest = shown[-1] if shown else None
    latest_observations: dict[str, object] = {}
    if latest is not None:
        for observation in latest.observations:
            if observation.measurement == "reported":
                continue
            names = tuple(observation.metrics)
            comparisons = growth.comparisons_for((observation,))
            latest_observations[observation.measurement] = {
                "columns": list(names),
                "units": {name: result.metric_units.get(name) for name in names},
                "share_basis": observation.share_basis,
                "row": project_row(latest, observation, names),
                "yoy": [
                    {
                        **change.model_dump(mode="json"),
                        **({"prior_evidence_status": issue} if issue is not None else {}),
                    }
                    for change, issue in zip(
                        comparisons, growth.prior_evidence_issues(comparisons), strict=True
                    )
                ],
            }
    cash_flow_rows = [
        project_row(period, observation, ("operating_cash_flow",))
        for period, observation in reported
    ]
    if growth.cohort_bound:
        comparisons = growth.comparisons_for(tuple(observation for _, observation in reported))
    else:
        shown_periods = {(period.period_start, period.period_end) for period in shown}
        comparisons = tuple(
            change for change in result.changes if (change.to_start, change.to_end) in shown_periods
        )
    displayed_changes = [
        change
        for change in comparisons
        if change.measurement == "reported"
        and (
            change.metric in _METRICS[:-1]
            or (
                change.metric == "operating_cash_flow"
                and "comparison" in change.model_fields_set
                and (change.from_value is not None or change.to_value is not None)
            )
        )
    ]
    # Old saves have no precision/hash fields; keep their table shape unchanged.
    annotations = [
        field
        for field in ("precision", "source_sha256")
        if any(getattr(change, field) is not None for change in displayed_changes)
    ]
    if growth.cohort_bound:
        annotations.extend(("target_cohort", "native_prior_cohorts"))
    prior_issues = growth.prior_evidence_issues(displayed_changes)
    show_prior_issue = any(issue is not None for issue in prior_issues)
    changes = [
        [
            change.to_start.isoformat(),
            change.to_end.isoformat(),
            change.metric,
            None if change.from_start is None else change.from_start.isoformat(),
            None if change.from_end is None else change.from_end.isoformat(),
            change.from_value,
            change.difference,
            change.rate,
            change.margin_points,
            change.sign_change,
            change.reason,
            *(saved_fields.get(field) for field in annotations),
            *((issue,) if show_prior_issue else ()),
        ]
        for change, issue in zip(displayed_changes, prior_issues, strict=True)
        for saved_fields in (change.model_dump(mode="json", include=set(annotations)),)
    ]
    header_fields = (
        "ticker",
        "status",
        "reason",
        "calculation_method",
        "read_semantics",
        "comparison_basis",
        "input_release",
    )
    payload = result.model_dump(
        mode="json", include={*header_fields, "requested_start", "requested_end"}
    )
    return cast(
        dict[str, JsonValue],
        {
            **{key: payload[key] for key in header_fields},
            **{
                key: note.model_dump(mode="json", exclude_unset=True)
                for key, note in (("per", result.per), ("peer", result.peer))
                if note is not None
            },
            "full_result_ref": f"/inputs/securities_context/{ticker}/company_growth",
            "saved_scope": {
                "requested_start": payload["requested_start"],
                "requested_end": payload["requested_end"],
                "period_count": len(result.periods),
                "first_period_end": None
                if not result.periods
                else result.periods[0].period_end.isoformat(),
                "last_period_end": None
                if not result.periods
                else result.periods[-1].period_end.isoformat(),
            },
            "display_scope": {
                "latest_period_limit": periods,
                "period_count": len(shown),
                "first_period_end": None if not shown else shown[0].period_end.isoformat(),
                "last_period_end": None if not shown else shown[-1].period_end.isoformat(),
            },
            "coverage": result.coverage.model_dump(mode="json", exclude={"observed_period_ends"}),
            "reported": {
                "measurement": "reported_FY_or_year_to_date_not_single_quarter",
                "share_basis": "source_reported_unverified",
                "columns": list(_METRICS),
                "units": {name: result.metric_units.get(name) for name in _METRICS},
                "rows": rows,
            },
            "reported_yoy": {
                "columns": [
                    "to_start",
                    "to_end",
                    "metric",
                    "from_start",
                    "from_end",
                    "from_value",
                    "difference",
                    "rate",
                    "margin_points",
                    "sign_change",
                    "reason",
                    *annotations,
                    *(("prior_evidence_status",) if show_prior_issue else ()),
                ],
                "to_values_ref": (
                    "reported_cash_flow.rows for operating_cash_flow, reported.rows otherwise; "
                    + ("by target_cohort" if growth.cohort_bound else "by period_start/period_end")
                    + " and metric column"
                ),
                "rows": changes,
            },
            "latest_observations": latest_observations,
            "reported_cash_flow": {
                "measurement": "reported_FY_or_year_to_date_not_single_quarter",
                "columns": ["operating_cash_flow"],
                "units": {"operating_cash_flow": result.metric_units.get("operating_cash_flow")},
                "rows": cash_flow_rows,
            },
            "documents": {ref: source.model_dump(mode="json") for source, ref in documents.items()},
            "other_measurements_ref": "full_result_ref: periods.observations and changes",
        },
    )
