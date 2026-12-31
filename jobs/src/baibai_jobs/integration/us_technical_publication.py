"""同じ次回Runsに、固定済みの米国テクニカルまたは直前の発行物だけを残す。"""

from __future__ import annotations

import logging
import re
import sqlite3
from dataclasses import replace
from datetime import date, datetime
from hashlib import sha256
from itertools import chain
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
from baibai_engine.machine_analysis.generation.query import read_model_inputs
from baibai_engine.machine_analysis.generation.store import ModelGenerationStore
from baibai_engine.machine_analysis.models.market_context.us_industry import (
    US_INDUSTRY_CALCULATION_REVISION,
    USIndustryMarketObservation,
    read_saved_us_industry_market_observation,
)
from baibai_engine.machine_analysis.screening.contracts import (
    ScreeningSelection,
    USDiscoverySelection,
    USFinancialSelection,
    USMultiPathPolicy,
    USSelectionRow,
    USTechnicalPolicy,
)
from baibai_engine.machine_analysis.screening.financial_discovery_contract import GrowthDiscovery
from baibai_engine.machine_analysis.screening.selection_query import (
    read_latest_publication_input,
    read_publication_headers,
)
from baibai_engine.machine_analysis.screening.selection_store import ScreeningSelectionStore
from baibai_engine.machine_analysis.screening.us_financial_projection import (
    US_FINANCIAL_REVISION,
    project_us_listing_financials,
)
from baibai_engine.primitives.json import encode_json
from baibai_jobs.acquisition.us_history_boundaries import BOUNDARY_SOURCE_KEY
from baibai_jobs.integration.us_daily_plan import TECHNICAL_STARTER_SESSIONS
from baibai_jobs.integration.us_technical_input import (
    US_TECHNICAL_CALCULATION_REVISION,
    ReadyUSSplit,
)


def _previous_us_input(
    previous: Path | None, name: str, *, known_at: datetime | None = None
) -> InputSnapshot | None:
    if previous is None:
        return None
    try:
        return read_latest_publication_input(previous, market="US", name=name, known_at=known_at)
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


def previous_admitted_history_sha256(
    previous: Path | None,
    *,
    source_key: str,
    split_sha256: str,
    boundary_sha256: str | None,
    known_at: datetime,
) -> str | None:
    """One prior accepted exact split's history proof, not data from a later edition."""
    source = _previous_us_input(previous, "split", known_at=known_at)
    if (
        source is None
        or source.kind != "native_l1"
        or source.reference != source_key
        or source.descriptor is None
        or source.descriptor.get("split_sha256") != split_sha256
        or sha256(encode_json(source.descriptor).encode()).hexdigest() != source.sha256
    ):
        return None
    assert previous is not None
    try:
        # Distinguish actual absence from a malformed old boundary descriptor;
        # the latter cannot prove that both generations have the same scope.
        boundary = read_latest_publication_input(
            previous, market="US", name="history_boundaries", known_at=known_at
        )
    except ValueError:
        return None
    if boundary is None:
        if boundary_sha256 is not None:
            return None
    elif (
        boundary_sha256 is None
        or boundary.kind != "native_l1"
        or boundary.reference != BOUNDARY_SOURCE_KEY
        or boundary.descriptor is None
        or boundary.descriptor.get("receipts_sha256") != boundary_sha256
        or sha256(encode_json(boundary.descriptor).encode()).hexdigest() != boundary.sha256
    ):
        return None
    digest = source.descriptor.get("admitted_history_sha256")
    return digest if isinstance(digest, str) and re.fullmatch("[0-9a-f]{64}", digest) else None


def previous_financial_reference(previous: Path | None) -> str | None:
    source = _previous_us_input(previous, "financial")
    return source.reference if source is not None else None


def previous_financial_cutoff(previous: Path | None) -> datetime | None:
    source = _previous_us_input(previous, "financial")
    if source is None or source.descriptor is None:
        return None
    raw = source.descriptor.get("cutoff_at")
    if not isinstance(raw, str):
        return None
    try:
        clock = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return clock if clock.utcoffset() is not None else None


