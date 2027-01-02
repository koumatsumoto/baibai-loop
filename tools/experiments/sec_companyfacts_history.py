"""Read duration facts from one retained CompanyFacts edition for private research."""

from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from functools import partial
from pathlib import Path

from baibai_engine.data_collection.providers.sec_edgar import SecEdgarQuery
from baibai_engine.data_collection.providers.sec_edgar_native import (
    read_local_sec_intake,
    read_local_sec_original,
)
from baibai_engine.data_collection.providers.sec_filing_archive import SecFilingDocumentQuery
from baibai_engine.machine_analysis.observations.financials.sec_companyfacts import (
    SEC_CASH_COMPARISON_CONCEPTS,
    SecReportedDuration,
)
from baibai_engine.primitives.numbers import finite_decimal
from baibai_jobs.integration.us_sec_source import _restore_saved_sec_json

_ANNUAL_FORMS = ("10-K", "10-K/A")
# Keep the distinct original concepts; never choose or splice revenue and capex bases.
_HISTORY_CONCEPTS = frozenset(
    (
        "us-gaap:Revenues",
        "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax",
        "us-gaap:RevenueFromContractWithCustomerIncludingAssessedTax",
        "us-gaap:SalesRevenueNet",
        "us-gaap:OperatingIncomeLoss",
        *(concept for _, concept in SEC_CASH_COMPARISON_CONCEPTS),
    )
)


def _date(value: object) -> date:
    if isinstance(value, str):
        day = date.fromisoformat(value)
        if day.isoformat() == value:
            return day
    raise ValueError("SEC history requires the original ISO reporting dates")


def _concept_history(
    gaap: dict[str, object],
    concept: str,
    *,
    cik: str,
    lower: date,
    upper: date,
    latest_civil_date: date,
) -> dict[str, object]:
    tag = concept.removeprefix("us-gaap:")
    entry = gaap.get(tag)
    units = entry.get("units") if isinstance(entry, dict) else None
    if not isinstance(units, dict) or "USD" not in units:
        return {"qname": concept, "status": "unmapped_concept_or_unit", "rows": []}
    facts = units["USD"]
    if not isinstance(facts, list):
        raise ValueError("invalid SEC CompanyFacts USD history")

    # Same reporting coordinates can have conflicting amounts or filing dates.
    # Different accessions (including amendments) are independent observations.
    groups: dict[
        tuple[date, date, str, str],
        dict[tuple[Decimal, date | None], list[str]],
    ] = {}
    for index, raw in enumerate(facts):
        if not isinstance(raw, dict):
            raise ValueError("invalid SEC CompanyFacts history row")
        form = raw.get("form")
        if form not in _ANNUAL_FORMS or "start" not in raw:
            continue
        end = _date(raw.get("end"))
        if not lower <= end <= upper:
            continue
        start = _date(raw["start"])
        SecReportedDuration(start, end)
        accession = raw.get("accn")
        if not isinstance(accession, str):
            raise ValueError("SEC CompanyFacts history requires the original accession")
        SecFilingDocumentQuery(cik, accession)
        filed = _date(raw["filed"]) if "filed" in raw else None
        if end > latest_civil_date or (filed is not None and not end <= filed <= latest_civil_date):
            raise ValueError("SEC CompanyFacts filing date contradicts its period or receipt")
        amount = raw.get("val")
        if type(amount) not in (int, Decimal):
            raise ValueError("SEC CompanyFacts history value must be a JSON number")
        paths = groups.setdefault((start, end, accession, form), {})
        paths.setdefault((finite_decimal(amount), filed), []).append(
            f"/facts/us-gaap/{tag}/units/USD/{index}"
        )

    rows = [
        {
            "period_start": start,
            "period_end": end,
            "duration_kind": (
                "regular_fiscal_year_length"
                if SecReportedDuration(start, end).fits_regular_fiscal_year
                else "other_duration"
            ),
            "accession": accession,
            "form": form,
            "status": "reported" if len(candidates) == 1 else "conflicting_rows",
            "candidates": [
                {"amount_usd": amount, "filed_on": filed, "fact_paths": paths}
                for (amount, filed), paths in candidates.items()
            ],
        }
        for (start, end, accession, form), candidates in sorted(groups.items())
    ]
    return {
        "qname": concept,
        "status": "reported" if rows else "no_fact_for_scope",
        "rows": rows,
    }


def read_companyfacts_history(
    mirror: Path,
    *,
    checkpoint_sha256: str,
    cik: str,
    concepts: Sequence[str],
    period_end_from: date,
    period_end_through: date,
    cutoff: datetime,
) -> dict[str, object]:
    """Retained current-vintage USD facts, not historical point-in-time filings."""
    if (
        not concepts
        or len(set(concepts)) != len(concepts)
        or not _HISTORY_CONCEPTS.issuperset(concepts)
        or period_end_from > period_end_through
        or cutoff.utcoffset() is None
        or period_end_through > (cutoff.astimezone(UTC) + timedelta(hours=14)).date()
    ):
        raise ValueError("invalid explicit SEC history selection")
    query = SecEdgarQuery("companyfacts", cik)
    checkpoint = read_local_sec_intake(mirror, checkpoint_sha256=checkpoint_sha256)
    issuer = checkpoint.issuers.get(query.cik)
    ref = None if issuer is None else issuer.companyfacts
    if ref is None or ref.received_at > cutoff:
        raise ValueError("no retained CompanyFacts receipt at cutoff")
    receipt = _restore_saved_sec_json(ref, query, partial(read_local_sec_original, mirror))
    document = receipt.companyfacts_capture()._document
    facts = document.get("facts")
    gaap = facts.get("us-gaap", {}) if isinstance(facts, dict) else None
    if not isinstance(gaap, dict):
        raise ValueError("invalid SEC CompanyFacts GAAP document")
    return {
        "source": {
            "kind": "retained_companyfacts_current_vintage",
            "issuer_cik": query.cik,
            "source_url": query.url,
            "receipt_id": receipt.receipt_id,
            "received_at": receipt.received_at,
            "body_sha256": receipt.body_sha256,
            "checkpoint_sha256": checkpoint_sha256,
        },
        "selection": {
            "cutoff": cutoff,
            "period_end_from": period_end_from,
            "period_end_through": period_end_through,
            "forms": _ANNUAL_FORMS,
            "unit": "USD",
        },
        "concepts": [
            _concept_history(
                gaap,
                concept,
                cik=query.cik,
                lower=period_end_from,
                upper=period_end_through,
                latest_civil_date=(
                    receipt.received_at.astimezone(UTC) + timedelta(hours=14)
                ).date(),
            )
            for concept in concepts
        ],
    }
