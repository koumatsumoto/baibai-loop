"""Operationの有限対象と評価/提案への参照。本文の第二正本を作らない。"""

from __future__ import annotations

from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from baibai_engine.investment_judgment.trade_proposal.contracts import (
    ProposalResearchScope,
    ReviewedOutcome,
    UnfinishedOutcome,
)
from baibai_engine.investment_judgment.workflow.operation.models import OperationPayload
from baibai_engine.investment_judgment.workflow.selection import (
    GeneratedResearchSelectionV5,
    ResearchTarget,
    selection_from_artifacts,
    selection_sha256,
    selection_targets,
)
from baibai_engine.investment_judgment.workflow.selection import (
    ResearchSelectionRecord as ResearchSelection,
)


class ReviewedTarget(ReviewedOutcome):
    """新規/保有に共通の公開済み評価pairへの正確な参照。"""

    status: Literal["reviewed"] = "reviewed"


class UnfinishedTarget(UnfinishedOutcome):
    status: Literal["unfinished"] = "unfinished"
    acquisition_failed: bool = Field(default=False, exclude_if=lambda failed: not failed)


type ResearchOutcome = Annotated[ReviewedTarget | UnfinishedTarget, Field(discriminator="status")]


class ProposalRef(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    proposal_id: str = Field(
        pattern=r"^investment-proposal-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
    )
    draft_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class ResearchProgress(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["research_progress"] = "research_progress"
    outcomes: tuple[ResearchOutcome, ...] = ()
    proposal_ref: ProposalRef | None = None

    @model_validator(mode="after")
    def unique_subjects(self) -> Self:
        if len({item.ticker for item in self.outcomes}) != len(self.outcomes):
            raise ValueError("a target must have exactly one reviewed or unfinished outcome")
        return self


def selection_binding(payload: OperationPayload) -> GeneratedResearchSelectionV5 | None:
    return selection_from_artifacts(payload.artifacts)


def progress_binding(payload: OperationPayload) -> ResearchProgress:
    rows = [item for item in payload.artifacts if item.get("kind") == "research_progress"]
    if len(rows) > 1:
        raise ValueError("one research_progress is required")
    return ResearchProgress() if not rows else ResearchProgress.model_validate(rows[0])


def require_coverage(
    targets: tuple[ResearchTarget, ...], outcomes: tuple[ResearchOutcome, ...], *, complete: bool
) -> None:
    selected = {(item.ticker, item.purpose) for item in targets}
    actual = {(item.ticker, item.purpose) for item in outcomes}
    if len(actual) != len(outcomes) or not actual <= selected:
        raise ValueError("research outcomes contain duplicate or unselected ticker/purpose")
    if complete and actual != selected:
        raise ValueError("selected targets must be covered by reviewed and unfinished outcomes")


class AcquisitionRetryRequired(ValueError):
    """Required evidence acquisition is still a task, not a proposal outcome."""

    def __init__(self, tickers: tuple[str, ...]) -> None:
        self.tickers = tickers
        super().__init__("required evidence acquisition failed; resume the same Research Operation")


def failed_acquisition_tickers(progress: ResearchProgress) -> tuple[str, ...]:
    return tuple(
        outcome.ticker
        for outcome in progress.outcomes
        if outcome.status == "unfinished" and outcome.acquisition_failed
    )


def require_no_failed_acquisition(progress: ResearchProgress) -> None:
    if pending := failed_acquisition_tickers(progress):
        raise AcquisitionRetryRequired(pending)


def proposal_scope(operation_id: str, payload: OperationPayload) -> ProposalResearchScope:
    selection = selection_binding(payload)
    if selection is None:
        raise ValueError("fixed research_selection is required")
    return fixed_proposal_scope(operation_id, selection, progress_binding(payload))


def fixed_proposal_scope(
    operation_id: str, selection: ResearchSelection, progress: ResearchProgress
) -> ProposalResearchScope:
    require_no_failed_acquisition(progress)
    targets = selection_targets(selection)
    require_coverage(targets, progress.outcomes, complete=True)
    return ProposalResearchScope.model_validate(
        {
            "operation_id": operation_id,
            "selection_sha256": selection_sha256(selection),
            "targets": [item.model_dump(mode="json") for item in targets],
            "outcomes": [item.model_dump(mode="json") for item in progress.outcomes],
        }
    )


def with_progress(payload: OperationPayload, progress: ResearchProgress) -> OperationPayload:
    return payload.model_copy(
        update={
            "artifacts": (
                *(item for item in payload.artifacts if item.get("kind") != "research_progress"),
                progress.model_dump(mode="json"),
            )
        }
    )
