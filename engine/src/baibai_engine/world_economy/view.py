"""The independently versioned, authenticated world observation read model."""

from __future__ import annotations

import json
from collections import defaultdict
from datetime import date
from hashlib import sha256
from typing import Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from baibai_engine.machine_analysis.observations.world_economy.contracts import (
    Digest,
    WorldArea,
    WorldCapitalFlow,
    WorldObservation,
    WorldPolicyEvent,
    WorldReceipt,
    WorldTicObservation,
    WorldTradeIndex,
    WorldTradeObservation,
    previous_quarter,
    quarter_start,
)
from baibai_engine.machine_analysis.observations.world_economy.fx import (
    FX_HISTORY_MONTHS,
    WorldFxFrame,
)
from baibai_engine.machine_analysis.observations.world_economy.profile import (
    PILOT_AREAS,
    WORLD_AREAS,
)
from baibai_engine.primitives.dates import add_months_clamped
from baibai_engine.primitives.json import canonical_json, unique_json_object
from baibai_engine.strategy_lab.market_observation import MarketObservation

# World retains a bounded history of observations and their source receipts,
# rather than a small coordination JSON marker. All fixed readers share this limit.
WORLD_VIEW_MAX_BYTES = 8 * 1024 * 1024


def default_quarter(rows: tuple[WorldObservation, ...], *, as_of: date) -> date:
    """Latest quarter with a meaningful pilot comparison, not a country rank."""
    coverage: dict[date, set[str]] = defaultdict(set)
    for row in rows:
        if row.metric == "real_gdp_qoq" and row.status == "observed" and row.period_end <= as_of:
            coverage[row.period_start].add(row.area_id)
    ready = [period for period, areas in coverage.items() if len(areas & PILOT_AREAS) >= 4]
    if ready:
        return max(ready)
    # An incomplete pilot remains visible and honestly incomplete, rather than
    # silently substituting another metric or a later unobserved quarter.
    return max(coverage, default=previous_quarter(quarter_start(as_of)))


class WorldContent(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        allow_inf_nan=False,
        json_schema_serialization_defaults_required=True,
    )

    schema_version: Literal[1] = 1
    common_quarter: date
    capital_common_quarter: date | None
    areas: tuple[WorldArea, ...]
    macro: tuple[WorldObservation, ...]
    capital: tuple[WorldCapitalFlow, ...]
    policies: tuple[WorldPolicyEvent, ...]
    # An unobserved trade panel is absent, not an empty claim about transactions.
    trade: tuple[WorldTradeObservation, ...] = Field(default=(), exclude_if=lambda rows: not rows)
    trade_indices: tuple[WorldTradeIndex, ...] = Field(default=(), exclude_if=lambda rows: not rows)
    tic: tuple[WorldTicObservation, ...] = Field(default=(), exclude_if=lambda rows: not rows)
    fx: tuple[WorldFxFrame, ...] = Field(default=(), exclude_if=lambda rows: not rows)
    market_observation: MarketObservation | None

    def content_sha256(self) -> str:
        # The full economic DB checksum is exact lineage, but unrelated source
        # updates in that DB must not create a new world content generation.
        content = self.model_dump(
            mode="json",
            exclude={"generation", "as_of", "known_at", "published_at"},
        )
        # A new receipt of identical bytes is a freshness confirmation, not
        # new economic content. Keep the actual clock in the transmitted view.
        for group in ("macro", "capital", "policies", "trade", "trade_indices", "tic"):
            for row in content.get(group, ()):
                if row["receipt"] is not None:
                    row["receipt"].pop("received_at")
        for frame in content.get("fx", ()):
            frame.pop("received_at")
            frame.pop("checked_at")
        if self.market_observation is not None:
            content["market_observation"] = self.market_observation.model_dump(
                mode="json", exclude={"economic_sha256", "as_of"}
            )
        return sha256(canonical_json(content).encode()).hexdigest()

    def receipts(self) -> tuple[WorldReceipt, ...]:
        return (
            *(row.receipt for row in self.macro if row.receipt is not None),
            *(row.receipt for row in self.capital),
            *(row.receipt for row in self.policies),
            *(row.receipt for row in self.trade),
            *(row.receipt for row in self.trade_indices),
            *(row.receipt for row in self.tic),
        )

    @model_validator(mode="after")
    def scope(self) -> Self:
        if self.areas != WORLD_AREAS or self.common_quarter != quarter_start(self.common_quarter):
            raise ValueError("world view requires the defined economic areas and calendar quarter")
        allowed = {area.area_id for area in self.areas}
        for rows, key in (
            (self.macro, tuple((r.area_id, r.metric, r.period_start) for r in self.macro)),
            (self.capital, tuple((r.area_id, r.category, r.period_start) for r in self.capital)),
            (self.policies, tuple((r.event_id,) for r in self.policies)),
        ):
            if len(key) != len(set(key)) or any(row.area_id not in allowed for row in rows):
                raise ValueError(
                    "world observation scope contains duplicate or unknown coordinates"
                )
        trade_keys = {
            (
                row.reporter_area_id,
                row.partner_code,
                row.direction,
                row.commodity_id,
                row.period_start,
            )
            for row in self.trade
        }
        if len(trade_keys) != len(self.trade) or any(
            row.reporter_area_id not in allowed for row in self.trade
        ):
            raise ValueError("world trade scope contains duplicate or unknown coordinates")
        index_keys = {
            (row.reporter_area_id, row.partner_code, row.direction, row.period_start)
            for row in self.trade_indices
        }
        if len(index_keys) != len(self.trade_indices):
            raise ValueError("world trade index scope contains duplicate coordinates")
        tic_keys = {(row.series_id, row.period_start) for row in self.tic}
        if len(tic_keys) != len(self.tic):
            raise ValueError("world TIC scope contains duplicate coordinates")
        fx_months = tuple(frame.observed_at.replace(day=1) for frame in self.fx)
        if fx_months != tuple(sorted(set(fx_months))) or (
            fx_months and fx_months[0] < add_months_clamped(fx_months[-1], -FX_HISTORY_MONTHS)
        ):
            raise ValueError("world ECB references require at most sixty-one distinct months")
        return self


