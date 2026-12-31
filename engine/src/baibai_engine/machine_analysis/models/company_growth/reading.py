"""保存済み成長モデルの期間・比較・出所を読む。候補政策や再計算は持たない。"""

from __future__ import annotations

from datetime import date
from typing import cast

from pydantic import JsonValue

from baibai_engine.machine_analysis.models.company_growth.calculations import (
    native_comparison_priors,
)
from baibai_engine.machine_analysis.models.company_growth.models import (
    Change,
    CompanyGrowth,
    Measurement,
    Metric,
    Observation,
    PeriodState,
)
from baibai_engine.machine_analysis.models.company_growth.pdf_selection import (
    pdf_comparison_prior,
)


class CompanyGrowthReader:
    def __init__(self, payload: dict[str, JsonValue] | None) -> None:
        self.model = CompanyGrowth.model_validate(payload) if payload is not None else None
        self._payload = payload if payload is not None else {}
        self._last_comparisons: tuple[Observation, tuple[Change, ...]] | None = None

    @property
    def latest_period(self) -> PeriodState | None:
        # Keep accounting_period_identity order, including tied period ends.
        return self.model.periods[-1] if self.model is not None and self.model.periods else None

    @staticmethod
    def observation(state: PeriodState | None, measurement: Measurement) -> Observation | None:
        if state is None:
            return None
        return next(
            (item for item in reversed(state.observations) if item.measurement == measurement),
            None,
        )

    @property
    def latest_full_fy(self) -> Observation | None:
        if self.model is None:
            return None
        # Fix the latest FY before reading values; never search backwards for a good year.
        state = next(
            (item for item in reversed(self.model.periods) if item.fiscal_period == "FY"),
            None,
        )
        reported = self.observation(state, "reported")
        annual = self.observation(state, "annual_ttm")
        # Interval construction already verified the approximately-one-year span.
        if (
            state is not None
            and annual is not None
            and reported is not None
            and annual.period_start == reported.period_start
            and annual.period_end == reported.period_end == state.fiscal_year_end
            and annual.statement_basis in {"consolidated", "nonconsolidated"}
        ):
            return annual
        return None

    def _comparisons_for(self, observation: Observation) -> tuple[Change, ...]:
        if self.model is None:
            return ()
        targets = {
            (state.cohort, item.measurement, item.period_start, item.period_end)
            for state in self.model.periods
            if state.cohort is not None
            for item in state.observations
            if item is observation
        }
        return tuple(
            item
            for item in self.model.changes
            if (item.target_cohort, item.measurement, item.to_start, item.to_end) in targets
            and item.native_prior_cohorts is not None
            and (
                not item.native_prior_cohorts
                if item.source_sha256 is not None
                else item.difference is None or len(item.native_prior_cohorts) == 1
            )
        )

    def year_over_year(self, observation: Observation | None, metric: Metric) -> tuple[Change, ...]:
        if observation is None:
            return ()
        # Growth and price paths inspect several metrics on the same quarter. Reuse only
        # the owned comparisons, not their values or each path's disclosure cutoff.
        last = self._last_comparisons
        if last is None or last[0] is not observation:
            last = observation, self._comparisons_for(observation)
            self._last_comparisons = last
        return tuple(
            item
            for item in last[1]
            if item.metric == metric
            # A decoder default is not an explicitly saved comparison observation.
            and "comparison" in item.model_fields_set
        )

    def comparison_prior(self, observation: Observation, change: Change) -> tuple[Observation, ...]:
        if self.model is None:
            return ()
        if not any(saved is change for saved in self.year_over_year(observation, change.metric)):
            return ()
        if change.source_sha256 is not None:
            selected = self.model.pdf_selection
            if (
                selected is None
                or selected.current is None
                or not selected.comparative_verified
                or selected.current.statement_basis != observation.statement_basis
                or selected.current.accounting_standard is None
                or selected.current.accounting_standard != observation.accounting_standard
            ):
                return ()
            prior = pdf_comparison_prior(selected, observation, change)
            return (prior,) if prior is not None else ()
        priors = native_comparison_priors(self.model.periods, change)
        return (
            priors
            if observation.statement_basis in {"consolidated", "nonconsolidated"}
            and observation.accounting_standard is not None
            and all(
                item.statement_basis == observation.statement_basis
                and item.accounting_standard == observation.accounting_standard
                for item in priors
            )
            else ()
        )

    def saved_change(self, change: Change) -> dict[str, JsonValue]:
        if self.model is not None:
            saved = cast(list[dict[str, JsonValue]], self._payload.get("changes", []))
            for item, raw in zip(self.model.changes, saved, strict=True):
                if item is change:
                    return raw
        raise ValueError("comparison does not belong to this saved growth model")


def metric_value(
    observation: Observation | None, metric: Metric, *, disclosed_by: date | None = None
) -> float | None:
    value = observation.metrics.get(metric) if observation is not None else None
    if value is None:
        return None
    # Retrospective reads are deliberate. Callers explicitly choose a disclosure cutoff;
    # neither the observation's measurement nor its period implies one.
    if disclosed_by is not None and (
        not value.documents
        or any(document.disclosed_at > disclosed_by for document in value.documents)
    ):
        return None
    return value.value


def same_comparison_endpoints(left: dict[str, JsonValue], right: dict[str, JsonValue]) -> bool:
    """二つの保存比較が同じ当期・比較元を指すか。額から対応を作らない。"""
    if not all(
        left.get(key) is not None and left[key] == right.get(key)
        for key in ("from_start", "from_end", "to_start", "to_end")
    ):
        return False
    if (
        left.get("target_cohort") is None
        or left["target_cohort"] != right.get("target_cohort")
        or left.get("measurement") != right.get("measurement")
    ):
        return False
    left_pdf, right_pdf = left.get("source_sha256"), right.get("source_sha256")
    if left_pdf is not None or right_pdf is not None:
        return left_pdf is not None and left_pdf == right_pdf
    native = left.get("native_prior_cohorts")
    return (
        isinstance(native, list)
        and len(native) == 1
        and native == right.get("native_prior_cohorts")
    )
