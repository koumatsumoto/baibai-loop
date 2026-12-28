"""最新のPDF組替比較を既存の状態・変化へ接続し、過去文書を改変しない。"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import timedelta
from decimal import Decimal
from typing import Literal

from baibai_engine.machine_analysis.models.company_growth.calculations import (
    _AMOUNT_FIELDS,
    _change_amounts,
    _margin,
    _missing_change_reason,
    native_comparison_priors,
)
from baibai_engine.machine_analysis.models.company_growth.models import (
    Change,
    Measurement,
    Metric,
    Observation,
    PeriodState,
    SourceDocument,
    Value,
)
from baibai_engine.machine_analysis.observations.financials.financial_documents import (
    accounting_period_identity,
    accounting_standard,
    statement_basis,
)
from baibai_engine.machine_analysis.observations.financials.financial_periods import (
    is_annual_period,
)
from baibai_engine.machine_analysis.observations.financials.jquants_models import (
    JQuantsFinancialSummary,
)
from baibai_engine.machine_analysis.observations.financials.pdf_selection import (
    PdfFinancialSelection,
)
from baibai_engine.machine_analysis.observations.financials.pdf_statements import (
    Metric as PdfMetric,
)
from baibai_engine.machine_analysis.observations.financials.pdf_statements import PdfStatement

_INCOME_METRICS: tuple[PdfMetric, ...] = ("sales", "operating_profit", "parent_profit")
_PRESENTATION_METRICS: tuple[Metric, ...] = ("sales", "operating_profit", "operating_margin")


def _source(item: PdfStatement) -> SourceDocument:
    assert item.published_on is not None
    return SourceDocument(
        disclosure_number=item.disclosure_number,
        disclosed_at=item.published_on,
        disclosed_time=None,
        document_type="PDFDisplayAnnualReference_Consolidated_JP"
        if item.annual_reference
        else f"PDFDisplayFinancialStatements_Consolidated_{item.accounting_standard}",
        source_url=item.source_url,
        source_sha256=item.source_sha256,
    )


def _metrics(
    amounts: Mapping[PdfMetric, int],
    sources: tuple[SourceDocument, ...],
    reason: str | None = None,
    *,
    sector: str | None = None,
    precision: Literal[
        "published_display_amounts",
        "derived_from_truncated_display_amounts",
        "derived_from_display_amounts_rounding_unspecified",
    ] = ("published_display_amounts"),
) -> dict[Metric, Value]:
    result: dict[Metric, Value] = {
        metric: Value(
            value=amounts.get(metric),
            reason=reason,
            documents=sources,
            precision=precision,
        )
        for metric in _INCOME_METRICS
    }
    _margin(result, sector)
    if result["operating_margin"].value is not None:
        result["operating_margin"] = result["operating_margin"].model_copy(
            update={
                "precision": precision
                if precision != "published_display_amounts"
                else "derived_from_truncated_display_amounts"
            }
        )
    return result


def _presentation_quarter_metrics(
    selected: PdfFinancialSelection, *, prior: bool, sector: str | None = None
) -> dict[Metric, Value]:
    current, predecessor = selected.current, selected.quarter_predecessor
    if (
        current is None
        or predecessor is None
        or current.income_presentation is None
        or predecessor.income_presentation is None
    ):
        return {}

    # Only the reclassified lines and their dependent margin are replaced.
    def amounts(item: PdfStatement) -> dict[PdfMetric, int]:
        return {pair.metric: (pair.comparative if prior else pair.current) for pair in item.pairs}

    cumulative, first = amounts(current), amounts(predecessor)
    difference: dict[PdfMetric, int] = {
        metric: (value - first[metric]) * 1_000_000
        for metric, value in cumulative.items()
        if metric in {"sales", "operating_profit"} and metric in first
    }
    metrics = _metrics(
        difference,
        (_source(current), _source(predecessor)),
        sector=sector,
        precision="derived_from_truncated_display_amounts",
    )
    return {metric: metrics[metric] for metric in _PRESENTATION_METRICS}


def _native_target(
    states: Sequence[PeriodState], native_anchor: JQuantsFinancialSummary | None
) -> PeriodState | None:
    if native_anchor is None:
        return None
    key = accounting_period_identity(native_anchor)
    basis, standard = statement_basis(native_anchor), accounting_standard(native_anchor)
    if basis not in {"consolidated", "nonconsolidated"} or standard is None:
        return None
    return next(
        (
            state
            for state in states
            if state.cohort == key
            and (state.period_start, state.period_end)
            == (native_anchor.period_start, native_anchor.period_end)
            and all(
                item.statement_basis == basis and item.accounting_standard == standard
                for item in state.observations
            )
        ),
        None,
    )


def _annual_pdf_precedes_retained_income(
    target: PeriodState, current: PdfStatement, native_anchor: JQuantsFinancialSummary
) -> bool:
    # A whole fiscal year has no other TTM operands. An interim PDF is a
    # different case: switching only the current column can mix revision bases.
    if not _statement_comparison_measurement(current, "annual_ttm"):
        return False
    return any(
        source.disclosed_at > native_anchor.disclosed_at
        for observation in target.observations
        if observation.measurement == "reported"
        for metric in _INCOME_METRICS
        if (amount := observation.metrics.get(metric)) is not None
        for source in amount.documents
    )


def _conflicting_annual_income(target: PeriodState, current: PdfStatement) -> dict[Metric, str]:
    if not _statement_comparison_measurement(current, "annual_ttm"):
        return {}
    return {
        metric: field
        for observation in target.observations
        if observation.measurement == "reported"
        for metric, field in _AMOUNT_FIELDS
        if (value := observation.metrics.get(metric)) is not None
        and value.reason == "conflicting_revisions"
    }


def _including_dependent_margin(metrics: set[Metric]) -> set[Metric]:
    return metrics | {"operating_margin"} if metrics & {"sales", "operating_profit"} else metrics


def _later_annual_conflicts(
    target: PeriodState,
    current: PdfStatement,
    native_anchor: JQuantsFinancialSummary,
    documents: Sequence[JQuantsFinancialSummary],
) -> set[Metric]:
    conflicts = _conflicting_annual_income(target, current)
    if not conflicts:
        return set()
    # 欠測理由はnativeの判定を使う。同じ科目の後発候補があるかだけ原本で照合し、
    # 最新のPDFが補える、より古いnativeの矛盾まで塞がない。
    return _including_dependent_margin(
        {
            metric
            for row in documents
            if row.disclosed_at > native_anchor.disclosed_at
            and row.ticker == native_anchor.ticker
            and accounting_period_identity(row) == target.cohort
            for metric, field in conflicts.items()
            if getattr(row, field) is not None or field in row.unresolved_actual_fields
        }
    )


def apply_pdf_periods(
    states: Sequence[PeriodState],
    selected: PdfFinancialSelection | None,
    *,
    native_anchor: JQuantsFinancialSummary | None,
    documents: Sequence[JQuantsFinancialSummary],
    sector: str | None,
) -> tuple[PeriodState, ...]:
    if selected is None or (target := _native_target(states, native_anchor)) is None:
        return tuple(states)
    if selected.current is None:
        if not selected.blocks_summary_ttm_fallback:
            return tuple(states)
        return tuple(
            state.model_copy(
                update={
                    "observations": tuple(
                        observation.model_copy(
                            update={
                                "metrics": {
                                    metric: Value(reason=selected.reason)
                                    if metric
                                    in {
                                        "sales",
                                        "operating_profit",
                                        "parent_profit",
                                        "operating_margin",
                                    }
                                    else value
                                    for metric, value in observation.metrics.items()
                                }
                            }
                        )
                        if observation.measurement == "annual_ttm"
                        else observation
                        for observation in state.observations
                    )
                }
            )
            if state is target
            and (state.period_start, state.period_end)
            == (selected.period_start, selected.period_end)
            else state
            for state in states
        )
    current = selected.current
    assert native_anchor is not None
    if _annual_pdf_precedes_retained_income(target, current, native_anchor):
        return tuple(states)
    assert current.current_start is not None
    assert current.current_end is not None
    sources = (_source(current),) + ((_source(selected.annual),) if selected.annual else ())
    annual_metrics = _metrics(
        selected.amounts_yen,
        sources,
        selected.reason,
        sector=sector,
        precision=selected.precision,
    )
    reported_metrics = _metrics(
        {pair.metric: pair.current * 1_000_000 for pair in current.pairs},
        (_source(current),),
        sector=sector,
    )
    if current.income_presentation is not None:
        del reported_metrics["parent_profit"]
    if selected.native_parent_profit_unchanged:
        del annual_metrics["parent_profit"]
    quarter_metrics = _presentation_quarter_metrics(selected, prior=False, sector=sector)
    for metric in _later_annual_conflicts(target, current, native_anchor, documents):
        del annual_metrics[metric]
        del reported_metrics[metric]
    result = []
    for state in states:
        if state is not target or (state.period_start, state.period_end) != (
            current.current_start,
            current.current_end,
        ):
            result.append(state)
            continue
        observations = []
        for observation in state.observations:
            if (
                observation.statement_basis != current.statement_basis
                or observation.accounting_standard != current.accounting_standard
            ):
                observations.append(observation)
                continue
            metrics = dict(observation.metrics)
            if observation.measurement == "annual_ttm":
                metrics.update(annual_metrics)
                if not selected.native_parent_profit_unchanged:
                    observation = observation.model_copy(
                        update={
                            "period_start": selected.period_start or observation.period_start,
                            "period_status": "available"
                            if selected.status == "available"
                            else "matching_period_not_observed",
                        }
                    )
            elif observation.measurement == "reported" or (
                observation.measurement == "quarter"
                and state.fiscal_period == "1Q"
                and (observation.period_start, observation.period_end)
                == (current.current_start, current.current_end)
            ):
                metrics.update(reported_metrics)
            elif (
                observation.measurement == "quarter"
                and state.fiscal_period == "2Q"
                and selected.quarter_predecessor is not None
                and selected.quarter_predecessor.current_end is not None
                and (observation.period_start, observation.period_end)
                == (
                    selected.quarter_predecessor.current_end + timedelta(days=1),
                    current.current_end,
                )
            ):
                metrics.update(quarter_metrics)
            observations.append(observation.model_copy(update={"metrics": metrics}))
        result.append(state.model_copy(update={"observations": tuple(observations)}))
    return tuple(result)


def apply_pdf_changes(
    changes: Sequence[Change],
    selected: PdfFinancialSelection | None,
    *,
    states: Sequence[PeriodState],
    native_anchor: JQuantsFinancialSummary | None,
    sector: str | None,
) -> tuple[Change, ...]:
    if selected is None or (target := _native_target(states, native_anchor)) is None:
        return tuple(changes)
    assert native_anchor is not None
    current = selected.current
    superseded = current is not None and _annual_pdf_precedes_retained_income(
        target, current, native_anchor
    )
    if superseded or not selected.comparative_verified:
        return _unverified_annual_comparative(
            changes, selected, states, target, superseded=superseded
        )
    if current is None:
        if not selected.blocks_summary_ttm_fallback:
            return tuple(changes)
        return tuple(
            change.model_copy(
                update=_change_amounts(change.metric, None, change.to_value, reason=selected.reason)
            )
            if change.target_cohort == target.cohort
            and (change.to_start, change.to_end) == (selected.period_start, selected.period_end)
            and change.measurement in {"reported", "quarter"}
            and change.metric in {"sales", "operating_profit", "parent_profit", "operating_margin"}
            else change
            for change in changes
        )
    assert current.current_start is not None
    assert current.current_end is not None
    if not _target_matches_statement(target, current):
        return tuple(changes)
    # apply_pdf_periods has already resolved which native conflicts the PDF could fill.
    blocked = _including_dependent_margin(set(_conflicting_annual_income(target, current)))
    before = {pair.metric: pair.comparative * 1_000_000 for pair in current.pairs}
    after = {pair.metric: pair.current * 1_000_000 for pair in current.pairs}
    prior_metrics = _metrics(before, (_source(current),), sector=sector)
    current_metrics = _metrics(after, (_source(current),), sector=sector)
    if current.income_presentation is not None:
        del prior_metrics["parent_profit"]
        del current_metrics["parent_profit"]
    quarter_prior = _presentation_quarter_metrics(selected, prior=True, sector=sector)
    quarter_current = _presentation_quarter_metrics(selected, prior=False, sector=sector)
    predecessor = selected.quarter_predecessor
    result = []
    for change in changes:
        if (
            predecessor is not None
            and predecessor.current_end is not None
            and predecessor.comparative_end is not None
            and change.target_cohort == target.cohort
            and change.measurement == "quarter"
            and (change.to_start, change.to_end)
            == (predecessor.current_end + timedelta(days=1), current.current_end)
            and change.metric in quarter_current
        ):
            prior, value = quarter_prior[change.metric], quarter_current[change.metric]
            reason = (
                _missing_change_reason(value, prior)
                if prior.value is None or value.value is None
                else None
            )
            result.append(
                change.model_copy(
                    update={
                        "from_start": predecessor.comparative_end + timedelta(days=1),
                        "from_end": current.comparative_end,
                        **_change_amounts(change.metric, prior.value, value.value, reason=reason),
                        "precision": "derived_from_truncated_display_amounts",
                        "source_sha256": current.source_sha256,
                        "native_prior_cohorts": (),
                    }
                )
            )
            continue
        if (
            change.target_cohort != target.cohort
            or change.to_start != current.current_start
            or change.to_end != current.current_end
            or not _statement_comparison_measurement(current, change.measurement)
            or change.metric not in current_metrics
            or change.metric in blocked
            or (
                change.measurement == "quarter"
                and (
                    target.fiscal_period != "1Q"
                    or (current.current_end - current.current_start).days > 100
                )
            )
        ):
            result.append(change)
            continue
        prior, value = prior_metrics[change.metric], current_metrics[change.metric]
        reason = (
            _missing_change_reason(value, prior)
            if prior.value is None or value.value is None
            else None
        )
        result.append(
            change.model_copy(
                update={
                    "from_start": current.comparative_start,
                    "from_end": current.comparative_end,
                    **_change_amounts(change.metric, prior.value, value.value, reason=reason),
                    "precision": "derived_from_truncated_display_amounts",
                    "source_sha256": current.source_sha256,
                    "native_prior_cohorts": (),
                }
            )
        )
    return tuple(result)


def _unverified_annual_comparative(
    changes: Sequence[Change],
    selected: PdfFinancialSelection,
    states: Sequence[PeriodState],
    target: PeriodState,
    *,
    superseded: bool,
) -> tuple[Change, ...]:
    current = selected.current
    if (
        current is None
        or selected.status != "available"
        or (
            not superseded
            and selected.annual_revision_basis != "latest_reconfirmed_unchanged_amounts"
        )
        or not _statement_comparison_measurement(current, "annual_ttm")
        or not _target_matches_statement(target, current)
    ):
        return tuple(changes)
    before = {pair.metric: pair.comparative * 1_000_000 for pair in current.pairs}
    matching = [
        (index, change)
        for index, change in enumerate(changes)
        if change.target_cohort == target.cohort
        and change.measurement in {"reported", "annual_ttm"}
        and (change.to_start, change.to_end) == (current.current_start, current.current_end)
        and (change.from_start, change.from_end)
        == (current.comparative_start, current.comparative_end)
        and change.reason in {None, "nonpositive_base"}
    ]
    # 旧資料の当期額を使わなくても、組替欄と矛盾する旧native前年額は復活させない。
    # 丸め一単位内は確定矛盾にしない。
    affected = {
        index
        for index, change in matching
        if change.metric in before
        and change.from_value is not None
        and abs(Decimal(str(change.from_value)) - before[change.metric]) > 1_000_000
        and _prior_predates_pdf(change, current, states)
    }
    margin_measurements = {
        change.measurement
        for index, change in matching
        if index in affected and change.metric in {"sales", "operating_profit"}
    }
    affected.update(
        index
        for index, change in matching
        if change.metric == "operating_margin" and change.measurement in margin_measurements
    )
    return tuple(
        change.model_copy(
            update=_change_amounts(
                change.metric,
                None,
                change.to_value,
                reason="restated_comparative_unverified_after_revision",
            )
        )
        if index in affected
        else change
        for index, change in enumerate(changes)
    )


def _prior_predates_pdf(
    change: Change, current: PdfStatement, states: Sequence[PeriodState]
) -> bool:
    priors = native_comparison_priors(states, change)
    # 後発の前年訂正を古いPDFで否定しない。同日の前後もPDFの日付から推測しない。
    return (
        current.published_on is not None
        and bool(priors)
        and all(
            (value := observation.metrics.get(change.metric)) is not None
            and value.value == change.from_value
            and value.documents
            and all(source.disclosed_at < current.published_on for source in value.documents)
            for observation in priors
        )
    )


def _target_matches_statement(target: PeriodState, current: PdfStatement) -> bool:
    return all(
        item.statement_basis == current.statement_basis
        and item.accounting_standard == current.accounting_standard
        for item in target.observations
    )


def _statement_comparison_measurement(current: PdfStatement, measurement: Measurement) -> bool:
    if measurement == "annual_ttm":
        # 年度そのものの窓だけ。同じFYを旧nativeの前年値へ戻して増減を反転させない。
        return (
            current.current_start is not None
            and current.current_end is not None
            and is_annual_period(current.current_start, current.current_end)
        )
    return measurement in {"reported", "quarter"}


def pdf_comparison_prior(
    selected: PdfFinancialSelection | None, observation: Observation, change: Change
) -> Observation | None:
    if selected is None or selected.current is None:
        return None
    current = selected.current
    predecessor = selected.quarter_predecessor
    if (
        change.measurement == "quarter"
        and predecessor is not None
        and predecessor.current_end is not None
        and predecessor.comparative_end is not None
        and change.source_sha256 == current.source_sha256
        and (change.from_start, change.from_end)
        == (predecessor.comparative_end + timedelta(days=1), current.comparative_end)
        and (change.to_start, change.to_end)
        == (predecessor.current_end + timedelta(days=1), current.current_end)
        and change.metric in _PRESENTATION_METRICS
    ):
        pair_metrics = _presentation_quarter_metrics(selected, prior=True)
        actual = _presentation_quarter_metrics(selected, prior=False)
        if not pair_metrics or not actual or current.comparative_end is None:
            return None
        if change.metric == "operating_margin":
            # The owned current observations already establish applicability; reconstruct
            # the ratio from the same displayed sales/OP and their exact two documents.
            for values in (pair_metrics, actual):
                sales, profit = values["sales"], values["operating_profit"]
                if sales.value is None or sales.value <= 0 or profit.value is None:
                    return None
                values["operating_margin"] = sales.model_copy(
                    update={"value": profit.value / sales.value}
                )
        if (
            pair_metrics[change.metric].value != change.from_value
            or actual[change.metric].value != change.to_value
            or observation.metrics.get(change.metric) != actual[change.metric]
        ):
            return None
        return observation.model_copy(
            update={
                "period_start": predecessor.comparative_end + timedelta(days=1),
                "period_end": current.comparative_end,
                "metrics": pair_metrics,
            }
        )
    if (
        change.source_sha256 != current.source_sha256
        or (change.from_start, change.from_end)
        != (current.comparative_start, current.comparative_end)
        or (change.to_start, change.to_end) != (current.current_start, current.current_end)
        or not _statement_comparison_measurement(current, change.measurement)
        or current.comparative_start is None
        or current.comparative_end is None
    ):
        return None
    # The saved change is sourced from this same statement's restated prior column.
    source = (_source(current),)
    metrics: dict[Metric, Value] = {
        pair.metric: Value(
            value=pair.comparative * 1_000_000,
            documents=source,
            precision="published_display_amounts",
        )
        for pair in current.pairs
    }
    if change.metric == "operating_margin":
        # The PDF reports amounts; the growth calculation owns margin applicability and value.
        metrics["operating_margin"] = (
            Value(
                value=change.from_value,
                documents=source,
                precision="derived_from_truncated_display_amounts"
                if current.rounding == "truncate_below_unit"
                else "derived_from_display_amounts_rounding_unspecified",
            )
            if change.from_value is not None
            else Value(reason=change.reason)
        )
    return observation.model_copy(
        update={
            "period_start": current.comparative_start,
            "period_end": current.comparative_end,
            "metrics": metrics,
        }
    )
