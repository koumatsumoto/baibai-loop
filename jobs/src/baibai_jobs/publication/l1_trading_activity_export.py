"""Publish the fixed monthly trading-activity projections without reading native originals again."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import cast

from baibai_engine.machine_analysis.generation.contracts import InputSnapshot
from baibai_engine.machine_analysis.generation.trading_activity_inputs import (
    MARGIN_ALERTS_INPUT,
    SHORT_SALE_REPORTS_INPUT,
)
from baibai_engine.machine_analysis.observations.trading_activity.snapshot_contracts import (
    JQUANTS_MARGIN_ALERTS,
    JQUANTS_SHORT_SALE_REPORTS,
)
from baibai_engine.storage.snapshots.contracts import LakeDataset
from baibai_engine.storage.snapshots.models import CoverageStatus, NativeL1SourceRef
from baibai_engine.storage.snapshots.writer import (
    LakeBuildReport,
    SealedSQLiteSnapshot,
    export_dataset_snapshot,
)
from baibai_jobs.integration import margin_alerts_native, short_sale_reports_native
from baibai_jobs.integration.native_projection_cache import require_current_projection_revision


@dataclass(frozen=True, slots=True)
class MonthlyTradingActivity:
    dataset: LakeDataset
    namespace: str
    input_prefix: str
    saved_interval: Callable[[InputSnapshot], tuple[date, date]]

    def export(
        self,
        *,
        source_snapshot: SealedSQLiteSnapshot,
        saved: InputSnapshot,
        mirror_root: Path,
        producer_git_commit: str,
    ) -> LakeBuildReport:
        """Monthly objects reuse unchanged bytes; no raw reread or second normalization."""
        self.saved_interval(saved)
        assert saved.descriptor is not None
        digest, summary = saved.descriptor["selection_sha256"], saved.descriptor["summary"]
        if not isinstance(digest, str) or not isinstance(summary, dict):
            raise ValueError(f"{self.dataset.name} selection requires its digest and summary")
        revision = require_current_projection_revision(summary)
        coverage = summary.get("coverage_status")
        if coverage not in {"complete", "partial"}:
            raise ValueError(f"{self.dataset.name} selection requires projection coverage")
        return export_dataset_snapshot(
            dataset=self.dataset,
            source_snapshot=source_snapshot,
            native_source=NativeL1SourceRef(
                kind="native_l1",
                source_id=f"native-l1-{digest[:24]}",
                sha256=digest,
                namespace=self.namespace,
                key=self.input_prefix + "selections/" + digest + ".json",
            ),
            native_coverage_status=cast(CoverageStatus, coverage),
            object_date_grain="month",
            mirror_root=mirror_root,
            producer_git_commit=producer_git_commit,
            projection_revision=revision,
        )


MARGIN_ALERTS = MonthlyTradingActivity(
    JQUANTS_MARGIN_ALERTS,
    "jquants-margin-alerts",
    MARGIN_ALERTS_INPUT.prefix,
    margin_alerts_native.saved_interval,
)
SHORT_SALE_REPORTS = MonthlyTradingActivity(
    JQUANTS_SHORT_SALE_REPORTS,
    "jquants-short-sale-reports",
    SHORT_SALE_REPORTS_INPUT.prefix,
    short_sale_reports_native.saved_interval,
)
