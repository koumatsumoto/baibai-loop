"""A fixed Strategy comparison and its authenticated current read model.

The private artifact retains the reduced, typed source input (never raw reports
or a portfolio). The serving projection exposes only the result and its receipt.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from hashlib import sha256
from typing import Annotated, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from baibai_engine.opportunities.model import Text
from baibai_engine.primitives.json import encode_json, unique_json_object
from baibai_engine.strategy_lab.comparison import (
    StrategyComparison,
    StrategyProposal,
    compare_strategy,
)
from baibai_engine.strategy_lab.definition import StrategyMap, StrategyStage
from baibai_engine.strategy_lab.discovery_method import (
    DiscoveryMethodComparison,
    DiscoveryMethodInput,
    compare_discovery_method,
)
from baibai_engine.strategy_lab.historical_price import (
    HistoricalPriceCashAssumptions,
    HistoricalPriceCashComparison,
    HistoricalPriceInput,
    HistoricalPriceObservation,
    compare_historical_price_cash,
    observe_historical_prices,
)
from baibai_engine.strategy_lab.market_assessment import StrategyMarketAssessment
from baibai_engine.strategy_lab.market_observation import MarketObservation
from baibai_engine.strategy_lab.source import StrategyInput, StrategySourceReceipt
from baibai_engine.strategy_lab.yen_cash import YenCashComparison, YenCashInput, compare_yen_cash

HexDigest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


def _generation(content: dict[str, object]) -> str:
    return sha256(encode_json(content).encode()).hexdigest()


def comparison_sha256(
    comparison: (
        StrategyComparison
        | DiscoveryMethodComparison
        | HistoricalPriceObservation
        | HistoricalPriceCashComparison
        | YenCashComparison
    ),
) -> str:
    """Bind an authored review to this exact comparison, not merely its source date."""
    return _generation(comparison.model_dump(mode="json"))


class TrialReview(BaseModel):
    """An authored strategy judgment. It neither chooses trades nor adopts a rule."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    comparison_sha256: HexDigest
    conclusion: Text
    reason: Text
    next_action: Text


