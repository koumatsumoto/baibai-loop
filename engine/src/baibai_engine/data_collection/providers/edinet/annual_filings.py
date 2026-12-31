"""Pure annual-filing selection shared by extraction and saved research reads."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date
from typing import Any

from baibai_engine.data_collection.providers.edinet.document_events import (
    QuarantinedDocumentEvent,
    canonicalize_document_events,
)
from baibai_engine.data_collection.providers.edinet.fields import (
    document_period,
    is_usable_filing_status,
    parse_sec_code,
)
from baibai_engine.data_collection.providers.edinet.models import EDINETProviderError


def annual_filing_lineage(
    doc_id: str, by_id: Mapping[str, dict[str, Any]]
) -> tuple[dict[str, Any], ...]:
    """Follow retained annual corrections from the filing to its annual report."""
    lineage: list[dict[str, Any]] = []
    seen: set[str] = set()
    while doc_id not in seen and (document := by_id.get(doc_id)) is not None:
        kind = str(document.get("docTypeCode"))
        if kind == "120":
            return (*lineage, document)
        parent = document.get("parentDocID")
        if kind != "130" or not isinstance(parent, str):
            break
        lineage.append(document)
        seen.add(doc_id)
        doc_id = parent
    return ()


def annual_identity_compatible(documents: Sequence[Mapping[str, Any]]) -> bool:
    """A missing identity may inherit; an explicit contradiction cannot."""
    issuers = {str(doc["edinetCode"]) for doc in documents if doc.get("edinetCode")}
    try:
        tickers = {parse_sec_code(doc["secCode"]) for doc in documents if doc.get("secCode")}
    except EDINETProviderError:
        return False
    return len(issuers) <= 1 and len(tickers) <= 1


def annual_documents(
    documents: list[dict[str, Any]], *, retained: set[str] | None = None, since: str | None = None
) -> list[dict[str, Any]]:
    """Latest annual family per issuer, including every linked correction.

    Select the family before checking validity or XBRL availability. An invalid or
    unsupported latest filing must not make an older annual report look current.
    """
    origins, quarantined = canonicalize_document_events(documents, origin_start=None)
    by_id = {str(doc["docID"]): doc for doc in origins}
    annual_ids = {
        key for key, doc in by_id.items() if str(doc.get("docTypeCode")) in {"120", "130"}
    }
    roots = {
        key: lineage[-1] for key in annual_ids if (lineage := annual_filing_lineage(key, by_id))
    }
    event_days: dict[str, str] = {}
    event_parents: dict[str, str] = {}
    for doc in documents:
        key = str(doc.get("docID") or "")
        if doc.get("parentDocID"):
            event_parents[key] = str(doc["parentDocID"])
        event_days[key] = max(
            event_days.get(key, ""),
            str(doc.get("doc_date") or ""),
            str(doc.get("submitDateTime") or "")[:10],
        )
    # Group linked origins before substituting any sparse security code. A
    # conflicting family still participates in latest-family ranking below, so
    # excluding it cannot turn an older annual report into the current one.
    linked_families: dict[str, list[dict[str, Any]]] = {}
    for key, family_root in roots.items():
        linked_families.setdefault(str(family_root["docID"]), []).append(by_id[key])
    unresolved_roots = {
        root_id
        for root_id, family in linked_families.items()
        if not annual_identity_compatible(family)
    }
    unresolved: dict[str, list[tuple[str, date | None]]] = {}
    # A correction without its annual ancestry cannot silently leave an older
    # filing usable. A known earlier fiscal period cannot invalidate a newer one.
    for key in annual_ids - roots.keys():
        doc = by_id[key]
        if doc.get("secCode"):
            orphan_ticker = parse_sec_code(doc["secCode"])
            _, orphan_end = document_period(doc)
            unresolved.setdefault(orphan_ticker, []).append((event_days.get(key, ""), orphan_end))
    events_by_ticker: dict[str, list[tuple[str, QuarantinedDocumentEvent]]] = {}
    corrected = {str(root["docID"]) for key, root in roots.items() if key != root["docID"]}
    for event in quarantined:
        linked = [
            by_id[key]
            for key in (event.doc_id, event.target_doc_id, event_parents.get(event.doc_id))
            if key in annual_ids
        ]
        linked_roots = {
            str(roots[str(doc["docID"])]["docID"]) for doc in linked if str(doc["docID"]) in roots
        }
        if linked_roots:
            unresolved_roots.update(linked_roots)
            continue
        if event.document_type not in {"120", "130"}:
            continue
        ticker = event.ticker or next(
            (parse_sec_code(doc["secCode"]) for doc in linked if doc.get("secCode")), None
        )
        if ticker is None:
            continue
        events_by_ticker.setdefault(ticker, []).append((event_days.get(event.doc_id, ""), event))
    families: dict[str, list[dict[str, Any]]] = {}
    latest: dict[str, tuple[date, str, str]] = {}
    included: set[str] = set()
    unknown: dict[str, tuple[str, str]] = {}
    for doc in origins:
        if str(doc.get("docTypeCode")) not in {"120", "130"}:
            continue
        root = roots.get(str(doc["docID"]))
        if root is None:
            continue  # Missing ancestry is unknown, not a free-standing annual report.
        if not root.get("secCode"):
            continue
        ticker = parse_sec_code(root["secCode"])
        root_submitted = str(root.get("submitDateTime") or "")[:10]
        _, end = document_period(root)
        root_id = str(root["docID"])
        rank = (end or date.min, str(root.get("submitDateTime") or ""), root_id)
        if ticker not in latest or rank > latest[ticker]:
            latest[ticker] = rank
        if end is None:
            stamp = str(root.get("submitDateTime") or "")
            unknown[ticker] = max(unknown.get(ticker, ("", "")), (stamp, root_id))
        if root_id in unresolved_roots or any(
            (not day or not root_submitted or day >= root_submitted)
            and (root_id in corrected or not event.precedes_original(root))
            for day, event in events_by_ticker.get(ticker, ())
        ):
            continue
        if any(
            (orphan_end is None or end is None or orphan_end >= end)
            and (not day or not root_submitted or day >= root_submitted)
            for day, orphan_end in unresolved.get(ticker, ())
        ):
            continue
        doc = {**doc, "secCode": root["secCode"]}
        doc["_research_period_known"] = end is not None
        families.setdefault(root_id, []).append(doc)
        if str(doc["docID"]) in (retained or set()) or (
            since is not None and str(doc.get("submitDateTime") or "")[:10] > since
        ):
            included.add(root_id)
    for ticker, (submitted, root_id) in unknown.items():
        if submitted >= latest[ticker][1]:
            latest[ticker] = (date.min, submitted, root_id)
    included.update(root_id for _, _, root_id in latest.values() if root_id in families)
    return sorted(
        [doc for root_id in included for doc in families[root_id]],
        key=lambda doc: (str(doc.get("submitDateTime") or ""), str(doc["docID"])),
    )


def usable_document(doc: dict[str, Any]) -> bool:
    return (
        doc.get("_research_period_known", True)
        and is_usable_filing_status(
            doc.get("legalStatus"), doc.get("disclosureStatus"), doc.get("withdrawalStatus")
        )
        and str(doc.get("docInfoEditStatus")) in {"0", "2"}
        and str(doc.get("xbrlFlag")) == "1"
    )