def previous_history_boundaries_sha256(previous: Path | None) -> str | None:
    source = _previous_us_input(previous, "history_boundaries")
    if source is None or source.reference != BOUNDARY_SOURCE_KEY or source.descriptor is None:
        return None
    digest = source.descriptor.get("receipts_sha256")
    return digest if isinstance(digest, str) and re.fullmatch("[0-9a-f]{64}", digest) else None


def _evaluation_time(ready: ReadyUSSplit) -> datetime:
    price_or_financial = (
        ready.financial.sec.cutoff if ready.financial else ready.technical.cutoff_at
    )
    return max(price_or_financial, ready.history_boundaries_received_at or price_or_financial)


def _split_progress(ready: ReadyUSSplit, previous: Path) -> int:
    """Compare actual price input progress independently of optional financial timing."""
    original = _previous_us_input(previous, "split")
    saved = original.descriptor if original is not None else None
    if saved is None:
        return 0
    session, cutoff = saved.get("session"), saved.get("cutoff_at")
    if not isinstance(session, str) or not isinstance(cutoff, str):
        return 0
    try:
        prior_day, prior_cutoff = date.fromisoformat(session), datetime.fromisoformat(cutoff)
    except ValueError:
        return 0
    if prior_cutoff.utcoffset() is None:
        return 0
    now = (ready.technical.price_session, ready.technical.cutoff_at)
    then = (prior_day, prior_cutoff)
    return (now > then) - (now < then)


def _unresolved_financial(reason: str) -> USFinancialSelection:
    return USFinancialSelection(
        growth=GrowthDiscovery("input_unresolved", (), (reason,)), operating_recovery=None
    )


