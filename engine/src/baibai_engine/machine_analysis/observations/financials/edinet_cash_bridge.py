"""保存済みの単体IFRS中間・直前通期から、1社の算術TTMを調べる。"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from datetime import date, datetime, timedelta

from pydantic import AwareDatetime, BaseModel, ConfigDict

from baibai_engine.data_collection.providers.edinet.annual_filings import (
    annual_documents,
    usable_document,
)
from baibai_engine.data_collection.providers.edinet.archive_native import FixedEdinetArchives
from baibai_engine.data_collection.providers.edinet.fields import (
    filing_submitted_at,
    parse_sec_code,
)
from baibai_engine.machine_analysis.observations.disclosures.edinet_document_store import (
    ObservedFilingHistory,
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.csv import (
    csv_amount_text,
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
        if row.document_type == "160" and row.consolidation_basis == "non_consolidated"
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
        if stamp > cutoff or receipt is None:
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
    "operating_cash_flow": "NetCashProvidedByUsedInOperatingActivitiesIFRS",
    "ppe_acquisitions": "PurchaseOfPropertyPlantAndEquipmentInvCFIFRS",
    "intangible_acquisitions": "PurchaseOfIntangibleAssetsInvCFIFRS",
}


class Period(BaseModel):
    start: date
    end: date
    context: str
    amounts: dict[str, int | None]


def _periods(
    content: bytes, ticker: str, source: Filing, *, annual: bool
) -> tuple[str, tuple[Period, ...]] | None:
    rows = read_csv_zip_rows(content)

    def dei(name: str) -> str | None:
        values = {
            r["値"]
            for r in rows
            if r["要素ID"] == "jpdei_cor:" + name + "DEI"
            and r["コンテキストID"] == "FilingDateInstant"
            and r["ユニットID"] == "－"
        }
        return next(iter(values)) if len(values) == 1 else None

    if (
        dei("AccountingStandards") != "IFRS"
        or dei("WhetherConsolidatedFinancialStatementsArePrepared") != "false"
        or dei("SecurityCode") != ticker + "0"
    ):
        return None
    issuer = dei("EDINETCode")
    if not issuer:
        return None

    def period(name: str, start: str, end: str) -> Period | None:
        context = name + "_NonConsolidatedMember"
        try:
            begin, finish = date.fromisoformat(dei(start) or ""), date.fromisoformat(dei(end) or "")
        except ValueError:
            return None
        if not begin < finish <= source.submitted_at.date():
            return None
        amounts = {}
        for key, tag in _TAGS.items():
            found = [
                (r["ユニットID"], r["値"])
                for r in rows
                if r["コンテキストID"] == context and r["要素ID"] == "jpigp_cor:" + tag
            ]
            try:
                values = {int(csv_amount_text(value)) for unit, value in found if unit == "JPY"}
                amount = (
                    values.pop() if len(values) == 1 and all(u == "JPY" for u, _ in found) else None
                )
            except ValueError:
                amount = None
            # 原表は負の取得支出。符号反転を相殺やゼロへ読み替えない。
            if key != "operating_cash_flow" and amount is not None:
                amount = -amount if amount <= 0 else None
            amounts[key] = amount
        return Period(start=begin, end=finish, context=context, amounts=amounts)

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
    return (issuer, tuple(p for p in values if p is not None)) if all(values) else None


def read_cash_bridge(
    ticker: str, sources: CashBridgeSources, archives: FixedEdinetArchives, *, cutoff: datetime
) -> dict[str, object] | None:
    """2 receiptを先に照合。欠測は成分別に残し、既存の実績や候補を代替しない。"""
    for src in (sources.annual, sources.interim):
        receipt = archives.metadata(src.doc_id, 5)
        if receipt is None or receipt.sha256 != src.sha256 or src.submitted_at > cutoff:
            return None
    a = _periods(archives.read_csv_zip(sources.annual.doc_id), ticker, sources.annual, annual=True)
    h = _periods(
        archives.read_csv_zip(sources.interim.doc_id), ticker, sources.interim, annual=False
    )
    if not a or not h or a[0] != h[0]:
        return None
    fy, cur, prior = a[1][0], h[1][0], h[1][1]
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
    return {
        "ticker": ticker,
        "issuer": a[0],
        "basis": "IFRS_non_consolidated",
        "currency": "JPY",
        "ttm_start": start.isoformat(),
        "ttm_end": cur.end.isoformat(),
        "sources": sources.model_dump(mode="json"),
        "periods": {
            name: p.model_dump(mode="json")
            for name, p in (("annual", fy), ("interim", cur), ("comparative_interim", prior))
        },
        **totals,
        "concepts": {metric: "jpigp_cor:" + tag for metric, tag in _TAGS.items()},
        "arithmetic_fcf": cfo - ppe - intangible
        if cfo is not None and ppe is not None and intangible is not None
        else None,
    }
