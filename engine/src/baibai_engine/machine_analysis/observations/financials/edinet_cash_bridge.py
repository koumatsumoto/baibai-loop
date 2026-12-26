"""保存済みの同一会計範囲の中間・直前通期から、1社の算術TTMを調べる。"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta

from pydantic import AwareDatetime, BaseModel, ConfigDict

from baibai_engine.data_collection.providers.edinet.annual_filings import (
    annual_documents,
    usable_document,
)
from baibai_engine.data_collection.providers.edinet.archive_native import (
    ArchiveMetadata,
    FixedEdinetArchives,
)
from baibai_engine.data_collection.providers.edinet.fields import (
    filing_submitted_at,
    parse_sec_code,
)
from baibai_engine.machine_analysis.observations.disclosures.edinet_document_store import (
    ObservedFilingHistory,
)
from baibai_engine.machine_analysis.observations.financials.edinet_cash_evidence import (
    reported_cash_concepts,
    reported_cash_semantics,
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.csv import (
    csv_amount_text,
    exact_jpy_amounts,
    read_csv_zip_rows,
)
from baibai_engine.machine_analysis.observations.financials.edinet_models import EdinetMetricRecord
from baibai_engine.machine_analysis.observations.financials.financial_periods import (
    is_annual_period,
    prior_year_dates_match,
)


class Filing(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    doc_id: str
    sha256: str
    submitted_at: AwareDatetime


class CashBridgeSources(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    annual: Filing
    interim: Filing


def _archive_available(receipt: ArchiveMetadata, cutoff: datetime) -> bool:
    # The fixed manifest establishes availability by its selected_at. Old native
    # objects need not have a precise receipt timestamp, but an explicitly later
    # storage day/receipt cannot belong to this cutoff.
    return receipt.stored_on <= cutoff.astimezone(UTC).date() and (
        receipt.received_at_utc is None or receipt.received_at_utc <= cutoff
    )


def select_cash_bridge_sources(
    history: ObservedFilingHistory,
    records: Mapping[str, EdinetMetricRecord],
    archives: FixedEdinetArchives,
    cutoff: datetime,
) -> dict[str, CashBridgeSources]:
    """日次は固定manifestの索引だけ。訂正への置き換えを推定しない。"""
    interims = {
        ticker: row
        for ticker, row in records.items()
        if row.document_type == "160"
        and row.consolidation_basis in {"consolidated", "non_consolidated"}
    }
    if not interims:
        return {}
    annuals = defaultdict(list)
    filing_numbers = {ticker + "0" for ticker in interims}
    yearly = [
        doc
        for doc in history.filings
        if doc.get("docTypeCode") == "130"
        or (doc.get("docTypeCode") == "120" and doc.get("secCode") in filing_numbers)
    ]
    for doc in annual_documents(yearly):
        ticker = parse_sec_code(doc["secCode"])
        if ticker in interims:
            annuals[ticker].append(doc)
    events = defaultdict(list)
    for event in history.quarantined:
        if event.ticker is not None:
            events[event.ticker].append(event)
    affected = {
        doc_id
        for event in history.quarantined
        for doc_id in (event.doc_id, event.target_doc_id)
        if doc_id
    } | {str(doc["parentDocID"]) for doc in history.filings if doc.get("parentDocID")}

    def reference(doc_id: str | None, submitted: str | None) -> Filing | None:
        if not doc_id or not submitted or doc_id in affected:
            return None
        try:
            stamp = filing_submitted_at(submitted)
        except ValueError:
            return None
        receipt = archives.metadata(doc_id, 5)
        if stamp > cutoff or receipt is None or not _archive_available(receipt, cutoff):
            return None
        return Filing(doc_id=doc_id, submitted_at=stamp, sha256=receipt.sha256)

    selected = {}
    for ticker, row in interims.items():
        family = annuals[ticker]
        if len(family) != 1:
            continue
        doc = family[0]
        if doc["docTypeCode"] != "120" or not usable_document(doc):
            continue
        # 通期開始前に終わった別の会計期間の書類編集は、通期と比較中間期の数値に影響しない。
        if any(not event.precedes_original(doc) for event in events.get(ticker, ())):
            continue
        annual = reference(doc["docID"], doc.get("submitDateTime"))
        interim = reference(row.source_doc_id, row.source_submit_datetime)
        if annual and interim and annual.submitted_at < interim.submitted_at:
            selected[ticker] = CashBridgeSources(annual=annual, interim=interim)
    return selected


_TAGS = {
    "operating_cash_flow": "NetCashProvidedByUsedInOperatingActivities",
    "ppe_acquisitions": "PurchaseOfPropertyPlantAndEquipmentInvCF",
    "intangible_acquisitions": "PurchaseOfIntangibleAssetsInvCF",
}


def _core_concepts(standard: str) -> dict[str, str]:
    prefix, suffix = ("jpigp_cor:", "IFRS") if standard == "IFRS" else ("jppfs_cor:", "")
    return {metric: prefix + tag + suffix for metric, tag in _TAGS.items()}


def _integer_amount(raw: str | None) -> int | None:
    try:
        return int(csv_amount_text(raw))
    except ValueError:
        return None


class Period(BaseModel):
    start: date
    end: date
    context: str
    amounts: dict[str, int | None]
    reported_cash_amounts: dict[str, int]


def _cash_detail(concept: str, amount: int) -> dict[str, object]:
    kind, role = reported_cash_semantics(concept)
    return {"source_concept": concept, "amount_jpy": amount, "kind": kind, "role": role}


def _period_payload(period: Period) -> dict[str, object]:
    return {
        **period.model_dump(mode="json", exclude={"reported_cash_amounts"}),
        "reported_cash_facts": [
            {**_cash_detail(concept, amount), "source_context": period.context}
            for concept, amount in sorted(period.reported_cash_amounts.items())
        ],
    }


def _periods(
    content: bytes, ticker: str, source: Filing, *, annual: bool, basis: str
) -> tuple[str, str, tuple[Period, ...]] | None:
    rows = read_csv_zip_rows(content)

    def dei(name: str) -> str | None:
        found = [
            r
            for r in rows
            if r["要素ID"] == "jpdei_cor:" + name + "DEI"
            and r["コンテキストID"] == "FilingDateInstant"
        ]
        if any(r["ユニットID"] != "－" or not r["値"] for r in found):
            return None
        values = {r["値"] for r in found}
        return next(iter(values)) if len(values) == 1 else None

    standard = dei("AccountingStandards")
    if (
        standard not in {"Japan GAAP", "IFRS"}
        or dei("WhetherConsolidatedFinancialStatementsArePrepared")
        != ("true" if basis == "consolidated" else "false")
        or dei("SecurityCode") != ticker + "0"
    ):
        return None
    issuer = dei("EDINETCode")
    assert standard is not None
    if not issuer:
        return None
    concepts = _core_concepts(standard)

    def period(name: str, start: str, end: str) -> Period | None:
        context = name + ("_NonConsolidatedMember" if basis == "non_consolidated" else "")
        try:
            begin, finish = date.fromisoformat(dei(start) or ""), date.fromisoformat(dei(end) or "")
        except ValueError:
            return None
        if not begin < finish <= source.submitted_at.date():
            return None
        raw = exact_jpy_amounts(rows, tuple(concepts.values()), context, _integer_amount)
        amounts: dict[str, int | None] = {}
        for key, concept in concepts.items():
            amount = raw.get(concept)
            # 原表は負の取得支出。符号反転を相殺やゼロへ読み替えない。
            if key != "operating_cash_flow" and amount is not None:
                amount = -amount if amount <= 0 else None
            amounts[key] = amount
        return Period(
            start=begin,
            end=finish,
            context=context,
            amounts=amounts,
            reported_cash_amounts=exact_jpy_amounts(
                rows, reported_cash_concepts(standard), context, _integer_amount
            ),
        )

    if annual:
        values = [
            period("CurrentYearDuration", "CurrentFiscalYearStartDate", "CurrentFiscalYearEndDate")
        ]
    else:
        values = [
            period("InterimDuration", "CurrentFiscalYearStartDate", "CurrentPeriodEndDate"),
            period(
                "Prior1InterimDuration", "PreviousFiscalYearStartDate", "ComparativePeriodEndDate"
            ),
        ]
    return (issuer, standard, tuple(p for p in values if p is not None)) if all(values) else None


def read_cash_bridge(
    ticker: str,
    sources: CashBridgeSources,
    archives: FixedEdinetArchives,
    *,
    basis: str,
    cutoff: datetime,
) -> dict[str, object] | None:
    """2 receiptを先に照合。欠測は成分別に残し、既存の実績や候補を代替しない。"""
    if (
        basis not in {"consolidated", "non_consolidated"}
        or sources.annual.doc_id == sources.interim.doc_id
        or sources.annual.submitted_at >= sources.interim.submitted_at
    ):
        return None
    for src in (sources.annual, sources.interim):
        receipt = archives.metadata(src.doc_id, 5)
        if (
            receipt is None
            or receipt.sha256 != src.sha256
            or src.submitted_at > cutoff
            or not _archive_available(receipt, cutoff)
        ):
            return None
    a = _periods(
        archives.read_csv_zip(sources.annual.doc_id),
        ticker,
        sources.annual,
        annual=True,
        basis=basis,
    )
    h = _periods(
        archives.read_csv_zip(sources.interim.doc_id),
        ticker,
        sources.interim,
        annual=False,
        basis=basis,
    )
    if not a or not h or a[:2] != h[:2]:
        return None
    fy, cur, prior = a[2][0], h[2][0], h[2][1]
    start = prior.end + timedelta(days=1)
    if (
        not is_annual_period(fy.start, fy.end)
        or fy.start != prior.start
        or prior.end >= fy.end
        or fy.end + timedelta(days=1) != cur.start
        or not is_annual_period(start, cur.end)
        or not prior_year_dates_match(
            prior.start,
            prior.end,
            cur.start,
            cur.end,
            length_tolerance_ratio=0.1,
            end_tolerance_days=7,
        )
    ):
        return None
    totals = {}
    for key in _TAGS:
        x, y, z = fy.amounts[key], cur.amounts[key], prior.amounts[key]
        amount = x + y - z if x is not None and y is not None and z is not None else None
        totals[key] = (
            None if key != "operating_cash_flow" and amount is not None and amount < 0 else amount
        )
    cfo, ppe, intangible = (totals[k] for k in _TAGS)
    # Same exact standard concept, and known in all three periods. In particular
    # net tax is not inferred from paid/refund and ambiguous JGAAP roles stay so.
    common = (
        fy.reported_cash_amounts.keys()
        & cur.reported_cash_amounts.keys()
        & prior.reported_cash_amounts.keys()
    )
    return {
        "ticker": ticker,
        "issuer": a[0],
        "accounting_standard": a[1],
        "consolidation_basis": basis,
        "currency": "JPY",
        "ttm_start": start.isoformat(),
        "ttm_end": cur.end.isoformat(),
        "sources": sources.model_dump(mode="json"),
        "periods": {
            name: _period_payload(p)
            for name, p in (("annual", fy), ("interim", cur), ("comparative_interim", prior))
        },
        **totals,
        "concepts": _core_concepts(a[1]),
        "arithmetic_fcf": cfo - ppe - intangible
        if cfo is not None and ppe is not None and intangible is not None
        else None,
        "reported_cash_ttm_evidence": [
            _cash_detail(
                concept,
                fy.reported_cash_amounts[concept]
                + cur.reported_cash_amounts[concept]
                - prior.reported_cash_amounts[concept],
            )
            for concept in sorted(common)
        ],
    }