class WorldView(WorldContent):
    generation: Digest
    as_of: date
    known_at: AwareDatetime
    published_at: AwareDatetime

    @model_validator(mode="after")
    def identity_and_cutoff(self) -> Self:
        if self.generation != self.content_sha256():
            raise ValueError("world generation differs from exact scoped observations")
        if self.known_at > self.published_at or any(
            receipt.received_at > self.known_at for receipt in self.receipts()
        ):
            raise ValueError("world publication precedes a retained observation receipt")
        if (
            any(row.period_end > self.as_of for row in self.macro)
            or any(row.period_end > self.as_of for row in self.capital)
            or any(event.published_on > self.as_of for event in self.policies)
            or any(
                row.period_end > self.as_of or row.published_on > self.as_of for row in self.trade
            )
            or any(
                row.period_end > self.as_of or row.published_on > self.as_of
                for row in self.trade_indices
            )
            or any(row.period_end > self.as_of or row.published_on > self.as_of for row in self.tic)
        ):
            raise ValueError("world view includes an observation after its period cutoff")
        if self.common_quarter != default_quarter(self.macro, as_of=self.as_of):
            raise ValueError("world comparison does not match the current common quarter")
        if self.capital_common_quarter != capital_quarter(self.capital):
            raise ValueError("world capital comparison does not match its common quarter")
        if any(
            frame.observed_at > self.as_of
            or frame.received_at > self.known_at
            or (frame.checked_at is not None and frame.checked_at > self.known_at)
            for frame in self.fx
        ):
            raise ValueError("world ECB reference follows the observation receipt cutoff")
        market = self.market_observation
        if market is not None and (
            market.as_of != self.as_of
            or any(point.received_at > self.known_at for point in market.all_points())
            or any(clock > self.known_at for clock in market.confirmation_clocks())
        ):
            raise ValueError("JP/US observations differ from the world receipt cutoff")
        return self


def world_view_bytes(view: WorldView) -> bytes:
    return canonical_json(view.model_dump(mode="json")).encode()


def decode_world_view(payload: bytes) -> WorldView:
    return WorldView.model_validate(json.loads(payload, object_pairs_hook=unique_json_object))


CAPITAL_PRIORITY_AREAS = frozenset(("JP", "US", "CN", "IN", "ID", "EA"))
_CAPITAL_CATEGORIES = frozenset(("direct", "portfolio", "other"))


def _complete_capital_areas(rows: tuple[WorldCapitalFlow, ...], *, quarter: date) -> set[str]:
    categories: dict[str, set[str]] = defaultdict(set)
    for row in rows:
        if row.period_start == quarter and row.net_inflow is not None:
            categories[row.area_id].add(row.category)
    return {area for area, present in categories.items() if present == _CAPITAL_CATEGORIES}


def capital_quarter(rows: tuple[WorldCapitalFlow, ...]) -> date | None:
    """Choose the capital panel's own shared period; never fill it with proxy data."""
    quarters = {row.period_start for row in rows if row.net_inflow is not None}
    ready = [
        quarter
        for quarter in quarters
        if len(_complete_capital_areas(rows, quarter=quarter) & CAPITAL_PRIORITY_AREAS) >= 4
    ]
    return max(ready) if ready else max(quarters, default=None)


def require_world_publication_ready(view: WorldView) -> None:
    """An incomplete pilot can be inspected privately, not advertised as live."""
    for metric in ("real_gdp_qoq", "headline_cpi_yoy", "policy_rate"):
        areas = {
            row.area_id
            for row in view.macro
            if row.metric == metric
            and row.status == "observed"
            and (metric != "real_gdp_qoq" or row.period_start == view.common_quarter)
            and row.period_end >= view.common_quarter
        }
        if len(areas & PILOT_AREAS) < 4:
            raise ValueError(f"world pilot has insufficient actual {metric} observations")
    quarter = view.capital_common_quarter
    if (
        quarter is None
        or len(_complete_capital_areas(view.capital, quarter=quarter) & CAPITAL_PRIORITY_AREAS) < 4
    ):
        raise ValueError("world pilot has insufficient comparable capital transactions")
    if len(view.policies) < 3 or len({event.area_id for event in view.policies}) < 2:
        raise ValueError("world pilot has insufficient reported policy events")
