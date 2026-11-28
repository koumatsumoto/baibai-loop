"""同じ次回Runsに、固定済みの米国テクニカルまたは直前の発行物だけを残す。"""

from __future__ import annotations

import logging
import re
import sqlite3
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from typing import Literal

from pydantic import JsonValue

from baibai_engine.machine_analysis.generation.contracts import (
    GenerationMetadata,
    GenerationSubject,
    InputSnapshot,
    ModelGenerationStream,
)
from baibai_engine.machine_analysis.generation.store import ModelGenerationStore
from baibai_engine.machine_analysis.models.technical_analysis.calculations import (
    TECHNICAL_CALCULATION_REVISION,
)
from baibai_engine.machine_analysis.screening.contracts import (
    US_TECHNICAL_METHOD,
    ScreeningSelection,
    USDiscoverySelection,
    USSelectionRow,
    USTechnicalPolicy,
    us_technical_publication_id,
)
from baibai_engine.machine_analysis.screening.selection_query import read_latest_publication_input
from baibai_engine.machine_analysis.screening.selection_store import ScreeningSelectionStore
from baibai_engine.primitives.json import canonical_json
from baibai_jobs.integration.us_daily_plan import TECHNICAL_STARTER_SESSIONS
from baibai_jobs.integration.us_technical_input import ReadyUSSplit


def previous_source_sha256(previous: Path | None, source_key: str) -> str | None:
    if previous is None:
        return None
    try:
        source = read_latest_publication_input(previous, market="US", name="split")
    except ValueError:  # Invalid US descriptor; never treat its checksum as prior admission.
        return None
    except sqlite3.OperationalError as error:
        # JSON extraction and the run_clock UDF can reject individual saved fields.
        # I/O, locked database, missing schema and other shared store failures remain fatal.
        if str(error) not in ("malformed JSON", "user-defined function raised exception"):
            raise
        return None
    if source is None or source.reference != source_key or source.descriptor is None:
        return None
    digest = source.descriptor.get("split_sha256")
    return digest if isinstance(digest, str) and re.fullmatch("[0-9a-f]{64}", digest) else None


def _publish(path: Path, ready: ReadyUSSplit, source_key: str) -> None:
    technical = ready.technical
    # No trial, partial calendar or mutable "now" roster can become a publication.
    technical.candidate_targets()
    rows = tuple(
        USSelectionRow.model_validate(
            {
                "instrument_id": row.target.instrument_id,
                "primary_mic": row.target.listing_key[0],
                "symbol": row.target.listing_key[1],
                "technical_state": row.technical.state,
                "price_ready": row.technical.price_ready,
                "missing_current": row.missing_current,
            }
        )
        for row in technical.rows
    )
    subjects = tuple(row.instrument_id for row in rows)
    descriptor: dict[str, JsonValue] = {
        "split_sha256": ready.sha256,
        "raw_day_sha256": ready.raw_sha256,
        "listing_sha256": technical.listing_sha256,
        "session": technical.price_session.isoformat(),
        "cutoff_at": technical.cutoff_at.isoformat(),
        "basis": "fixed_vendor_split_at_receipt",
        "max_split_history_sessions": TECHNICAL_STARTER_SESSIONS,
    }
    source = InputSnapshot(
        kind="native_l1",
        reference=source_key,
        descriptor=descriptor,
        sha256=sha256(canonical_json(descriptor).encode()).hexdigest(),
    )
    generation_id = (
        f"models-us-{technical.price_session}-{source.sha256}-"
        f"{TECHNICAL_CALCULATION_REVISION}-{US_TECHNICAL_METHOD}"
    )
    plan = GenerationSubject(scope="stock", model_ids=("technical_analysis",))
    header = GenerationMetadata(
        schema_version=2,
        generation_id=generation_id,
        market="US",
        as_of=technical.price_session,
        evaluation_time=technical.cutoff_at,
        inputs={"split": source},
        subject_plan=dict.fromkeys(subjects, plan),
    )
    selection = ScreeningSelection(
        generation_id, subjects, USDiscoverySelection(USTechnicalPolicy(), rows)
    )
    ModelGenerationStore(path).publish_stream(
        ModelGenerationStream(header, subjects, iter(technical.models))
    )
    ScreeningSelectionStore(path).publish(us_technical_publication_id(generation_id), selection)


def seed_us_publication(
    next_runs: Path,
    *,
    previous: Path | None,
    ready: ReadyUSSplit | None,
    source_key: str,
    cutoff: datetime,
) -> Literal["published", "retained", "absent"]:
    """Seed the owner's *empty private* next Runs before it writes its ordinary JP generation."""
    if next_runs.exists():
        raise ValueError("US seeding requires the owner's new, empty Runs path")
    if ready is not None and ready.technical.cutoff_at > cutoff:
        ready = None
    store = ScreeningSelectionStore(next_runs)
    if previous is not None and store.retain_latest_us(
        previous,
        unless_newer=(ready.technical.price_session, ready.technical.cutoff_at)
        if ready is not None
        else None,
    ):
        return "retained"
    if ready is not None:
        try:
            _publish(next_runs, ready, source_key)
        except (ValueError, sqlite3.IntegrityError):
            logging.getLogger(__name__).warning(
                "US model or selection rejected; retaining prior publication"
            )
            # A rejected selection may follow a committed generation. Neither is published.
            # This path belongs solely to this attempt and has never contained JP or prior US.
            next_runs.unlink(missing_ok=True)
            if previous is not None and store.retain_latest_us(previous):
                return "retained"
        else:
            return "published"
    return "absent"
