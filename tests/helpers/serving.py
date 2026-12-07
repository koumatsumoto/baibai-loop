"""Test selectors for the current materialized App views."""

from datetime import datetime
from pathlib import Path

from baibai_web.readmodel.proposal_models import LatestProposalView
from baibai_web.sources.proposal import read_serving_proposal_views


def read_latest_proposal(
    db_path: Path, *, generated_at: datetime | None = None
) -> LatestProposalView:
    japan, _ = read_serving_proposal_views(db_path, generated_at=generated_at)
    return japan
