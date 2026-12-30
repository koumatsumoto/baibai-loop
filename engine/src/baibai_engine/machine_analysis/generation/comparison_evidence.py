"""既に取得済みのserving世代から、原本比較・参照EPSの任意seedだけを逐次読む。"""

from __future__ import annotations

import sqlite3
import zlib
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

from pydantic import JsonValue

from baibai_engine.machine_analysis.generation.contracts import GeneratedModel, InputSnapshot
from baibai_engine.machine_analysis.generation.query import stream_generation_subjects
from baibai_engine.machine_analysis.models.external_assessment.models import (
    MONEX_DAY_PAIR_METHOD_VERSION,
    ExternalAssessment,
)
from baibai_engine.machine_analysis.observations.external_assessments.history import latest_monex
from baibai_engine.machine_analysis.observations.external_assessments.monex_generation import (
    MonexEPSSeed,
)


@dataclass(frozen=True, slots=True)
class SavedComparisonEvidence:
    """原本や新たなcacheではない。callerが固定した前回公開releaseの任意読取。"""

    market: InputSnapshot
    runs: Path
    retained_equity_through: date | None = None

    def observations(
        self,
        *,
        tickers: Sequence[str],
        known_at: datetime,
        monex_seeds: dict[str, MonexEPSSeed] | None = None,
    ) -> Iterator[dict[str, JsonValue]]:
        if self.market.kind != "lake_release" or not self.runs.is_file():
            return
        generation_id = f"models-{self.market.reference}"
        through = self.retained_equity_through if monex_seeds is not None else None
        # The existing prior-model stream also carries projected EPS receipts only when the
        # caller's already-checked retained raw prefix covers their receipt day.
        model_ids = (
            ("company_financials", "external_assessment")
            if through is not None
            else ("company_financials",)
        )
        try:
            with stream_generation_subjects(
                generation_id,
                subjects=tickers,
                model_ids=model_ids,
                path=self.runs,
            ) as saved:
                if saved is None:
                    return
                metadata, companies = saved
                # The run date is not a filing date. The current L1 reader selects
                # eligible filings and verifies their identity and source bytes.
                if (
                    metadata.generation_id != generation_id
                    or metadata.inputs.get("market") != self.market
                    or metadata.evaluation_time > known_at
                ):
                    return
                for ticker, models in companies:
                    for model in models:
                        if model.model_id == "external_assessment":
                            assert monex_seeds is not None
                            assert through is not None
                            seed = _observed_monex_seed(
                                model, evaluated_at=metadata.evaluation_time, through=through
                            )
                            if seed is not None:
                                monex_seeds[ticker] = seed
                            continue
                        financial = model.payload.get("financial")
                        reported = (
                            financial.get("reported_comparisons")
                            if isinstance(financial, dict)
                            else None
                        )
                        if not isinstance(reported, list):
                            continue
                        for item in reported:
                            observation = (
                                item.get("observation") if isinstance(item, dict) else None
                            )
                            if (
                                isinstance(observation, dict)
                                and observation.get("ticker") == ticker
                            ):
                                yield observation
        except (OSError, EOFError, ValueError, RuntimeError, sqlite3.Error, zlib.error):
            # Missing/legacy/damaged optional L2 never blocks regeneration from L1.
            return


def _observed_monex_seed(
    model: GeneratedModel, *, evaluated_at: datetime, through: date
) -> MonexEPSSeed | None:
    if (
        model.calculation_revision != MONEX_DAY_PAIR_METHOD_VERSION
        or model.payload.get("monex_fiscal_eps") is None
    ):
        return None
    try:
        observed = ExternalAssessment.model_validate(model.payload)
    except ValueError:
        return None
    receipt = observed.monex_fiscal_eps
    if (
        receipt is None
        or observed.method_version != MONEX_DAY_PAIR_METHOD_VERSION
        or observed.ticker != model.subject
        or observed.evaluated_at != evaluated_at
        or receipt.received_at_utc.utcoffset() != timedelta(0)
        or receipt.received_at_utc.date() > through
    ):
        return None
    prices = latest_monex(item.inputs for item in observed.model_valuations)
    return MonexEPSSeed(prices, receipt) if prices is not None else None
