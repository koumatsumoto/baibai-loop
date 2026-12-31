"""JPX original bundles with collection-specific replacement scopes."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from baibai_engine.data_collection.providers.jpx.discovery import (
    FILING_DEADLINES_COLLECTION,
    FILING_DEADLINES_RESOURCE,
    FILING_DEADLINES_URL,
)
from baibai_engine.data_collection.providers.jpx.receipt_store import (
    open_receipts,
    validate_receipts,
)
from baibai_engine.data_collection.providers.jpx.receipts import (
    JPXBundleError,
    read_complete_bundle,
)
from baibai_engine.data_collection.receipts.merge import copy_originals
from baibai_engine.machine_analysis.observations.disclosures.capital_policy import (
    CapitalPolicyError,
)
from baibai_engine.machine_analysis.observations.disclosures.delistings import DelistingSourceError
from baibai_engine.machine_analysis.observations.disclosures.jpx_decode import (
    parse_filing_deadline_extensions,
)
from baibai_engine.machine_analysis.observations.disclosures.jpx_models import JPXProviderError
from baibai_engine.machine_analysis.observations.disclosures.jpx_rebuild import rebuild_jpx_snapshot
from baibai_engine.machine_analysis.observations.financials.capital_action_pdf import (
    extract_capital_action_observation,
)
from baibai_engine.machine_analysis.observations.financials.forecast_pdf import extract_forecast_pdf
from baibai_engine.machine_analysis.observations.financials.pdf_statements import extract_pdf
from baibai_engine.primitives.time import JST
from baibai_engine.storage.sqlite.source_cache.schema import open_connection
from baibai_jobs.integration.replay_result import ReplayResult

# These three owners replace their entire current view. Regulations replace only
# one as-of day. Keep these contracts explicit rather than using a provider LWW.
_GLOBAL_COLLECTIONS = {"earnings_calendar", "capital_policy", "delistings"}
_COLLECTIONS = _GLOBAL_COLLECTIONS | {"regulations", "financial_statements", "capital_actions"}


JPX_COLLECTION_BY_SOURCE = {
    "jpx-earnings": "earnings_calendar",
    "jpx-regulations": "regulations",
    "jpx-financial-pdfs": "financial_statements",
    "jpx-capital-actions": "capital_actions",
}


def jpx_bundle_ids(report: object) -> tuple[str, ...]:
    values = report.get("bundle_ids") if isinstance(report, dict) else None
    if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
        raise ValueError("invalid JPX handoff bundle_ids")
    return tuple(values)


def replay_jpx_handoff(source: str, database: Path, directory: Path) -> ReplayResult:
    if source not in JPX_COLLECTION_BY_SOURCE:
        raise ValueError("unsupported market handoff source")
    report = json.loads((directory / "result.json").read_text(encoding="utf-8"))
    if not isinstance(report, dict) or report.get("source") != source:
        raise ValueError("handoff source differs from the publication plan")
    return import_handoff(
        directory / "receipts.sqlite",
        database,
        jpx_bundle_ids(report),
        collection=JPX_COLLECTION_BY_SOURCE[source],
    )


def export_handoff(
    source: Path, output: Path, *, since: datetime, collection: str
) -> tuple[str, ...]:
    if output.exists():
        raise FileExistsError(output)
    if collection not in _COLLECTIONS or since.tzinfo is None:
        raise ValueError("invalid JPX handoff selection")
    with (
        closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as raw,
        closing(open_receipts(output)) as target,
        target,
    ):
        validate_receipts(raw)
        raw.execute("BEGIN")
        bundles = tuple(
            row[0]
            for row in raw.execute(
                "SELECT bundle_id FROM jpx_source_bundles "
                "WHERE collection_name = ? AND started_at_utc >= ? "
                "ORDER BY started_at_utc, bundle_id",
                (collection, since.astimezone(UTC).isoformat(timespec="microseconds")),
            )
        )
        if collection == "regulations" and bundles:
            # A list replay must retain its same-batch optional receipts and
            # exact reused prior originals referenced by the projection.
            reason_ids: set[str] = set()
            for bundle_id in bundles:
                reason_ids.update(
                    row[0]
                    for row in raw.execute(
                        "SELECT r.bundle_id FROM jpx_source_bundles r,jpx_source_bundles l "
                        "WHERE l.bundle_id=? "
                        "AND r.collection_name IN ('regulation_reasons',"
                        "'filing_deadline_extensions') "
                        "AND r.started_at_utc=l.started_at_utc",
                        (bundle_id,),
                    )
                )
                reason_ids.update(
                    row[0]
                    for row in raw.execute(
                        "SELECT DISTINCT reason_bundle_id FROM jpx_regulation_flags "
                        "WHERE list_bundle_id=? AND reason_bundle_id IS NOT NULL",
                        (bundle_id,),
                    )
                )
            bundles = bundles + tuple(sorted(reason_ids))
        for table in ("jpx_source_bundles", "jpx_source_responses"):
            copy_originals(raw, target, table, [(key,) for key in bundles], selection="bundle_id")
    return bundles


def import_handoff(
    source: Path, target: Path, bundle_ids: tuple[str, ...], *, collection: str
) -> ReplayResult:
    if collection not in _COLLECTIONS:
        raise ValueError("invalid JPX handoff collection")
    if not bundle_ids:
        raise ValueError("JPX handoff requires an original bundle")
    filing_deadline_ids: set[str] = set()
    with (
        closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as raw,
        closing(open_connection(target)) as conn,
    ):
        validate_receipts(raw)
        scopes = set()
        for bundle_id in bundle_ids:
            row = raw.execute(
                "SELECT collection_name, asof_date FROM jpx_source_bundles WHERE bundle_id = ?",
                (bundle_id,),
            ).fetchone()
            if row is None or (
                row[0] != collection
                and not (
                    collection == "regulations"
                    and row[0] in {"regulation_reasons", FILING_DEADLINES_COLLECTION}
                )
            ):
                raise ValueError("JPX handoff differs from the selected collection")
            if row[0] == collection:
                scopes.add(row[1] if collection == "regulations" else "current")
            elif row[0] == FILING_DEADLINES_COLLECTION:
                filing_deadline_ids.add(bundle_id)
        if not scopes:
            raise ValueError("JPX handoff requires the parent collection")
        with conn:
            added = sum(
                copy_originals(
                    raw, conn, table, [(key,) for key in bundle_ids], selection="bundle_id"
                )
                for table in ("jpx_source_bundles", "jpx_source_responses")
            )
        if collection in {"financial_statements", "capital_actions"}:
            # Additive originals, never provider-wide latest-wins or replacement.
            # L2 is deterministic on fixed read; report unsupported inputs here too.
            failures = []
            for bundle_id in bundle_ids:
                try:
                    bundle = read_complete_bundle(conn, bundle_id)
                    for receipt in bundle.responses:
                        response = receipt.response
                        if (
                            response.content_type.split(";", 1)[0].strip().lower()
                            != "application/pdf"
                        ):
                            raise ValueError("financial PDF media type differs from its collection")
                        prefix = "pdf:"
                        if collection == "capital_actions":
                            observation = extract_capital_action_observation(
                                response.body,
                                source_url=response.requested_url,
                                received_at=response.received_at,
                                # Classify at capture, not the model evaluation or bundle date.
                                as_of=response.received_at.astimezone(JST).date(),
                                known_at=response.received_at,
                            )
                            if observation is None:
                                raise ValueError("unsupported capital action PDF")
                            disclosure_number = observation.disclosure_number
                        else:
                            prefix = (
                                "forecast:"
                                if receipt.resource_name.startswith("forecast:")
                                else "pdf:"
                            )
                            extract = extract_forecast_pdf if prefix == "forecast:" else extract_pdf
                            statement = extract(
                                content=response.body,
                                source_url=response.requested_url,
                                received_at=response.received_at,
                                bundle_id=bundle_id,
                                resource_name=receipt.resource_name,
                            )
                            if statement.reason:
                                failures.append(
                                    {"bundle_id": bundle_id, "reason": statement.reason}
                                )
                            disclosure_number = statement.disclosure_number
                        if receipt.resource_name != prefix + disclosure_number:
                            raise ValueError("financial PDF resource differs from disclosure")
                except (JPXBundleError, ValueError) as error:
                    failures.append({"bundle_id": bundle_id, "reason": str(error)})
            return ReplayResult(
                report={
                    "raw_rows_added": added,
                    "retained_bundles": list(bundle_ids),
                    "projection_failures": failures,
                },
                complete=not failures,
            )
        selected = []
        incomplete: set[str] = set()
        for scope in scopes:
            candidates = conn.execute(
                "SELECT bundle_id FROM jpx_source_bundles WHERE collection_name = ? "
                "AND (? = 'current' OR asof_date = ?) AND completed_at_utc IS NOT NULL "
                "ORDER BY completed_at_utc DESC, bundle_id DESC LIMIT 1",
                (collection, scope, scope),
            ).fetchone()
            if candidates:
                selected.append(candidates[0])
        # Rebuild already verifies and decompresses every selected bundle.
        optional_incomplete: set[str] = set()
        optional_invalid: set[str] = set()
        for bundle_id in bundle_ids:
            if bundle_id in selected:
                continue
            try:
                original = read_complete_bundle(conn, bundle_id)
                if bundle_id in filing_deadline_ids:
                    if original.expected_resources != (
                        (FILING_DEADLINES_RESOURCE, FILING_DEADLINES_URL),
                    ):
                        raise JPXProviderError("unexpected filing extension manifest")
                    (receipt,) = original.responses
                    response = receipt.response
                    parse_filing_deadline_extensions(
                        response.body, response.requested_url, response.content_type
                    )
            except JPXBundleError:
                if bundle_id in filing_deadline_ids:
                    optional_incomplete.add(bundle_id)
                else:
                    incomplete.add(bundle_id)
            except JPXProviderError:
                optional_invalid.add(bundle_id)
    replayed, failed = [], []
    for bundle_id in selected:
        try:
            rebuild_jpx_snapshot(target, bundle_id)
        except (JPXProviderError, DelistingSourceError, CapitalPolicyError, ValueError) as error:
            if isinstance(error, JPXBundleError):
                incomplete.add(bundle_id)
            failed.append(bundle_id)
        else:
            replayed.append(bundle_id)
    return ReplayResult(
        report={
            "raw_rows_added": added,
            "retained_bundles": list(bundle_ids),
            "replayed_bundles": replayed,
            "incomplete_bundles": [key for key in bundle_ids if key in incomplete],
            "projection_failures": failed,
            **(
                {
                    "filing_deadline_extensions_incomplete": sorted(optional_incomplete),
                    "filing_deadline_extensions_invalid": sorted(optional_invalid),
                }
                if filing_deadline_ids
                else {}
            ),
        },
        complete=not (incomplete or failed),
    )