def _publish(path: Path, ready: ReadyUSSplit, source_key: str) -> None:
    technical = ready.technical
    technical.require_publication_scope()
    finance = ready.financial
    evaluation_time = _evaluation_time(ready)
    financial_models: list[GeneratedModel] = []
    financial_rows: dict[str, USFinancialSelection] = {}
    unbound: dict[str, str] = {}
    if finance is not None:
        for row in technical.rows:
            subject = row.target.instrument_id
            association = finance.sec.by_instrument.get(subject)
            if association is None:
                reason = finance.sec.unbound.get(subject, "sec_financial_not_supplied")
                unbound[subject] = reason
                financial_rows[subject] = _unresolved_financial(reason)
                continue
            try:
                if subject in finance.sec.unbound:
                    raise ValueError("US stock carries contradictory SEC associations")
                operands = finance.operands_by_instrument
                operand = operands.get(subject)
                if operand is not None and operand.issuer_cik != association.issuer_cik:
                    operands = {}  # Keep the actual issuer; discard another issuer's operands.
                result = project_us_listing_financials(
                    subject,
                    row.target.listing_key,
                    price_session=technical.price_session,
                    price_ready=row.technical.price_ready,
                    cutoff=finance.sec.cutoff,
                    sec=finance.sec,
                    operands_by_instrument=operands,
                )
            except ValueError:
                reason = "sec_association_unverified"
                unbound[subject] = reason
                financial_rows[subject] = _unresolved_financial(reason)
                continue
            if result.model is not None:
                financial_models.append(result.model)
            financial_rows[subject] = USFinancialSelection(
                growth=result.discovery.growth,
                operating_recovery=result.discovery.operating_recovery,
                common_stock=result.common_stock,
                recovery_input_gap=result.discovery.recovery_input_gap,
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
    if technical.admitted_history_sha256 is not None:
        descriptor["admitted_history_sha256"] = technical.admitted_history_sha256
    source = InputSnapshot(
        kind="native_l1",
        reference=source_key,
        descriptor=descriptor,
        sha256=sha256(encode_json(descriptor).encode()).hexdigest(),
    )
    inputs = {"split": source}
    if (
        ready.history_boundaries_sha256 is not None
        and ready.history_boundaries_received_at is not None
    ):
        boundary_descriptor: dict[str, JsonValue] = {
            "received_at": ready.history_boundaries_received_at.isoformat(),
            "receipts_sha256": ready.history_boundaries_sha256,
        }
        inputs["history_boundaries"] = InputSnapshot(
            kind="native_l1",
            reference=BOUNDARY_SOURCE_KEY,
            descriptor=boundary_descriptor,
            sha256=sha256(encode_json(boundary_descriptor).encode()).hexdigest(),
        )
    model_ids: tuple[str, ...] = ("technical_analysis",)
    policy: USTechnicalPolicy | USMultiPathPolicy = USTechnicalPolicy()
    revision = US_TECHNICAL_CALCULATION_REVISION
    if ready.history_boundaries_sha256 is not None:
        revision += f"-{ready.history_boundaries_sha256}"
    if finance is not None:
        # The Runs owns the exact exercised projection; its native reference identifies
        # the separately retained acquisition input, not a later current SEC lookup.
        constituents = sha256()
        for model in financial_models:
            # GeneratedModel preserves an already-validated JSON payload.
            constituents.update(encode_json(dict(model)).encode() + b"\n")
        financial_descriptor: dict[str, JsonValue] = {
            "directory_sha256": finance.sec.directory_sha256,
            "directory_received_at": finance.sec.directory_received_at.isoformat()
            if finance.sec.directory_received_at is not None
            else None,
            "listing_sha256": finance.sec.listing_sha256,
            "session": technical.price_session.isoformat(),
            "cutoff_at": finance.sec.cutoff.isoformat(),
            "financial_inputs_sha256": constituents.hexdigest(),
            "unbound_sha256": sha256(encode_json(unbound).encode()).hexdigest(),
        }
        inputs["financial"] = InputSnapshot(
            kind="native_l1",
            reference=finance.reference,
            descriptor=financial_descriptor,
            sha256=sha256(encode_json(financial_descriptor).encode()).hexdigest(),
        )
        model_ids = ("technical_analysis", "company_financials")
        policy = USMultiPathPolicy()
        revision += f"-{US_FINANCIAL_REVISION}-{inputs['financial'].sha256}"
    subject_plan = dict.fromkeys(subjects, GenerationSubject(scope="stock", model_ids=model_ids))
    shared: tuple[GeneratedModel, ...] = ()
    observation = ready.us_industry
    if (
        observation is not None
        and observation.split_sha256 == ready.sha256
        and observation.latest_session == technical.price_session
        and observation.us_session_close_at == technical.closed_at
        and technical.closed_at <= observation.received_at <= technical.cutoff_at
    ):
        # One descriptive benchmark pair, not issuer exposure, a valuation or a candidate.
        context_revision = US_INDUSTRY_CALCULATION_REVISION
        shared = (
            GeneratedModel.model_validate(
                {
                    "model_id": "market_context",
                    "subject": "market",
                    "calculation_revision": context_revision,
                    "payload": {"us_industry": observation.to_dict()},
                }
            ),
        )
        subject_plan["market"] = GenerationSubject(scope="market", model_ids=("market_context",))
        revision += f"-{context_revision}"
    generation_id = (
        f"models-us-{technical.price_session}-{source.sha256}-{revision}-{policy.method}"
    )
    header = GenerationMetadata(
        schema_version=2,
        generation_id=generation_id,
        market="US",
        as_of=technical.price_session,
        evaluation_time=evaluation_time,
        inputs=inputs,
        subject_plan=subject_plan,
    )
    selection = ScreeningSelection(generation_id, subjects, USDiscoverySelection(policy, rows))
    ModelGenerationStore(path).publish_stream(
        ModelGenerationStream(header, subjects, chain(technical.models, financial_models, shared))
    )
    ScreeningSelectionStore(path).publish(f"selection-{generation_id}-{policy.method}", selection)


def read_admitted_us_industry(
    path: Path, *, source_key: str, cutoff: datetime
) -> USIndustryMarketObservation | None:
    """Read only the selected US shared row in the owner's private next Runs."""
    if cutoff.utcoffset() is None:
        return None
    try:
        head = read_publication_headers(path, selection_ids={"US": None})["US"]
        if head is None:
            return None
        saved = read_model_inputs(head.generation_id, subjects=("market",), path=path, market="US")
        if saved is None or (saved.as_of, saved.evaluation_time) != (
            head.model_as_of,
            head.evaluation_time,
        ):
            return None
        source = saved.inputs.get("split")
        row = saved.result("market_context", "market")
        if (
            source is None
            or source.kind != "native_l1"
            or source.reference != source_key
            or source.descriptor is None
            or row is None
            or row.calculation_revision != US_INDUSTRY_CALCULATION_REVISION
            or saved.evaluation_time > cutoff
        ):
            return None
        descriptor = source.descriptor
        raw_cutoff = descriptor.get("cutoff_at")
        if descriptor.get("basis") != "fixed_vendor_split_at_receipt" or not isinstance(
            raw_cutoff, str
        ):
            return None
        split_cutoff = datetime.fromisoformat(raw_cutoff)
        if split_cutoff.utcoffset() is None or split_cutoff > saved.evaluation_time:
            return None
        observation = read_saved_us_industry_market_observation(
            row.payload.get("us_industry"), cutoff_at=split_cutoff
        )
        if (
            observation is None
            or descriptor.get("split_sha256") != observation.split_sha256
            or descriptor.get("session") != observation.latest_session.isoformat()
            or saved.as_of != observation.latest_session
        ):
            return None
        return observation
    except ValueError:
        # Optional malformed observation/header is not a new source or observation.
        return None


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
    if ready is not None:
        technical = ready.technical
        if (
            technical.cutoff_at.utcoffset() is None
            or technical.cutoff_at > cutoff
            or (
                ready.history_boundaries_received_at is not None
                and ready.history_boundaries_received_at > cutoff
            )
        ):
            ready = None
        elif (finance := ready.financial) is not None and (
            (finance.sec.price_session, finance.sec.price_close_at)
            != (technical.price_session, technical.closed_at)
            or finance.sec.cutoff.utcoffset() is None
            or not technical.cutoff_at <= finance.sec.cutoff <= cutoff
        ):
            ready = replace(ready, financial=None)

    store = ScreeningSelectionStore(next_runs)
    if previous is not None:
        progress = _split_progress(ready, previous) if ready is not None else 0
        same_split_change = False
        if progress == 0 and ready is not None and ready.history_boundaries_sha256 is not None:
            prior_finance = previous_financial_cutoff(previous)
            finance_cutoff = ready.financial.sec.cutoff if ready.financial is not None else None
            if prior_finance is not None and (
                finance_cutoff is None or finance_cutoff < prior_finance
            ):
                ready = None
            else:
                # A retained notice can set the group clock later than either SEC input.
                # Compare the two finance observations on their own clock.
                same_split_change = (
                    ready.history_boundaries_sha256 != previous_history_boundaries_sha256(previous)
                    or (
                        finance_cutoff is not None
                        and (prior_finance is None or finance_cutoff > prior_finance)
                        and ready.sha256 == previous_source_sha256(previous, source_key)
                    )
                )
        if (
            progress <= 0
            and not same_split_change
            and store.retain_latest_us(
                previous,
                unless_newer=(ready.technical.price_session, _evaluation_time(ready))
                if ready is not None and progress == 0
                else None,
            )
        ):
            return "retained"
    if ready is not None:
        try:
            _publish(next_runs, ready, source_key)
        except (ValueError, sqlite3.IntegrityError):
            logging.getLogger(__name__).warning("US model or selection rejected")
            # A rejected selection may follow a committed generation. Neither is published.
            # This path belongs solely to this attempt and has never contained JP or prior US.
            next_runs.unlink(missing_ok=True)
            if ready.financial is not None:
                # Invalid optional data must not replace or delay valid new technical input.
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
