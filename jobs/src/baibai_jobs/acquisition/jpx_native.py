"""Capture JPX originals into a receipt-only stage, without L2 projection."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, date, datetime
from pathlib import Path

from baibai_engine.data_collection.providers.jpx.discovery import (
    EARNINGS_INDEX_URL,
    FILING_DEADLINES_COLLECTION,
    FILING_DEADLINES_RESOURCE,
    FILING_DEADLINES_URL,
    REGULATION_URLS,
    earnings_urls,
)
from baibai_engine.data_collection.providers.jpx.http import JPXHTTP
from baibai_engine.data_collection.providers.jpx.models import JPXAcquisitionError, JPXResponse
from baibai_engine.data_collection.providers.jpx.receipt_store import (
    open_receipts,
    validate_receipts,
)
from baibai_engine.data_collection.providers.jpx.receipts import (
    JPXBundleError,
    complete_bundle,
    create_bundle,
    declare_bundle_resources,
    read_complete_bundle,
    retain_bundle_response,
)
from baibai_engine.data_collection.providers.jpx.supervision import (
    ReasonResource,
    current_supervision_rows,
    reason_resources,
)
from baibai_engine.data_collection.receipts.merge import copy_originals
from baibai_engine.storage.json import write_json_atomic

PriorLoader = Callable[[date, datetime], Path | None]


def _pdf_response(response: JPXResponse) -> bool:
    return response.content_type.split(";", 1)[
        0
    ].strip().lower() == "application/pdf" and response.body.startswith(b"%PDF-")


def _reusable_reasons(
    prior: sqlite3.Connection,
    resources: tuple[ReasonResource, ...],
    *,
    asof: date,
    started: datetime,
) -> dict[str, str]:
    """Read only matching original receipt identities, never a derived projection."""
    validate_receipts(prior)
    result = {}
    for resource in resources:
        rows = prior.execute(
            "SELECT b.bundle_id FROM jpx_source_bundles b "
            "JOIN jpx_source_responses r USING(bundle_id) "
            "WHERE b.collection_name='regulation_reasons' AND b.completed_at_utc IS NOT NULL "
            "AND b.asof_date<=? AND b.completed_at_utc<=? "
            "AND r.resource_name=? AND r.requested_url=? "
            "ORDER BY b.completed_at_utc DESC,b.bundle_id DESC",
            (
                asof.isoformat(),
                started.isoformat(timespec="microseconds"),
                resource.name,
                resource.url,
            ),
        )
        for (bundle_id,) in rows:
            bundle = read_complete_bundle(prior, bundle_id)
            if bundle.expected_resources == ((resource.name, resource.url),) and _pdf_response(
                bundle.responses[0].response
            ):
                result[resource.name] = bundle_id
                break
    return result


def _acquire_reasons(
    conn: sqlite3.Connection,
    resources: tuple[ReasonResource, ...],
    client: JPXHTTP,
    *,
    asof: date,
    started: datetime,
    prior_loader: PriorLoader | None,
    bundle_ids: list[str],
) -> dict[str, object]:
    reused = 0
    failures: list[dict[str, str]] = []
    if resources and prior_loader is not None:
        prior_path = prior_loader(asof, started)
        if prior_path is not None:
            with closing(
                sqlite3.connect(prior_path.resolve().as_uri() + "?mode=ro", uri=True)
            ) as prior:
                reusable = _reusable_reasons(prior, resources, asof=asof, started=started)
                with conn:
                    for table in ("jpx_source_bundles", "jpx_source_responses"):
                        copy_originals(
                            prior,
                            conn,
                            table,
                            [(key,) for key in reusable.values()],
                            selection="bundle_id",
                        )
                bundle_ids.extend(reusable.values())
                reused = len(reusable)
        else:
            reusable = {}
    else:
        reusable = {}
    acquired = 0
    for resource in resources:
        if resource.name in reusable:
            continue
        reason_bundle = create_bundle(
            conn, "regulation_reasons", asof, started, ((resource.name, resource.url),)
        )
        bundle_ids.append(reason_bundle)
        try:
            response = client.fetch(resource.url)
            retain_bundle_response(conn, reason_bundle, resource.name, response)
            if not _pdf_response(response):
                raise JPXAcquisitionError("JPX reason response is not PDF")
            complete_bundle(conn, reason_bundle)
            acquired += 1
        except (JPXAcquisitionError, JPXBundleError) as exc:
            failures.append({"resource_name": resource.name, "error": type(exc).__name__})
    return {"expected": len(resources), "received": acquired, "reused": reused, "failed": failures}


def _acquire_filing_deadlines(
    conn: sqlite3.Connection,
    client: JPXHTTP,
    *,
    asof: date,
    started: datetime,
    bundle_ids: list[str],
) -> dict[str, object]:
    # Do not make any of the four existing regulation sources depend on this page.
    bundle = create_bundle(
        conn,
        FILING_DEADLINES_COLLECTION,
        asof,
        started,
        ((FILING_DEADLINES_RESOURCE, FILING_DEADLINES_URL),),
    )
    bundle_ids.append(bundle)
    try:
        response = client.fetch(FILING_DEADLINES_URL)
        retain_bundle_response(conn, bundle, FILING_DEADLINES_RESOURCE, response)
        if response.content_type.split(";", 1)[0].strip().lower() != "text/html":
            raise JPXAcquisitionError("JPX extension-list response is not HTML")
        complete_bundle(conn, bundle)
        return {"status": "received"}
    except (JPXAcquisitionError, JPXBundleError) as error:
        return {"status": "failed", "error": type(error).__name__}


def acquire(
    source: str,
    asof: date,
    directory: Path,
    client: JPXHTTP,
    *,
    prior_loader: PriorLoader | None = None,
) -> bool:
    if source not in {"jpx-earnings", "jpx-regulations"}:
        raise ValueError("unsupported JPX source")
    directory.mkdir(parents=True, exist_ok=True)
    if (directory / "receipts.sqlite").exists() or (directory / "result.json").exists():
        raise FileExistsError("use a new private handoff directory")
    started = datetime.now(UTC)
    error: str | None = None
    supervision_status: dict[str, object] = {}
    with closing(open_receipts(directory / "receipts.sqlite")) as conn:
        collection = "earnings_calendar" if source == "jpx-earnings" else "regulations"
        resources = None if source == "jpx-earnings" else tuple(REGULATION_URLS.items())
        bundle = create_bundle(conn, collection, asof, started, resources)
        bundle_ids = [bundle]
        try:
            if source == "jpx-earnings":
                index = client.fetch(EARNINGS_INDEX_URL)
                retain_bundle_response(conn, bundle, "index", index)
                urls = earnings_urls(index.body, index.requested_url, index.content_type)
                resources = (
                    ("index", index.requested_url),
                    *((f"workbook:{number}", url) for number, url in enumerate(urls)),
                )
                declare_bundle_resources(conn, bundle, resources)
                pending = resources[1:]
            else:
                assert resources is not None
                pending = resources
            supervision: JPXResponse | None = None
            for name, url in pending:
                response = client.fetch(url)
                retain_bundle_response(conn, bundle, name, response)
                if name == "整理銘柄":
                    supervision = response
            if source == "jpx-regulations":
                assert supervision is not None
                rows = current_supervision_rows(
                    supervision.body, supervision.requested_url, supervision.content_type
                )
                assert rows is not None
                # Successful current list is independent of optional reason PDFs.
                complete_bundle(conn, bundle)
                supervision_status["supervision_list_status"] = "received"
                report = _acquire_reasons(
                    conn,
                    reason_resources(rows),
                    client,
                    asof=asof,
                    started=started,
                    prior_loader=prior_loader,
                    bundle_ids=bundle_ids,
                )
                supervision_status["supervision_reasons"] = report
                if report["failed"]:
                    error = "JPXReasonAcquisitionError"
                supervision_status[FILING_DEADLINES_COLLECTION] = _acquire_filing_deadlines(
                    conn, client, asof=asof, started=started, bundle_ids=bundle_ids
                )
            else:
                complete_bundle(conn, bundle)
        except Exception as exc:
            # Keep each original already received, even if a later request fails.
            error = type(exc).__name__
    write_json_atomic(
        directory / "result.json",
        {
            "source": source,
            "asof": asof.isoformat(),
            "started_at": started.isoformat(),
            "bundle_ids": bundle_ids,
            "acquisition": {"status": "failed" if error else "received", "error": error},
            **supervision_status,
        },
    )
    return error is None
