"""保存観測を同じcutoffで束ねる履歴入力。比較や評価はモデル側が所有する。"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date, datetime

from pydantic import AwareDatetime, Field

from baibai_engine.machine_analysis.observations.external_assessments.models import (
    AnalystForecastObservation,
    AnalystRatingObservation,
    FrozenModel,
    ModelValuationObservation,
    QuantsScoreObservation,
)


class ModelValuationHistory(FrozenModel):
    latest: ModelValuationObservation | None = None
    previous: ModelValuationObservation | None = None


def latest_monex(series: Iterable[ModelValuationHistory]) -> ModelValuationObservation | None:
    rows = [
        item.latest
        for item in series
        if item.latest is not None and item.latest.distributor == "monex"
    ]
    return rows[0] if len(rows) == 1 else None


class AnalystRatingHistory(FrozenModel):
    latest: AnalystRatingObservation | None = None
    previous: AnalystRatingObservation | None = None


class QuantsScoreHistory(FrozenModel):
    latest: QuantsScoreObservation | None = None
    previous: QuantsScoreObservation | None = None


class AnalystForecastHistory(FrozenModel):
    latest: AnalystForecastObservation | None = None
    previous: AnalystForecastObservation | None = None


class MonexGenerationWindow(FrozenModel):
    """Monex receipts must meet both the JST model day and the real input clock."""

    as_of: date
    received_through: AwareDatetime


class ObservationHistory(FrozenModel):
    ticker: str
    cutoff: datetime
    monex_generation_window: MonexGenerationWindow | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    model_valuations: tuple[ModelValuationHistory, ...] = ()
    quants_scores: tuple[QuantsScoreHistory, ...] = ()