class StrategyReviews(BaseModel):
    """One review per result; null in a private draft before review."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    policy: TrialReview | None
    discovery: TrialReview | None
    price_observation: TrialReview | None
    price_cash: TrialReview | None = Field(default=None, exclude_if=lambda value: value is None)
    yen_cash: TrialReview | None = Field(default=None, exclude_if=lambda value: value is None)


class _StrategyContent(BaseModel):
    model_config = ConfigDict(
        extra="forbid", frozen=True, json_schema_serialization_defaults_required=True
    )

    schema_version: Literal[8]
    map_revision: str
    objective: str
    map: tuple[StrategyStage, ...]
    source_receipt: StrategySourceReceipt | None
    input_seed_sha256: HexDigest | None
    experiment: StrategyComparison | None
    discovery_comparison: DiscoveryMethodComparison | None
    price_observation: HistoricalPriceObservation | None
    historical_price_cash_comparison: HistoricalPriceCashComparison | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    yen_cash_comparison: YenCashComparison | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    reviews: StrategyReviews
    market_observation: MarketObservation | None
    market_assessment: StrategyMarketAssessment | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    generation: HexDigest

    @model_validator(mode="after")
    def _validate_generation(self) -> Self:
        StrategyMap(revision=self.map_revision, objective=self.objective, stages=self.map)
        if (self.experiment is None) != (self.source_receipt is None) or (
            self.experiment is None
        ) != (self.input_seed_sha256 is None):
            raise ValueError(
                "strategy comparison and its fixed source receipt must be present together"
            )
        if self.experiment is not None and self.source_receipt is not None:
            source = self.experiment.source
            if (
                source.market != self.source_receipt.market
                or source.collection_sha256 != self.source_receipt.reviewed_collection_sha256
                or source.report_count != self.source_receipt.selected_report_count
            ):
                raise ValueError("strategy comparison differs from its fixed source receipt")
        price_cash = self.historical_price_cash_comparison
        if price_cash is not None and (
            self.price_observation is None
            or not price_cash.matches_observation(self.price_observation)
        ):
            raise ValueError("historical cash comparison differs from its fixed price observation")
        for comparison, review in (
            (self.experiment, self.reviews.policy),
            (self.discovery_comparison, self.reviews.discovery),
            (self.price_observation, self.reviews.price_observation),
            (self.historical_price_cash_comparison, self.reviews.price_cash),
            (self.yen_cash_comparison, self.reviews.yen_cash),
        ):
            if review is not None and (
                comparison is None or review.comparison_sha256 != comparison_sha256(comparison)
            ):
                raise ValueError("strategy review differs from its exact comparison")
        content = self.model_dump(
            mode="json",
            exclude={
                "generation",
                "published_at",
                "source_input",
                "discovery_input",
                "price_observation_input",
                "yen_cash_input",
            },
        )
        if self.generation != _generation(content):
            raise ValueError("strategy artifact generation differs from its content")
        return self


class StrategyArtifact(_StrategyContent):
    """Create-only private comparison input and result, independent of publication."""

    source_input: StrategyInput | None
    discovery_input: DiscoveryMethodInput | None
    price_observation_input: HistoricalPriceInput | None
    yen_cash_input: YenCashInput | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def _validate_private_input(self) -> Self:
        if self.source_input is None:
            if self.experiment is not None:
                raise ValueError("strategy result requires its fixed reduced input")
            return self
        fixed = self.source_input
        experiment = self.experiment
        if (
            experiment is None
            or fixed.receipt != self.source_receipt
            or fixed.seed_sha256 != self.input_seed_sha256
        ):
            raise ValueError("strategy artifact differs from its fixed reduced input")
        # Reuse the same pure operator, so an authored result cannot silently
        # substitute different rows, counts or rules for the fixed input.
        proposal = StrategyProposal(
            baseline=experiment.baseline,
            proposal=experiment.proposal,
            cost=experiment.cost,
            change_reason=experiment.change_reason,
        )
        if compare_strategy(fixed.subjects, proposal, fixed.scope) != experiment:
            raise ValueError("strategy result differs from its fixed-input comparison")
        return self

    @model_validator(mode="after")
    def _validate_discovery_input(self) -> Self:
        fixed, comparison = self.discovery_input, self.discovery_comparison
        if (fixed is None) != (comparison is None):
            raise ValueError("discovery comparison requires its fixed reduced input")
        if fixed is not None and compare_discovery_method(fixed) != comparison:
            raise ValueError("discovery result differs from its fixed-input comparison")
        return self

    @model_validator(mode="after")
    def _validate_price_observation_input(self) -> Self:
        fixed, observation = self.price_observation_input, self.price_observation
        if (fixed is None) != (observation is None):
            raise ValueError("historical price observation requires its fixed reduced input")
        if fixed is not None and observe_historical_prices(fixed) != observation:
            raise ValueError("historical price observation differs from its fixed-input result")
        price_cash = self.historical_price_cash_comparison
        if price_cash is not None and (
            fixed is None
            or compare_historical_price_cash(fixed, price_cash.assumptions) != price_cash
        ):
            raise ValueError("historical cash comparison differs from its fixed-input result")
        return self

    @model_validator(mode="after")
    def _validate_yen_cash_input(self) -> Self:
        fixed, comparison = self.yen_cash_input, self.yen_cash_comparison
        if (fixed is None) != (comparison is None):
            raise ValueError("yen cash comparison requires its fixed private input")
        if fixed is not None and compare_yen_cash(fixed) != comparison:
            raise ValueError("yen cash result differs from its fixed-input comparison")
        return self


class StrategyView(_StrategyContent):
    """The current authenticated view, without the private reduced inputs."""

    published_at: AwareDatetime

    @model_validator(mode="after")
    def _validate_publication_time(self) -> Self:
        if (
            self.market_assessment is not None
            and self.market_assessment.recorded_at > self.published_at
        ):
            raise ValueError("strategy publication precedes the market judgment receipt")
        if self.market_observation is not None and (
            any(
                point.received_at > self.published_at
                for point in self.market_observation.all_points()
            )
            or any(
                clock > self.published_at for clock in self.market_observation.confirmation_clocks()
            )
        ):
            raise ValueError("strategy publication precedes its economic observation receipts")
        if any(
            result is not None and review is None
            for result, review in (
                (self.experiment, self.reviews.policy),
                (self.discovery_comparison, self.reviews.discovery),
                (self.price_observation, self.reviews.price_observation),
                (self.historical_price_cash_comparison, self.reviews.price_cash),
                (self.yen_cash_comparison, self.reviews.yen_cash),
            )
        ):
            raise ValueError("strategy publication requires a review for each comparison")
        source = self.source_receipt
        if source is not None and self.published_at < max(
            source.published_at, source.serving_last_modified_at
        ):
            raise ValueError("strategy publication precedes its fixed source")
        yen_cash = self.yen_cash_comparison
        if yen_cash is not None and self.published_at < max(
            yen_cash.receipt.published_at, yen_cash.receipt.serving_last_modified_at
        ):
            raise ValueError("strategy publication precedes its fixed yen cash source")
        discovery = self.discovery_comparison
        if discovery is not None and self.published_at < max(
            discovery.source.before_published_at, discovery.source.after_published_at
        ):
            raise ValueError("strategy publication precedes its fixed discovery sources")
        observation = self.price_observation
        if (
            observation is not None
            and self.published_at < observation.source.outcome_received_through
        ):
            raise ValueError("strategy publication precedes its fixed price observation sources")
        return self


def build_strategy_artifact(
    strategy_map: StrategyMap,
    experiment: StrategyComparison | None,
    source_input: StrategyInput | None,
    *,
    discovery_input: DiscoveryMethodInput | None = None,
    price_observation_input: HistoricalPriceInput | None = None,
    price_cash_assumptions: HistoricalPriceCashAssumptions | None = None,
    yen_cash_input: YenCashInput | None = None,
    reviews: StrategyReviews | None = None,
    market_observation: MarketObservation | None = None,
    market_assessment: StrategyMarketAssessment | None = None,
) -> StrategyArtifact:
    """Bind strategy intent, fixed inputs and comparison to one version."""
    discovery = compare_discovery_method(discovery_input) if discovery_input is not None else None
    observation = (
        observe_historical_prices(price_observation_input)
        if price_observation_input is not None
        else None
    )
    reviewed = (
        reviews
        if reviews is not None
        else StrategyReviews(policy=None, discovery=None, price_observation=None)
    )
    content = {
        "schema_version": 8,
        "map_revision": strategy_map.revision,
        "objective": strategy_map.objective,
        "map": [stage.model_dump(mode="json") for stage in strategy_map.stages],
        "source_receipt": source_input.receipt.model_dump(mode="json") if source_input else None,
        "input_seed_sha256": source_input.seed_sha256 if source_input else None,
        "experiment": experiment.model_dump(mode="json") if experiment else None,
        "discovery_comparison": discovery.model_dump(mode="json") if discovery else None,
        "price_observation": observation.model_dump(mode="json") if observation else None,
        "reviews": reviewed.model_dump(mode="json"),
        "market_observation": market_observation.model_dump(mode="json")
        if market_observation is not None
        else None,
    }
    if yen_cash_input is not None:
        content["yen_cash_comparison"] = compare_yen_cash(yen_cash_input).model_dump(mode="json")
    if price_cash_assumptions is not None:
        if price_observation_input is None:
            raise ValueError("historical cash comparison requires the fixed price input")
        content["historical_price_cash_comparison"] = compare_historical_price_cash(
            price_observation_input, price_cash_assumptions
        ).model_dump(mode="json")
    if market_assessment is not None:
        content["market_assessment"] = market_assessment.model_dump(mode="json")
    return StrategyArtifact.model_validate(
        {
            **content,
            "generation": _generation(content),
            "source_input": source_input,
            "discovery_input": discovery_input,
            "price_observation_input": price_observation_input,
            "yen_cash_input": yen_cash_input,
        }
    )


def publish_strategy_view(artifact: StrategyArtifact, *, now: datetime) -> StrategyView:
    if now.utcoffset() is None:
        raise ValueError("strategy publication time must be timezone-aware")
    fixed = artifact.price_observation_input
    if fixed is not None and now < fixed.lineage.outcome_fixed_at:
        raise ValueError("strategy publication precedes its fixed price observation sources")
    return StrategyView.model_validate(
        {
            **artifact.model_dump(
                mode="python",
                exclude={
                    "source_input",
                    "discovery_input",
                    "price_observation_input",
                    "yen_cash_input",
                },
            ),
            "published_at": now.astimezone(UTC),
        }
    )


def artifact_bytes(artifact: StrategyArtifact | StrategyView) -> bytes:
    return encode_json(artifact.model_dump(mode="json")).encode()


def decode_artifact(payload: bytes) -> StrategyArtifact:
    return StrategyArtifact.model_validate(
        json.loads(payload, object_pairs_hook=unique_json_object)
    )


def decode_strategy_view(payload: bytes) -> StrategyView:
    return StrategyView.model_validate(json.loads(payload, object_pairs_hook=unique_json_object))
