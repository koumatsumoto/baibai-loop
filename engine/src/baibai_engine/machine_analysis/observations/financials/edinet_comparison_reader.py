"""固定した入力から保存原本を読む。履歴ごとの比較を返し、最新値へ集約しない。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from threading import Lock
from typing import Any, TextIO

from pydantic import JsonValue

from baibai_engine.data_collection.providers.edinet.annual_filings import (
    annual_filing_lineage,
    usable_document,
)
from baibai_engine.data_collection.providers.edinet.archive_native import FixedEdinetArchives
from baibai_engine.data_collection.providers.edinet.document_events import (
    QuarantinedDocumentEvent,
)
from baibai_engine.data_collection.providers.edinet.fields import (
    filing_submitted_at,
    is_usable_filing_status,
    parse_sec_code,
)
from baibai_engine.data_collection.providers.edinet.models import EDINETProviderError
from baibai_engine.machine_analysis.observations.disclosures.edinet_document_store import (
    ObservedFilingHistory,
)
from baibai_engine.machine_analysis.observations.financials.edinet_comparison_models import (
    FilingComparisons,
)
from baibai_engine.machine_analysis.observations.financials.edinet_comparisons import (
    COMPARISON_PERIOD_BY_DOC_TYPE,
    CONFIRMED_NON_IFRS,
    extract_comparisons,
    reusable_comparison_seed,
)
from baibai_engine.machine_analysis.observations.financials.edinet_facts.models import (
    filing_identity,
)


def _annual_parent_ticker(
    doc_id: str, by_id: Mapping[str, dict[str, Any]], blocked_ids: set[str | None]
) -> str | None:
    """A sparse annual correction may name its security through an unambiguous prior family."""
    lineage = annual_filing_lineage(doc_id, by_id)
    if not lineage or not (root_code := lineage[-1].get("secCode")):
        return None
    issuers = {str(doc["edinetCode"]) for doc in lineage if doc.get("edinetCode")}
    if len(issuers) > 1:
        return None
    try:
        ticker = parse_sec_code(root_code)
        submitted = filing_submitted_at(str(lineage[0].get("submitDateTime") or ""))
        for ancestor in lineage[1:]:
            if str(ancestor["docID"]) in blocked_ids or not is_usable_filing_status(
                ancestor.get("legalStatus"),
                ancestor.get("disclosureStatus"),
                ancestor.get("withdrawalStatus"),
            ):
                return None
            if (code := ancestor.get("secCode")) and parse_sec_code(code) != ticker:
                return None
            parent_submitted = filing_submitted_at(str(ancestor.get("submitDateTime") or ""))
            if parent_submitted > submitted:
                return None
            submitted = parent_submitted
    except (ValueError, EDINETProviderError):
        return None
    return ticker


def read_comparison_population(
    connection: sqlite3.Connection,
    *,
    as_of: date,
    tickers: Sequence[str] | None = None,
    known_at: datetime | None = None,
    archives: FixedEdinetArchives | None = None,
    prior_observations: Iterable[dict[str, JsonValue]] = (),
    diagnostics: TextIO | None = None,
    filing_history: ObservedFilingHistory | None = None,
) -> dict[str, tuple[FilingComparisons, ...]]:
    """Already received type=1 only. No missing ZIP can trigger a fetch or fallback.

    Every docID is a labelled vintage, including unsupported/missing inputs. Its
    current and comparative operands can only come from that same ZIP. Corrections
    remain separate vintages; they never rewrite an earlier document or J-Quants.
    Explicit archives belong to the caller's saved list/archive pair; a missing
    member cannot be filled from the SQL copy or a later native head.
    """
    if known_at is not None and known_at.tzinfo is None:
        raise ValueError("comparison cutoff requires an aware datetime")
    if filing_history is None:
        filing_history = ObservedFilingHistory.read(connection, through=as_of)
    elif filing_history.through != as_of:
        raise ValueError("filing history cutoff differs from comparison cutoff")
    documents, quarantined = filing_history.filings, filing_history.quarantined
    selected = set(tickers) if tickers is not None else None
    events_by_ticker: dict[str, list[QuarantinedDocumentEvent]] = {}
    for event in quarantined:
        if event.ticker is not None and event.document_type in COMPARISON_PERIOD_BY_DOC_TYPE:
            events_by_ticker.setdefault(event.ticker, []).append(event)
    corrected = {
        doc["parentDocID"]
        for doc in documents
        if doc.get("docTypeCode") in {"130", "170"} and doc.get("parentDocID")
    }
    blocked_ids = {value for event in quarantined for value in (event.doc_id, event.target_doc_id)}
    observations: dict[str, FilingComparisons] = {}
    ready: dict[str, str] = {}
    by_id = {str(doc["docID"]): doc for doc in documents}
    for doc in documents:
        kind = str(doc.get("docTypeCode"))
        if kind not in COMPARISON_PERIOD_BY_DOC_TYPE:
            continue
        doc_id = str(doc["docID"])
        ticker: str | None
        if code := doc.get("secCode"):
            ticker = parse_sec_code(code)
        elif kind == "130":
            ticker = _annual_parent_ticker(doc_id, by_id, blocked_ids)
        else:
            ticker = None
        if ticker is None or (selected is not None and ticker not in selected):
            continue
        submitted = str(doc.get("submitDateTime") or "")
        try:
            identity = filing_identity(ticker, doc_id, submitted)
        except ValueError:
            continue  # No publication clock means no eligible operand.
        stamp = datetime.fromisoformat(identity.source_submit_datetime)
        if stamp.date() > as_of or (known_at is not None and stamp > known_at):
            continue
        reason = "comparison_archive_not_received"
        if doc_id in blocked_ids or any(
            doc_id in corrected or not event.precedes_original(doc)
            for event in events_by_ticker.get(ticker, ())
        ):
            reason = "comparison_document_events_unresolved"
        elif not usable_document(doc):
            reason = "comparison_document_unavailable"
        elif kind in {"130", "170"} and doc.get("parentDocID") not in by_id:
            reason = "comparison_correction_ancestry_unknown"
        else:
            ready[doc_id] = submitted
        observations[doc_id] = FilingComparisons(
            ticker=ticker,
            source_doc_id=doc_id,
            source_submit_datetime=stamp,
            document_type=kind,
            parent_doc_id=doc.get("parentDocID"),
            reason=reason,
        )
    seeds: dict[str, FilingComparisons] = {}
    duplicates: set[str] = set()
    seed_candidates = parsed = archive_count = archive_bytes = 0
    archive_seconds = parse_seconds = 0.0
    seed_started = time.perf_counter()
    for value in prior_observations if ready else ():
        seed_candidates += 1
        seed = reusable_comparison_seed(value)
        if seed is None:
            continue
        base = observations.get(seed.source_doc_id)
        if (
            base is None
            or seed.source_doc_id not in ready
            or seed.ticker != base.ticker
            or seed.source_submit_datetime != base.source_submit_datetime
            or seed.document_type != base.document_type
        ):
            continue
        if seed.source_doc_id in seeds or seed.source_doc_id in duplicates:
            seeds.pop(seed.source_doc_id, None)
            duplicates.add(seed.source_doc_id)
        else:
            seeds[seed.source_doc_id] = seed
    received: set[str] = set()
    if seeds and archives is not None:
        # An unchanged, previously excluded filing supplies no operands. Its fixed
        # receipt proves membership, not that its physical ZIP is still readable.
        for doc_id, source_type in archives.archive_keys:
            seed = seeds.get(doc_id)
            if source_type != 1 or seed is None or seed.reason != CONFIRMED_NON_IFRS:
                continue
            entry = archives.metadata(doc_id, 1)
            assert entry is not None
            if (
                seed.source_sha256 == entry.sha256
                and seed.parent_doc_id == observations[doc_id].parent_doc_id
            ):
                received.add(doc_id)
                observations[doc_id] = seed
    non_ifrs_receipts = seed_reused = len(received)
    seed_seconds = time.perf_counter() - seed_started
    body_ids = (
        tuple(key for key in observations if key not in received)
        if received
        else observations.keys()
    )
    contents = _archive_contents(connection, doc_ids=body_ids, archives=archives)
    while True:
        read_started = time.perf_counter()
        try:
            doc_id, content = next(contents)
        except StopIteration:
            archive_seconds += time.perf_counter() - read_started
            break
        archive_seconds += time.perf_counter() - read_started
        archive_count += 1
        archive_bytes += len(content)
        received.add(doc_id)
        base = observations[doc_id]
        if doc_id not in ready:
            observations[doc_id] = base.model_copy(
                update={"source_sha256": hashlib.sha256(content).hexdigest()}
            )
            continue
        cached = seeds.pop(doc_id, None)
        if cached is not None and cached.source_sha256 == hashlib.sha256(content).hexdigest():
            extracted = cached
            seed_reused += 1
        else:
            parse_started = time.perf_counter()
            extracted = extract_comparisons(
                content=content,
                ticker=base.ticker,
                doc_id=doc_id,
                submitted=ready[doc_id],
                document_type=base.document_type,
            )
            parse_seconds += time.perf_counter() - parse_started
            parsed += 1
        observations[doc_id] = extracted.model_copy(update={"parent_doc_id": base.parent_doc_id})
    # Absent unrelated archives are outside this optional capability. A missing
    # correction remains visible when its family has an actual archived input.
    neighbors: dict[str, set[str]] = {}
    for key, item in observations.items():
        if item.parent_doc_id in observations:
            parent = item.parent_doc_id
            assert parent is not None
            neighbors.setdefault(key, set()).add(parent)
            neighbors.setdefault(parent, set()).add(key)
    included = set(received)
    pending = list(received)
    while pending:
        key = pending.pop()
        for relative in neighbors.get(key, set()) - included:
            included.add(relative)
            pending.append(relative)
    population: dict[str, list[FilingComparisons]] = {}
    for item in sorted(
        (observations[key] for key in included),
        key=lambda item: (item.source_submit_datetime, item.source_doc_id),
    ):
        population.setdefault(item.ticker, []).append(item)
    if diagnostics is not None:
        # Iterator time includes fixed-body GET and size/hash validation (or SQL
        # reads), not network time alone or the sum of concurrent worker times.
        # Seed time includes local L2 decoding and validation. Neither measurement
        # belongs in saved input/model identity.
        print(
            "model inputs: edinet_comparisons "
            f"selected={len(observations)} ready={len(ready)} "
            f"seed_candidates={seed_candidates} seed_reused={seed_reused} parsed={parsed} "
            f"non_ifrs_receipts={non_ifrs_receipts} "
            f"archive_read_count={archive_count} archive_read_bytes={archive_bytes} "
            f"archive_read_validate_seconds={archive_seconds:.3f} "
            f"seed_read_validate_seconds={seed_seconds:.3f} "
            f"parse_seconds={parse_seconds:.3f}",
            file=diagnostics,
            flush=True,
        )
    return {ticker: tuple(items) for ticker, items in population.items()}


def _archive_contents(
    connection: sqlite3.Connection,
    *,
    doc_ids: Collection[str],
    archives: FixedEdinetArchives | None,
) -> Iterator[tuple[str, bytes]]:
    if not doc_ids:
        return
    if archives is not None:
        yield from _native_archive_contents(archives, doc_ids)
        return
    # Folded filings already establish the eligible IDs, including sparse corrections.
    # Restrict the original ZIP read, not just the returned Python collection.
    rows = connection.execute(
        "SELECT doc_id, zip_content FROM edinet_source_archives WHERE source_type=1 "
        "AND doc_id IN (SELECT value FROM json_each(?))",
        (json.dumps(list(doc_ids)),),
    )
    for doc_id, content in rows:
        yield doc_id, bytes(content)


def _native_archive_contents(
    archives: FixedEdinetArchives, doc_ids: Collection[str]
) -> Iterator[tuple[str, bytes]]:
    failure: Exception | None = None
    admission = Lock()

    def read(doc_id: str) -> tuple[str, bytes] | None:
        nonlocal failure
        with admission:
            if failure is not None:
                return None
        try:
            return doc_id, archives.read_xbrl_zip(doc_id)
        except Exception as error:
            with admission:
                if failure is None:
                    failure = error
            return None

    with ThreadPoolExecutor(max_workers=4) as workers:

        def read_batch(batch: list[str]) -> Iterator[tuple[str, bytes]]:
            # Join this batch before yielding or admitting another one. A failure
            # stops new reads; at most four already admitted reads can finish.
            results = list(workers.map(read, batch))
            if failure is not None:
                raise failure
            for item in results:
                assert item is not None
                yield item

        batch: list[str] = []
        size = 0
        first = True
        retained = archives.archive_keys
        for doc_id in doc_ids:
            if (doc_id, 1) not in retained:
                continue
            metadata = archives.metadata(doc_id, 1)
            assert metadata is not None
            if first:
                # Preserve the initial failure boundary and initialize the
                # store's reusable client before concurrent reads begin.
                yield doc_id, archives.read_xbrl_zip(doc_id)
                first = False
                continue
            # Bound normal retained bodies, not wire bytes or whole-process RSS.
            # A larger single ZIP keeps the existing reader's validation path.
            if batch and (len(batch) == 4 or size + metadata.size > 32 * 1024**2):
                yield from read_batch(batch)
                batch, size = [], 0
            batch.append(doc_id)
            size += metadata.size
        yield from read_batch(batch)
