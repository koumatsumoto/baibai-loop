"""同じ次回Runsに、固定済みの米国テクニカルまたは直前の発行物だけを残す。"""

from __future__ import annotations

import logging
import re
import sqlite3
from dataclasses import replace
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from typing import Literal

from pydantic import JsonValue

from baibai_engine.machine_analysis.generation.contracts import (
    GeneratedModel,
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
    ScreeningSelection,
    USDiscoverySelection,
    USFinancialSelection,
    USMultiPathPolicy,
    USSelectionRow,
    USTechnicalPolicy,
)
from baibai_engine.machine_analysis.screening.selection_query import read_latest_publication_input
from baibai_engine.machine_analysis.screening.selection_store import ScreeningSelectionStore
from baibai_engine.machine_analysis.screening.us_financial_projection import (
    US_FINANCIAL_REVISION,
    project_us_listing_financials,
)
from baibai_engine.primitives.json import canonical_json
from baibai_jobs.integration.us_daily_plan import TECHNICAL_STARTER_SESSIONS
from baibai_jobs.integration.us_sec_financial_read import (
    incomplete_sec_replay_base,
    would_downgrade_sec_replay,
)
from baibai_jobs.integration.us_technical_input import ReadyUSSplit


def _previous_us_input(previous: Path | None, name: str) -> InputSnapshot | None:
    if previous is None:
        return None
    try:
        return read_latest_publication_input(previous, market="US", name=name)
    except ValueError:  # Invalid descriptor cannot be evidence of prior admission.
        return None
    except sqlite3.OperationalError as error:
        # JSON extraction and the run_clock UDF can reject individual saved fields.
        # I/O, locked database, missing schema and other shared store failures remain fatal.
        if str(error) not in ("malformed JSON", "user-defined function raised exception"):
            raise
        return None


def previous_source_sha256(previous: Path | None, source_key: str) -> str | None:
    source = _previous_us_input(previous, "split")
    if source is None or source.reference != source_key or source.descriptor is None:
        return None
    digest = source.descriptor.get("split_sha256")
    return digest if isinstance(digest, str) and re.fullmatch("[0-9a-f]{64}", digest) else None


def previous_financial_reference(previous: Path | None) -> str | None:
    source = _previous_us_input(previous, "financial")
    return source.reference if source is not None else None


def _evaluation_time(ready: ReadyUSSplit) -> datetime:
    return ready.financial.sec.cutoff if ready.financial is not None else ready.technical.cutoff_at


