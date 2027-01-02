"""Strategy read projection of one receipted, authored App judgment."""

from __future__ import annotations

import re
from datetime import date
from typing import Literal, Self

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from baibai_engine.investment_judgment.market_assessment.models import (
    ASSESSMENT_SCHEMA_VERSION,
    AssessmentClaim,
    MarketContextAssessment,
    StoredAssessment,
)
from baibai_engine.opportunities.model import Evidence, Text
from baibai_engine.primitives.time import JST

_WORLD_REFERENCE = re.compile(
    r"baibai-serving/views/world\.json#generation=[0-9a-f]{64}&sha256=[0-9a-f]{64}"
)


def _display_reference(reference: str) -> str | None:
    if _WORLD_REFERENCE.fullmatch(reference):
        return reference
    try:
        return Evidence(label="Public source", public_url=reference).public_view().public_url
    except ValidationError:
        # A research reference may be a private file or an authenticated request.
        return None


class StrategyAssessmentReference(BaseModel):
    """Only a cited source's display-safe reference, not stored private inputs."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    input_id: str = Field(min_length=1)
    observation_as_of: date | None
    available_at: AwareDatetime
    status: Literal["ok", "missing", "failed"]
    reference: str | None

    @field_validator("reference")
    @classmethod
    def display_reference(cls, value: str | None) -> str | None:
        if value is not None and _display_reference(value) != value:
            raise ValueError("invalid strategy assessment display reference")
        return value


class StrategyMarketAssessment(BaseModel):
    """Read-only projection of a single receipted authored market judgment."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    context_id: Text
    as_of: date
    known_at: AwareDatetime
    published_at: AwareDatetime
    recorded_at: AwareDatetime
    summary: str = Field(min_length=1)
    changes: tuple[AssessmentClaim, ...]
    counter_evidence: tuple[AssessmentClaim, ...]
    uncertainties: tuple[AssessmentClaim, ...]
    implications: tuple[AssessmentClaim, ...]
    sources: tuple[StrategyAssessmentReference, ...]

    @model_validator(mode="after")
    def validate_context(self) -> Self:
        if not self.summary.strip():
            raise ValueError("strategy assessment summary is blank")
        if not re.fullmatch(
            rf"market-context-assessment-{self.as_of.isoformat()}-[a-z0-9-]+", self.context_id
        ):
            raise ValueError("strategy assessment context identity differs")
        if (
            not self.known_at <= self.published_at <= self.recorded_at
            or self.published_at.astimezone(JST).date() < self.as_of
        ):
            raise ValueError("strategy assessment clocks differ")
        ids = {source.input_id for source in self.sources}
        claims = (*self.changes, *self.counter_evidence, *self.uncertainties, *self.implications)
        if len(ids) != len(self.sources) or any(set(claim.source_ids) - ids for claim in claims):
            raise ValueError("strategy assessment source identities differ")
        if any(source.available_at > self.known_at for source in self.sources):
            raise ValueError("strategy assessment contains a later source")
        return self


def strategy_market_assessment(record: StoredAssessment) -> StrategyMarketAssessment:
    # An old authored timestamp without the App writer's receipt cannot prove
    # availability at the strategy cutoff. Do not upgrade historical judgments.
    if record.schema_version != ASSESSMENT_SCHEMA_VERSION or record.recorded_at is None:
        raise ValueError("strategy requires a receipted authored market judgment")
    authored = MarketContextAssessment.model_validate(record.document)
    claims = (
        *authored.changes,
        *authored.counter_evidence,
        *authored.uncertainties,
        *authored.implications,
    )
    cited = {source_id for claim in claims for source_id in claim.source_ids}
    return StrategyMarketAssessment(
        context_id=authored.context_id,
        as_of=authored.as_of,
        known_at=authored.known_at,
        published_at=authored.published_at,
        recorded_at=record.recorded_at,
        summary=authored.summary,
        changes=authored.changes,
        counter_evidence=authored.counter_evidence,
        uncertainties=authored.uncertainties,
        implications=authored.implications,
        sources=tuple(
            StrategyAssessmentReference(
                input_id=source.input_id,
                observation_as_of=source.observation_as_of,
                available_at=source.available_at,
                status=source.status,
                reference=_display_reference(source.reference),
            )
            for source in authored.inputs
            if source.input_id in cited
        ),
    )
