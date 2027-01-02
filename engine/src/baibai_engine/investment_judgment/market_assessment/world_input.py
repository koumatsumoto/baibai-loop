"""Use one pinned world readback as optional market-assessment evidence."""

from __future__ import annotations

from datetime import date, datetime

from baibai_engine.investment_judgment.market_assessment.models import (
    AssessmentInput,
    require_aware,
)
from baibai_engine.world_economy.publication_receipt import WorldViewReceipt
from baibai_engine.world_economy.view import require_world_publication_ready


def world_assessment_input(
    body: bytes, receipt: WorldViewReceipt, *, as_of: date, known_at: datetime
) -> AssessmentInput:
    """Do not infer early availability, rerun a strategy, or write an assessment."""
    require_aware(known_at)
    view = receipt.bind(body)
    require_world_publication_ready(view)
    if view.as_of > as_of or receipt.verified_at > known_at:
        raise ValueError("fixed world observation was unavailable at the assessment cutoff")
    sources = (
        {row.receipt.source_id for row in view.macro if row.status == "observed" and row.receipt}
        | {row.receipt.source_id for row in view.capital if row.net_inflow is not None}
        | {event.receipt.source_id for event in view.policies}
    )
    return AssessmentInput(
        input_id=f"world-{view.generation[:16]}",
        reference=(
            f"baibai-serving/views/world.json#generation={view.generation}"
            f"&sha256={receipt.view_sha256}"
        ),
        layer="L2",
        observation_as_of=view.as_of,
        available_at=receipt.verified_at,
        series_ids=tuple(sorted(sources)),
        method_revision="world-view-v1",
    )
