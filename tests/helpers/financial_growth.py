"""候補抽出・研究接続で共有する四半期・通期・比較財務の合成入力。"""

from datetime import UTC, date, datetime

from baibai_engine.machine_analysis.generation.contracts import (
    GeneratedModel,
    GenerationMetadata,
    InputSnapshot,
)
from baibai_engine.machine_analysis.models.company_growth.models import (
    COHORT_COMPARISON_REVISION,
    Change,
    CompanyGrowth,
    Observation,
    PeriodState,
    SourceDocument,
    Value,
)
from tests.helpers.model_generation import fixture_plan


def metadata(stocks=("1234",)):
    return GenerationMetadata(
        schema_version=2,
        subject_plan=fixture_plan(stocks=stocks),
        generation_id="synthetic-fixed-generation",
        as_of=date(2026, 11, 13),
        evaluation_time=datetime(2026, 11, 14, 8, 41, tzinfo=UTC),
        inputs={"market": InputSnapshot(kind="lake_release", reference="fixed", sha256="a" * 64)},
    )


def observation(measurement, start, end, metrics):
    return Observation(
        period_start=date.fromisoformat(start),
        period_end=date.fromisoformat(end),
        measurement=measurement,
        statement_basis="consolidated",
        accounting_standard="JP",
        period_status="available",
        metrics={
            name: Value(
                value=value,
                documents=(
                    SourceDocument(
                        disclosure_number="synthetic",
                        disclosed_at=date(2026, 10, 30),
                        disclosed_time="15:00:00",
                        document_type="FinancialStatements_Consolidated_JP",
                    ),
                ),
            )
            for name, value in metrics.items()
        },
    )


def payloads():
    metrics = {"sales": 1000.0, "operating_profit": 100.0, "operating_margin": 0.1}
    prior_cohort = (date(2025, 9, 30), 1, date(2025, 12, 31), date(2025, 1, 1), 3)
    current_cohort = (date(2026, 9, 30), 1, date(2026, 12, 31), date(2026, 1, 1), 3)
    prior_metrics = {"sales": 900.0, "operating_profit": 80.0, "operating_margin": 0.08}
    growth = CompanyGrowth(
        ticker="1234",
        calculation_method=COHORT_COMPARISON_REVISION,
        status="available",
        requested_start=None,
        requested_end=date(2026, 11, 13),
        periods=(
            PeriodState(
                cohort=prior_cohort,
                fiscal_period="3Q",
                fiscal_year_end=date(2025, 12, 31),
                period_start=date(2025, 1, 1),
                period_end=date(2025, 9, 30),
                observations=(
                    observation("quarter", "2025-07-01", "2025-09-30", prior_metrics),
                    observation("annual_ttm", "2024-10-01", "2025-09-30", prior_metrics),
                ),
            ),
            PeriodState(
                cohort=current_cohort,
                fiscal_period="3Q",
                fiscal_year_end=date(2026, 12, 31),
                period_start=date(2026, 1, 1),
                period_end=date(2026, 9, 30),
                observations=(
                    observation("quarter", "2026-07-01", "2026-09-30", metrics),
                    observation("annual_ttm", "2025-10-01", "2026-09-30", metrics),
                    observation("reported", "2026-01-01", "2026-09-30", metrics),
                    observation("balance", "2026-09-30", "2026-09-30", {"net_assets": 500.0}),
                ),
            ),
        ),
        changes=tuple(
            Change(
                metric=metric,
                measurement="quarter",
                comparison="year_over_year",
                target_cohort=current_cohort,
                native_prior_cohorts=(prior_cohort,),
                from_start=date(2025, 7, 1),
                from_end=date(2025, 9, 30),
                to_start=date(2026, 7, 1),
                to_end=date(2026, 9, 30),
                from_value=before,
                to_value=after,
                difference=after - before,
            )
            for metric, before, after in (
                ("sales", 900.0, 1000.0),
                ("operating_profit", 80.0, 100.0),
                ("operating_margin", 0.08, 0.1),
            )
        ),
    ).model_dump(mode="json")
    return {
        "company_growth": growth,
        "company_financials": {
            "financial": {"cash": 50.0, "debt": None, "fcf_ttm": -20.0},
        },
    }


def models(data):
    return tuple(
        GeneratedModel(model_id=key, subject="1234", calculation_revision="test-v1", payload=value)
        for key, value in data.items()
    )


def current(data, measurement):
    return next(
        item
        for item in data["company_growth"]["periods"][-1]["observations"]
        if item["measurement"] == measurement
    )


def change(data, metric):
    return next(item for item in data["company_growth"]["changes"] if item["metric"] == metric)


def prior_observation(data, measurement):
    return next(
        item
        for item in data["company_growth"]["periods"][0]["observations"]
        if item["measurement"] == measurement
    )


def set_quarter_comparison(data, metric, *, before, after, **recorded):
    prior_observation(data, "quarter")["metrics"][metric]["value"] = before
    current(data, "quarter")["metrics"][metric]["value"] = after
    change(data, metric).update(
        from_value=before, to_value=after, difference=after - before, **recorded
    )
