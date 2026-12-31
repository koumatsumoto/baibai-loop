"""公表日・開示日を暦日で固定する二系列の入力選択。残高基準日の信用残は別契約。"""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from pydantic import JsonValue

from baibai_engine.data_collection.providers.jquants.full_day_native import (
    require_visible_full_day_scopes,
)
from baibai_engine.machine_analysis.generation.contracts import InputSnapshot
from baibai_engine.machine_analysis.generation.full_day_inputs import (
    FullDayInputContract,
    retain_full_day_input,
)
from baibai_engine.primitives.json import canonical_json
from baibai_engine.storage.objects.r2 import ObjectStore
from baibai_engine.storage.snapshots.models import DatasetManifest
from baibai_engine.storage.sqlite.source_cache.schema import open_connection
from baibai_jobs.integration.native_projection_cache import (
    projection_selection_sha256,
    require_current_saved_projection,
)


def calendar_days(start: date, end: date) -> tuple[date, ...]:
    if start > end:
        raise ValueError("invalid trading activity interval")
    return tuple(start + timedelta(days=i) for i in range((end - start).days + 1))


@dataclass(frozen=True, slots=True)
class TradingActivitySelection:
    contract: FullDayInputContract
    namespace: str
    day_key: Literal["publication_days", "disclosure_days"]

    def retain(
        self,
        store: ObjectStore,
        *,
        head: dict[str, Any],
        head_sha256: str,
        days: tuple[date, ...],
        evaluated_at: datetime,
        previous: DatasetManifest | None = None,
    ) -> tuple[dict[str, JsonValue], dict[str, Any]]:
        """Keep raw coverage separate from projection quality, including valid empty days."""
        scopes = {day.isoformat(): head["scopes"].get(day.isoformat(), {}) for day in days}
        require_visible_full_day_scopes(scopes.values(), evaluated_at)
        adopted = sum(bool(scope.get("adopted")) for scope in scopes.values())
        failed = sum(bool(scope.get("failure")) for scope in scopes.values())
        held = sum(bool(scope.get("held")) for scope in scopes.values())
        summary = {
            "selection_start": days[0].isoformat(),
            "selection_end": days[-1].isoformat(),
            "evaluated_at": evaluated_at.isoformat(),
            self.day_key: len(scopes),
            "adopted_requests": adopted,
            "unavailable_days": len(scopes) - adopted,
            "failed_days": failed,
            "held_days": held,
            "raw_coverage_status": (
                "partial" if adopted != len(scopes) or failed or held else "complete"
            ),
        }
        descriptor = retain_full_day_input(
            store,
            {
                "head_sha256": head_sha256,
                "as_of": days[-1].isoformat(),
                "scopes": scopes,
                "receipts": head["receipts"],
                "summary": summary,
            },
            contract=self.contract,
            replay_selection_sha256=projection_selection_sha256(previous, namespace=self.namespace),
        )
        return descriptor, scopes

    def snapshot(self, descriptor: dict[str, JsonValue]) -> InputSnapshot:
        digest = hashlib.sha256(canonical_json(descriptor).encode()).hexdigest()
        return InputSnapshot(
            kind="native_l1",
            reference=f"{self.namespace}-{digest}",
            sha256=digest,
            descriptor=descriptor,
        )

    def read(self, saved: InputSnapshot) -> tuple[dict[str, JsonValue], date, date]:
        # Nested JSON can change even on a frozen model. Verify once at the read boundary.
        descriptor = InputSnapshot.model_validate_json(saved.model_dump_json()).descriptor
        if (
            saved.kind != "native_l1"
            or descriptor is None
            or descriptor.get("format") != self.contract.input_format
        ):
            raise ValueError(f"a digest-verified native {self.namespace} input is required")
        summary = descriptor.get("summary")
        if not isinstance(summary, dict):
            raise ValueError(f"{self.namespace} input requires its selection summary")
        first, last = summary.get("selection_start"), summary.get("selection_end")
        if not isinstance(first, str) or not isinstance(last, str):
            raise ValueError(f"{self.namespace} input requires its selected interval")
        start, end = date.fromisoformat(first), date.fromisoformat(last)
        if start > end:
            raise ValueError(f"invalid saved {self.namespace} interval")
        return descriptor, start, end

    def saved_interval(self, saved: InputSnapshot) -> tuple[date, date]:
        _, first, last = self.read(saved)
        return first, last

    def replay(
        self, saved: InputSnapshot, *, start: date | None, end: date | None
    ) -> tuple[dict[str, JsonValue], tuple[date, ...], datetime]:
        descriptor, first, last = self.read(saved)
        start, end = start or first, end or last
        if not first <= start <= end <= last:
            raise ValueError(f"requested interval is outside the saved {self.namespace} selection")
        summary = descriptor["summary"]
        assert isinstance(summary, dict)
        require_current_saved_projection(summary)
        clock = summary.get("evaluated_at")
        if not isinstance(clock, str):
            raise ValueError(f"{self.namespace} input requires its evaluation clock")
        return descriptor, calendar_days(start, end), datetime.fromisoformat(clock)


@contextmanager
def new_projection(output: Path) -> Iterator[sqlite3.Connection]:
    output.parent.mkdir(parents=True, exist_ok=True)
    # Rebuild only in an exclusive new file. Failure must never unlink an existing cache.
    with output.open("xb"):
        pass
    try:
        with closing(open_connection(output)) as connection:
            connection.execute("BEGIN")
            yield connection
            connection.commit()
    except BaseException:
        output.unlink(missing_ok=True)
        raise


def projection_status(scopes: dict[str, Any], unresolved: list[date]) -> dict[str, JsonValue]:
    return {
        "coverage_status": "partial" if unresolved else "complete",
        "partial_days": sum(bool(scopes[day.isoformat()].get("adopted")) for day in unresolved),
    }