def _publish(path: Path, ready: ReadyUSSplit, source_key: str) -> None:
    technical = ready.technical
    technical.require_publication_scope()
    finance = ready.financial
    evaluation_time = _evaluation_time(ready)
    financial_models: list[GeneratedModel] = []
    financial_rows: dict[str, USFinancialSelection] = {}
    if finance is not None:
        expected = {row.target.instrument_id for row in technical.rows}
        if (
            finance.sec.price_close_at != technical.closed_at
            or expected != finance.sec.by_instrument.keys() | finance.sec.unbound.keys()
            or finance.sec.by_instrument.keys() & finance.sec.unbound.keys()
            or finance.operands_by_instrument.keys() - expected
        ):
            raise ValueError("US price and SEC scopes differ")
        for row in technical.rows:
            subject = row.target.instrument_id
            result = project_us_listing_financials(
                subject,
                row.target.listing_key,
                price_session=technical.price_session,
                cutoff=evaluation_time,
                sec=finance.sec,
                operands_by_instrument=finance.operands_by_instrument,
            )
            if result.model is not None:
                financial_models.append(result.model)
            financial_rows[subject] = USFinancialSelection(
                growth=result.discovery.growth,
                operating_recovery=result.discovery.operating_recovery,
                common_stock=result.common_stock,
                recovery_input_gap=result.discovery.recovery_input_gap
                if row.technical.price_ready
                else None,
            )
    rows = tuple(
        USSelectionRow.model_validate(
            {
                "instrument_id": row.target.instrument_id,
                "primary_mic": row.target.listing_key[0],
                "symbol": row.target.listing_key[1],
                "technical_state": row.technical.state,
                "price_ready": row.technical.price_ready,
                "missing_current": row.missing_current,
                "financial": financial_rows.get(row.target.instrument_id),
            }
        )
        for row in technical.rows
    )
    subjects = tuple(row.instrument_id for row in rows)
    descriptor: dict[str, JsonValue] = {
        "split_sha256": ready.sha256,
        "raw_day_sha256": ready.raw_sha256,
        "listing_sha256": technical.listing_sha256,
        "listing_session": technical.listing_session.isoformat(),
        "listing_received_at": technical.listing_received_at.isoformat(),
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
    inputs = {"split": source}
    model_ids: tuple[str, ...] = ("technical_analysis",)
    policy: USTechnicalPolicy | USMultiPathPolicy = USTechnicalPolicy()
    revision = TECHNICAL_CALCULATION_REVISION
    if finance is not None:
        # The Runs owns the exact exercised projection; its native reference identifies
        # the separately retained acquisition input, not a later current SEC lookup.
        constituents = sha256()
        for model in financial_models:
            constituents.update(canonical_json(model.model_dump(mode="json")).encode() + b"\n")
        financial_descriptor: dict[str, JsonValue] = {
            "directory_sha256": finance.sec.directory_sha256,
            "directory_received_at": finance.sec.directory_received_at.isoformat()
            if finance.sec.directory_received_at is not None
            else None,
            "listing_sha256": finance.sec.listing_sha256,
            "session": technical.price_session.isoformat(),
            "cutoff_at": evaluation_time.isoformat(),
            "financial_inputs_sha256": constituents.hexdigest(),
            "unbound_sha256": sha256(canonical_json(finance.sec.unbound).encode()).hexdigest(),
        }
        inputs["financial"] = InputSnapshot(
            kind="native_l1",
            reference=finance.reference,
            descriptor=financial_descriptor,
            sha256=sha256(canonical_json(financial_descriptor).encode()).hexdigest(),
        )
        model_ids = ("technical_analysis", "company_financials")
        policy = USMultiPathPolicy()
        revision += f"-{US_FINANCIAL_REVISION}-{inputs['financial'].sha256}"
    generation_id = (
        f"models-us-{technical.price_session}-{source.sha256}-{revision}-{policy.method}"
    )
    plan = GenerationSubject(scope="stock", model_ids=model_ids)
    header = GenerationMetadata(
        schema_version=2,
        generation_id=generation_id,
        market="US",
        as_of=technical.price_session,
        evaluation_time=evaluation_time,
        inputs=inputs,
        subject_plan=dict.fromkeys(subjects, plan),
    )
    selection = ScreeningSelection(generation_id, subjects, USDiscoverySelection(policy, rows))
    ModelGenerationStore(path).publish_stream(
        ModelGenerationStream(header, subjects, iter((*technical.models, *financial_models)))
    )
    ScreeningSelectionStore(path).publish(f"selection-{generation_id}-{policy.method}", selection)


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
    if ready is not None and not ready.technical.cutoff_at <= _evaluation_time(ready) <= cutoff:
        ready = None
    if ready is not None and ready.financial is not None and previous is not None:
        incomplete_base = incomplete_sec_replay_base(ready.financial.reference)
        # Prepared can advance independently; retain the already admitted complete pair.
        if incomplete_base is not None and would_downgrade_sec_replay(
            incomplete_base, previous_financial_reference(previous)
        ):
            ready = None
    store = ScreeningSelectionStore(next_runs)
    if previous is not None and store.retain_latest_us(
        previous,
        unless_newer=(ready.technical.price_session, _evaluation_time(ready))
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
            if ready.financial is not None:
                if (
                    previous is not None
                    and previous_financial_reference(previous) is not None
                    and store.retain_latest_us(previous)
                ):
                    return "retained"
                # Before financial rollout, keep the baseline technical-only result on failure.
                return seed_us_publication(
                    next_runs,
                    previous=previous,
                    ready=replace(ready, financial=None),
                    source_key=source_key,
                    cutoff=cutoff,
                )
            if previous is not None and store.retain_latest_us(previous):
                return "retained"
        else:
            return "published"
    return "absent"
