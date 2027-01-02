"""固定EDINETの個社調査。中間・直前通期の算術TTMと独立した株数の原典事実。"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterator, Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Literal
from zipfile import BadZipFile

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
    issuer_code_in_report_qname,
    parse_doc_id,
    parse_sec_code,
)
from baibai_engine.data_collection.providers.edinet.models import EDINETProviderError
from baibai_engine.machine_analysis.observations.disclosures.edinet_document_store import (
    ObservedFilingHistory,
)
from baibai_engine.machine_analysis.observations.financials.edinet_cash_evidence import (
    reported_cash_concepts,
    reported_cash_semantics,
)
from baibai_engine.machine_analysis.observations.financials.edinet_facts.debt import (
    IFRS_FINANCIAL_RISK_REQUEST,
    borrowing_source_tables,
    ifrs_financial_risk_source_tables,
    is_borrowings_source_request,
)
from baibai_engine.machine_analysis.observations.financials.edinet_facts.xbrl import read_instance
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.csv import (
    csv_amount_text,
    equipment_cash_paid,
    exact_jpy_amounts,
    read_csv_zip_rows,
    reported_dei_value,
    reported_financing_cash_concepts,
    reported_jgaap_working_capital_concepts,
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.share_basis import (
    ReportedOrdinaryShareBounds,
    ordinary_share_voting_bounds,
)
from baibai_engine.machine_analysis.observations.financials.edinet_models import (
    EDINET_POST_PERIOD_ISSUE_ELEMENT,
    EdinetMetricRecord,
)
from baibai_engine.machine_analysis.observations.financials.financial_periods import (
    is_annual_period,
    prior_year_dates_match,
)
from baibai_engine.primitives.time import JST
from baibai_engine.storage.objects.r2 import LakePublishError, R2OperationStopped


class Filing(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    doc_id: str
    sha256: str
    submitted_at: AwareDatetime


class CashBridgeSources(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    annual: Filing
    interim: Filing


def _archive_available(receipt: ArchiveMetadata, submitted_at: datetime, cutoff: datetime) -> bool:
    # The fixed manifest establishes availability; a known clock cannot precede
    # submission or follow the cutoff. Legacy storage days retain day precision.
    return (
        submitted_at <= cutoff
        and submitted_at.astimezone(UTC).date()
        <= receipt.stored_on
        <= cutoff.astimezone(UTC).date()
        and (receipt.received_at_utc is None or submitted_at <= receipt.received_at_utc <= cutoff)
    )


type SourceFieldRequest = tuple[str, str]
type SourceLabelRequest = tuple[str, str]

# US GAAP's retained EDINET half-year archive can contain a tagged JPY
# business-results summary but no tagged main cash/debt statements. These
# requests are raw source evidence, not additional EDINET metric aliases.
_USGAAP_JPY_SUMMARY_FIELDS = frozenset(
    {
        ("jpcrp_cor:RevenuesUSGAAPSummaryOfBusinessResults", "InterimDuration"),
        (
            "jpcrp_cor:CashFlowsFromUsedInOperatingActivitiesUSGAAPSummaryOfBusinessResults",
            "InterimDuration",
        ),
        ("jpcrp_cor:CashAndCashEquivalentsUSGAAPSummaryOfBusinessResults", "InterimInstant"),
        ("jpcrp_cor:TotalAssetsUSGAAPSummaryOfBusinessResults", "InterimInstant"),
    }
)


def usgaap_summary_source_requests(
    requests: tuple[SourceFieldRequest, ...], labels: tuple[SourceLabelRequest, ...]
) -> bool:
    return (
        bool(requests)
        and not labels
        and all(request in _USGAAP_JPY_SUMMARY_FIELDS for request in requests)
    )


_EXACT_CONTEXT = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]*")
_STANDARD_SOURCE_QNAME = re.compile(
    r"(?:jpcrp_cor|jppfs_cor|jpigp_cor|jpdei_cor):[A-Za-z_][A-Za-z0-9_.-]*"
)


def source_field_requests(values: Sequence[Sequence[str]]) -> tuple[SourceFieldRequest, ...]:
    """Literal standard or issuer report keys, never archive enumeration or patterns."""
    requests = []
    for value in values:
        concept, context = value
        if (
            not _STANDARD_SOURCE_QNAME.fullmatch(concept)
            and issuer_code_in_report_qname(concept) is None
        ) or not _EXACT_CONTEXT.fullmatch(context):
            raise ValueError(
                "EDINET source fields require an exact standard or issuer report QName and context"
            )
        key = (concept, context)
        if key in requests:
            raise ValueError("duplicate EDINET source field request")
        requests.append(key)
    return tuple(requests)


def source_label_requests(values: Sequence[Sequence[str]]) -> tuple[SourceLabelRequest, ...]:
    """Search a literal reported label within an exact context of one selected original."""
    requests = []
    for label, context in values:
        if not label.strip() or not _EXACT_CONTEXT.fullmatch(context):
            raise ValueError("EDINET source labels require nonempty literal text and exact context")
        key = (label, context)
        if key in requests:
            raise ValueError("duplicate EDINET source label request")
        requests.append(key)
    return tuple(requests)


class SelectedEdinetResearchReader:
    """One current type-5 read shared by raw-field and cash research this invocation.

    The previous annual cash operand, if needed, is still read through the
    same fixed archive. A failed current read must not be attempted twice.
    """

    def __init__(self, archives: FixedEdinetArchives, selected_doc_id: str | None = None) -> None:
        self.archives = archives
        self.selected_doc_id = selected_doc_id
        self._rows: list[dict[str, str]] | None = None
        self._failure: BaseException | None = None

    def read(self, doc_id: str) -> list[dict[str, str]]:
        if doc_id != self.selected_doc_id:
            return read_csv_zip_rows(self.archives.read_csv_zip(doc_id))
        if self._failure is not None:
            raise self._failure
        if self._rows is None:
            try:
                self._rows = read_csv_zip_rows(self.archives.read_csv_zip(doc_id))
            except (
                EDINETProviderError,
                LakePublishError,
                OSError,
                R2OperationStopped,
                ValueError,
            ) as exc:
                self._failure = exc
                raise
        return self._rows


def read_selected_edinet_fields(
    ticker: str,
    reader: SelectedEdinetResearchReader,
    *,
    doc_id: str,
    document_type: str,
    submitted_at: datetime,
    expected_period: tuple[date, date],
    basis: str | None,
    cutoff: datetime,
    requests: tuple[SourceFieldRequest, ...],
    pinned_source: Filing | None = None,
    labels: tuple[SourceLabelRequest, ...] = (),
) -> dict[str, object] | None:
    """Exact keys and literal label matches in the selected statement, not model inputs."""
    correction = document_type in {"130", "170"}
    annual = document_type in {"120", "130"}
    usgaap_summary = (
        basis is None
        and document_type == "160"
        and pinned_source is None
        and usgaap_summary_source_requests(requests, labels)
    )
    receipt = reader.archives.metadata(doc_id, 5)
    if (
        doc_id != reader.selected_doc_id
        or document_type not in {"120", "130", "160", "170"}
        or (correction and (not (requests or labels) or pinned_source is not None))
        or (not usgaap_summary and basis not in {"consolidated", "non_consolidated"})
        or receipt is None
        or not _archive_available(receipt, submitted_at, cutoff)
        or (usgaap_summary and receipt.received_at_utc is None)
        or (
            pinned_source is not None
            and (pinned_source.doc_id, pinned_source.sha256, pinned_source.submitted_at)
            != (doc_id, receipt.sha256, submitted_at)
        )
    ):
        return None
    rows = reader.read(doc_id)

    def dei(name: str) -> str | None:
        return reported_dei_value(rows, name)

    standard, issuer = dei("AccountingStandards"), dei("EDINETCode")
    if usgaap_summary:
        if (
            standard != "US GAAP"
            or dei("WhetherConsolidatedFinancialStatementsArePrepared") != "true"
        ):
            return None
        # This is the scope declared in the original, not a scope inferred
        # for the unavailable EDINET metric projection.
        basis = "consolidated"
    if (
        (not usgaap_summary and standard not in {"Japan GAAP", "IFRS"})
        or not issuer
        or dei("SecurityCode") != ticker + "0"
        or dei("WhetherConsolidatedFinancialStatementsArePrepared")
        != ("true" if basis == "consolidated" else "false")
        or dei("CurrentFiscalYearStartDate") != expected_period[0].isoformat()
        or not expected_period[0] < expected_period[1]
        or expected_period[0] >= submitted_at.astimezone(JST).date()
    ):
        return None
    # A filer-specific QName is bound to the DEI issuer of this fixed original,
    # never an alias or another company's field.
    for concept, _ in requests:
        requested_issuer = issuer_code_in_report_qname(concept)
        if requested_issuer is not None and requested_issuer != issuer:
            return None
    fiscal_end_text = dei("CurrentFiscalYearEndDate")
    try:
        fiscal_end = date.fromisoformat(fiscal_end_text or "")
    except ValueError:
        return None
    if fiscal_end_text != fiscal_end.isoformat() or expected_period[0] >= fiscal_end:
        return None
    period_kind = dei("TypeOfCurrentPeriod")
    current_end_text = dei("CurrentPeriodEndDate")
    amended = dei("AmendmentFlag")
    for name, value in (
        ("TypeOfCurrentPeriod", period_kind),
        ("CurrentPeriodEndDate", current_end_text),
        ("AmendmentFlag", amended),
    ):
        # A present but contradictory/empty DEI is not a missing date.
        if value is None and any(
            r["要素ID"] == "jpdei_cor:" + name + "DEI"
            and r["コンテキストID"] == "FilingDateInstant"
            for r in rows
        ):
            return None
    expected_kind = "FY" if annual else "HY"
    correction_target = None
    if usgaap_summary and (
        amended != "false"
        or (dei("ReportAmendmentFlag"), dei("XBRLAmendmentFlag")) != ("false", "false")
        or period_kind != "HY"
        or current_end_text is None
    ):
        return None
    if correction:
        # A named read of the selected amended archive is not a reconstructed
        # statement. Identify the target as reported in this archive alone.
        target = dei("IdentificationOfDocumentSubjectToAmendment")
        try:
            valid_target = (
                target is not None and parse_doc_id(target) == target and target != doc_id
            )
        except ValueError:
            return None
        if (
            amended != "true"
            or period_kind != expected_kind
            or current_end_text is None
            or not valid_target
            or (dei("ReportAmendmentFlag"), dei("XBRLAmendmentFlag"))
            not in {("true", "false"), ("false", "true")}
        ):
            return None
        correction_target = target
    elif amended not in (None, "false"):
        return None
    if period_kind is not None and period_kind != expected_kind:
        return None
    if current_end_text is not None:
        try:
            current_end = date.fromisoformat(current_end_text)
        except ValueError:
            return None
        if (
            not expected_period[0]
            < current_end
            <= min(fiscal_end, submitted_at.astimezone(JST).date())
            or (annual and current_end != fiscal_end)
            or (not annual and current_end == fiscal_end)
            or (correction and current_end_text != current_end.isoformat())
        ):
            return None
    elif annual and expected_period[1] > submitted_at.astimezone(JST).date():
        return None
    else:
        current_end = None
    # A selected half-year's filing metadata can end at its actual interim
    # date (e.g. S100ZCPQ), not at the fiscal year end. Admit that alternate
    # endpoint only when the original explicitly identifies the same HY date.
    if fiscal_end != expected_period[1] and (
        annual
        or period_kind != "HY"
        or current_end != expected_period[1]
        or current_end_text != expected_period[1].isoformat()
    ):
        return None
    if usgaap_summary:
        for concept, context in requests:
            candidates = [
                row for row in rows if row["要素ID"] == concept and row["コンテキストID"] == context
            ]
            if candidates and (
                any(row["ユニットID"] != "JPY" for row in candidates)
                or exact_jpy_amounts(rows, (concept,), context, _integer_amount).get(concept)
                is None
            ):
                return None
    columns = {
        "値": "raw_value",
        "ユニットID": "unit_id",
        "項目名": "item_label",
        "相対年度": "reported_relative_year",
        "連結・個別": "reported_consolidation",
        "期間・時点": "reported_period_or_instant",
        "単位": "reported_unit_label",
    }

    def reported_cell(row: Mapping[str, str]) -> dict[str, str]:
        return {name: row[column] for column, name in columns.items() if column in row}

    # Only named annual borrowing or IFRS financial-risk TextBlocks open
    # their retained type-1 counterpart. Interim/model reads stay unchanged.
    structured = {}
    field_name = (
        "structured_annual_borrowing_tables"
        if standard == "Japan GAAP"
        else "structured_annual_ifrs_financial_risk_tables"
    )
    if document_type == "120" and basis is not None:
        table_requests = [
            (concept, context)
            for concept, context in requests
            if (
                (standard == "Japan GAAP" and is_borrowings_source_request(concept, basis))
                or (
                    standard == "IFRS"
                    and basis == "consolidated"
                    and (concept, context) == IFRS_FINANCIAL_RISK_REQUEST
                )
            )
            and len(
                [
                    row
                    for row in rows
                    if row["要素ID"] == concept and row["コンテキストID"] == context
                ]
            )
            == 1
        ]
        xbrl_receipt = reader.archives.metadata(doc_id, 1) if table_requests else None
        if xbrl_receipt is not None and _archive_available(xbrl_receipt, submitted_at, cutoff):
            try:
                instance = read_instance(
                    reader.archives.read_xbrl_zip(doc_id), include_labels=False
                )
                table_reader = (
                    borrowing_source_tables
                    if standard == "Japan GAAP"
                    else ifrs_financial_risk_source_tables
                )
                for concept, context in table_requests:
                    evidence = table_reader(
                        instance,
                        concept=concept,
                        context_id=context,
                        ticker=ticker,
                        issuer=issuer,
                        basis=basis,
                        period=expected_period,
                    )
                    if evidence is not None:
                        structured[(concept, context)] = {
                            "source": {
                                **xbrl_receipt.model_dump(mode="json"),
                                "submitted_at": submitted_at.isoformat(),
                            },
                            **evidence,
                        }
            except (EDINETProviderError, LakePublishError, OSError, ValueError, BadZipFile):
                # The exact type-5 rows remain useful even if the optional
                # type-1 table structure cannot be established.
                pass

    return {
        "ticker": ticker,
        "issuer": issuer,
        "accounting_standard": standard,
        "consolidation_basis": basis,
        "document_type": document_type,
        **({"reported_amendment_target_doc_id": correction_target} if correction else {}),
        "filing_fiscal_period": {
            "start": expected_period[0].isoformat(),
            "end": expected_period[1].isoformat(),
        },
        "reported_current_period_end": current_end.isoformat() if current_end is not None else None,
        "source": {
            **receipt.model_dump(mode="json"),
            "submitted_at": Filing(
                doc_id=doc_id, sha256=receipt.sha256, submitted_at=submitted_at
            ).model_dump(mode="json")["submitted_at"],
        },
        "fields": [
            {
                "source_concept": concept,
                "source_context": context,
                "rows": [
                    reported_cell(row)
                    for row in rows
                    if row["要素ID"] == concept and row["コンテキストID"] == context
                ],
                **(
                    {field_name: structured[(concept, context)]}
                    if (concept, context) in structured
                    else {}
                ),
            }
            for concept, context in requests
        ],
        **(
            {
                "label_matches": [
                    {
                        "source_label_contains": label,
                        "source_context": context,
                        "rows": [
                            {"source_concept": row["要素ID"], **reported_cell(row)}
                            for row in rows
                            if row["コンテキストID"] == context and label in row.get("項目名", "")
                        ],
                    }
                    for label, context in labels
                ]
            }
            if labels
            else {}
        ),
        "read_semantics": (
            "reported_usgaap_jpy_summary_not_main_statement_or_model_metric"
            if usgaap_summary
            else "exact_reported_cells_not_interpreted_facts"
        ),
    }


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
        if receipt is None or not _archive_available(receipt, stamp, cutoff):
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


# These exact IFRS operating cash effects occur in the source statements, but
# the wider trade-and-other lines are not aliases for trade-only lines. Keep
# each reported line independently; neither overlap nor recurrence is proven.
_IFRS_WORKING_CAPITAL_CONCEPTS = (
    "jpigp_cor:DecreaseIncreaseInTradeReceivablesOpeCFIFRS",
    "jpigp_cor:DecreaseIncreaseInTradeAndOtherReceivablesOpeCFIFRS",
    "jpigp_cor:DecreaseIncreaseInContractAssetsOpeCFIFRS",
    "jpigp_cor:DecreaseIncreaseInInventoriesOpeCFIFRS",
    "jpigp_cor:IncreaseDecreaseInTradePayablesOpeCFIFRS",
    "jpigp_cor:IncreaseDecreaseInTradeAndOtherPayablesOpeCFIFRS",
    "jpigp_cor:IncreaseDecreaseInContractLiabilitiesOpeCFIFRS",
    "jpigp_cor:OtherChangesInWorkingCapitalOpeCFIFRS",
)


# Both standards report this combined acquisition line. Preserve its reported
# sign and scope separately: it is not another addend to the two components.
_COMBINED_EQUIPMENT_CONCEPTS = {
    "Japan GAAP": "jppfs_cor:PurchaseOfPropertyPlantAndEquipmentAndIntangibleAssetsInvCF",
    "IFRS": "jpigp_cor:PurchaseOfPropertyPlantAndEquipmentAndIntangibleAssetsInvCFIFRS",
}

# The broader fixed-asset acquisition line is a distinct JGAAP concept. Its
# reported scope need not equal the combined PPE and intangible acquisition.
_NONCURRENT_ASSET_ACQUISITION_CONCEPT = "jppfs_cor:PurchaseOfNoncurrentAssetsInvCF"

# A named software acquisition is not the total of all intangible acquisitions.
_SOFTWARE_ACQUISITION_CONCEPT = "jppfs_cor:PurchaseOfSoftwareInvCF"

# This reported noncash operating adjustment is evidence of equity
# compensation expense, not another cash payment or a measure of dilution.
_SHARE_BASED_COMPENSATION_CONCEPTS = {
    "Japan GAAP": "jppfs_cor:ShareBasedCompensationExpensesOpeCF",
    "IFRS": "jpigp_cor:ShareBasedPaymentExpensesOpeCFIFRS",
}


# Cash receipts, not the P&L adjustment or an assumption of recurring grants.
_GRANT_CASH_CONCEPTS = (
    "jppfs_cor:ProceedsFromSubsidyIncome2OpeCF",
    "jppfs_cor:ProceedsFromSubsidyOpeCF",
)


# Reported operating-CF adjustments for investment activity, not gross cash receipts.
_OPERATING_INVESTMENT_ADJUSTMENT_CONCEPTS = (
    "jppfs_cor:DecreaseIncreaseInInvestmentSecuritiesForSaleOpeCF",
    "jppfs_cor:LossGainOnInvestmentsInPartnershipOpeCF",
)


# Explicit capital allocation lines from retained type=5 statements. Unlike
# equipment acquisition, these are distinct investing/financing cash flows.
# Keep each reported amount per period; do not infer refinancing, recurring
# or total uses, or infer overlap between a short-term net change and gross lines.
_CAPITAL_ALLOCATION_CONCEPTS = {
    "jpigp_cor:PurchaseOfInvestmentsInvCFIFRS": ("IFRS", "investment_purchase", "investing"),
    "jpigp_cor:ProceedsFromSaleOfInvestmentsInvCFIFRS": (
        "IFRS",
        "investment_sale_proceeds",
        "investing",
    ),
    "jpigp_cor:PaymentsForAcquisitionOfBusinessesInvCFIFRS": (
        "IFRS",
        "business_acquisition",
        "investing",
    ),
    (
        "jpigp_cor:PaymentsForAcquisitionOfInterestsInSubsidiaries"
        "FromNonControllingInterestsFinCFIFRS"
    ): (
        "IFRS",
        "subsidiary_interests_acquired_from_noncontrolling",
        "financing",
    ),
    ("jppfs_cor:PurchaseOfInvestmentsInSubsidiariesResultingInChangeInScopeOfConsolidationInvCF"): (
        "Japan GAAP",
        "subsidiary_shares_acquired_with_scope_change",
        "investing",
    ),
    (
        "jppfs_cor:ProceedsFromPurchaseOfInvestmentsInSubsidiaries"
        "ResultingInChangeInScopeOfConsolidationInvCF"
    ): (
        "Japan GAAP",
        "subsidiary_shares_acquired_with_scope_change_net_cash_receipt",
        "investing",
    ),
    (
        "jppfs_cor:PaymentsFromChangesInOwnershipInterestsInSubsidiaries"
        "ThatDoNotResultInChangeInScopeOfConsolidationFinCF"
    ): ("Japan GAAP", "subsidiary_shares_acquired_without_scope_change", "financing"),
    "jppfs_cor:ProceedsFromSalesOfPropertyPlantAndEquipmentInvCF": (
        "Japan GAAP",
        "ppe_sale_proceeds",
        "investing",
    ),
    "jppfs_cor:PurchaseOfLongTermPrepaidExpensesInvCF": (
        "Japan GAAP",
        "long_term_prepaid_expenses_purchase",
        "investing",
    ),
    "jppfs_cor:PaymentsForGuaranteeDepositsInvCF": (
        "Japan GAAP",
        "guarantee_deposit_payment",
        "investing",
    ),
    "jppfs_cor:ProceedsFromCollectionOfGuaranteeDepositsInvCF": (
        "Japan GAAP",
        "guarantee_deposit_collection",
        "investing",
    ),
    "jppfs_cor:PaymentsForLeaseAndGuaranteeDepositsInvCF": (
        "Japan GAAP",
        "lease_and_guarantee_deposit_payment",
        "investing",
    ),
    "jppfs_cor:ProceedsFromCollectionOfLeaseAndGuaranteeDepositsInvCF": (
        "Japan GAAP",
        "lease_and_guarantee_deposit_collection",
        "investing",
    ),
    "jppfs_cor:PaymentsForInvestmentsInCapitalInvCF": (
        "Japan GAAP",
        "investment_in_capital_payment",
        "investing",
    ),
    "jppfs_cor:CollectionOfInvestmentsInCapitalInvCF": (
        "Japan GAAP",
        "investment_in_capital_collection",
        "investing",
    ),
    "jppfs_cor:RedemptionOfBondsFinCF": ("Japan GAAP", "bond_redemption", "financing"),
    "jppfs_cor:ProceedsFromLongTermLoansPayableFinCF": (
        "Japan GAAP",
        "long_term_loan_proceeds",
        "financing",
    ),
    "jppfs_cor:RepaymentOfLongTermLoansPayableFinCF": (
        "Japan GAAP",
        "long_term_loan_repayment",
        "financing",
    ),
    "jppfs_cor:IncreaseDecreaseInShortTermLoansPayableFinCF": (
        "Japan GAAP",
        "short_term_loan_net_change",
        "financing",
    ),
    "jppfs_cor:NetIncreaseDecreaseInShortTermLoansPayableFinCF": (
        "Japan GAAP",
        "short_term_loan_net_change",
        "financing",
    ),
    "jppfs_cor:RepaymentsOfInstallmentPayablesFinCF": (
        "Japan GAAP",
        "installment_payable_repayment",
        "financing",
    ),
    "jppfs_cor:PaymentsForInstallmentPayablesPropertyAndEquipmentFinCF": (
        "Japan GAAP",
        "equipment_installment_payable_repayment",
        "financing",
    ),
    "jpigp_cor:ProceedsFromLongTermBorrowingsFinCFIFRS": (
        "IFRS",
        "long_term_loan_proceeds",
        "financing",
    ),
    "jpigp_cor:RepaymentsOfLongTermBorrowingsFinCFIFRS": (
        "IFRS",
        "long_term_loan_repayment",
        "financing",
    ),
    "jpigp_cor:NetIncreaseDecreaseInShortTermBorrowingsFinCFIFRS": (
        "IFRS",
        "short_term_loan_net_change",
        "financing",
    ),
    "jppfs_cor:IncreaseInShortTermLoansPayableFinCF": (
        "Japan GAAP",
        "short_term_loan_proceeds",
        "financing",
    ),
    "jppfs_cor:DecreaseInShortTermLoansPayableFinCF": (
        "Japan GAAP",
        "short_term_loan_repayment",
        "financing",
    ),
    "jpigp_cor:ProceedsFromShortTermBorrowingsFinCFIFRS": (
        "IFRS",
        "short_term_loan_proceeds",
        "financing",
    ),
    "jpigp_cor:RepaymentsOfShortTermBorrowingsFinCFIFRS": (
        "IFRS",
        "short_term_loan_repayment",
        "financing",
    ),
}


# JGAAP has distinct balance-sheet deposits and cash-flow equivalents. IFRS
# reports the cash-equivalent concept itself; do not alias it to deposits.
_BALANCE_CASH_CONCEPTS: dict[
    str, dict[str, Literal["cash_and_deposits", "cash_and_cash_equivalents"]]
] = {
    "Japan GAAP": {
        "jppfs_cor:CashAndDeposits": "cash_and_deposits",
        "jppfs_cor:CashAndCashEquivalents": "cash_and_cash_equivalents",
    },
    "IFRS": {"jpigp_cor:CashAndCashEquivalentsIFRS": "cash_and_cash_equivalents"},
}
_RECONCILIATION_NOTE = (
    "jpcrp_cor:ReconciliationOfEndingBalanceOfCashAndCashEquivalents"
    "WithAccountBalancesPerBalanceSheetTextBlock"
)


class _CashBalanceFact(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: Literal["cash_and_deposits", "cash_and_cash_equivalents"]
    source_concept: str
    source_context: str
    amount_jpy: int


class _CashReconciliationNote(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    source_concept: str
    source_context: str
    text: str


class _CashBalanceEvidence(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    measurement_date: date
    read_semantics: Literal["point_in_time_not_ttm_or_surplus_cash"] = (
        "point_in_time_not_ttm_or_surplus_cash"
    )
    facts: tuple[_CashBalanceFact, ...]
    reconciliation_note: _CashReconciliationNote | None = None


def _cash_balance_evidence(
    rows: Sequence[Mapping[str, str]],
    *,
    standard: str,
    basis: str,
    annual: bool,
    measurement_date: date,
) -> _CashBalanceEvidence | None:
    # The bridge has already proved filing identity, declared accounting
    # standard, scope and current dates. These are instant facts, never an
    # additional flow operand or an alternative to the selected balance metric.
    period = "CurrentYear" if annual else "Interim"
    suffix = "_NonConsolidatedMember" if basis == "non_consolidated" else ""
    instant = period + "Instant" + suffix
    duration = period + "Duration" + suffix
    concepts = _BALANCE_CASH_CONCEPTS[standard]
    amounts = exact_jpy_amounts(rows, tuple(concepts), instant, _integer_amount)
    if not amounts:
        return None
    note = None
    if standard == "Japan GAAP":
        # Type5 flattens the XHTML table into text, sometimes joining numeric
        # cells. Preserve the issuer's exact note, not numbers guessed from it.
        notes = {
            (row["ユニットID"], row["値"])
            for row in rows
            if row["要素ID"] == _RECONCILIATION_NOTE and row["コンテキストID"] == duration
        }
        if len(notes) == 1:
            unit, text = next(iter(notes))
            if unit == "－" and text and text.strip():
                note = _CashReconciliationNote(
                    source_concept=_RECONCILIATION_NOTE, source_context=duration, text=text
                )
    return _CashBalanceEvidence(
        measurement_date=measurement_date,
        facts=tuple(
            _CashBalanceFact(
                kind=kind,
                source_concept=concept,
                source_context=instant,
                amount_jpy=amounts[concept],
            )
            for concept, kind in concepts.items()
            if concept in amounts
        ),
        reconciliation_note=note,
    )


class Period(BaseModel):
    start: date
    end: date
    context: str
    amounts: dict[str, int | None]
    reported_cash_amounts: dict[str, int]
    reported_working_capital_amounts: dict[str, int]
    reported_capital_allocation_amounts: dict[str, int]
    reported_combined_equipment_amounts: dict[str, int]
    reported_noncurrent_asset_acquisition_amounts: dict[str, int]
    reported_software_acquisition_amounts: dict[str, int]
    reported_financing_cash_amounts: dict[str, int]
    reported_share_based_compensation_amounts: dict[str, int]
    reported_grant_cash_amounts: dict[str, int]
    reported_operating_investment_adjustment_amounts: dict[str, int]


def _cash_detail(concept: str, amount: int) -> dict[str, object]:
    kind, role = reported_cash_semantics(concept)
    return {"source_concept": concept, "amount_jpy": amount, "kind": kind, "role": role}


def _capital_allocation_detail(concept: str, amount: int) -> dict[str, object]:
    _, kind, role = _CAPITAL_ALLOCATION_CONCEPTS[concept]
    return {"source_concept": concept, "amount_jpy": amount, "kind": kind, "role": role}


def _reported_line_details(
    amounts: dict[str, int],
    context: str,
    semantics: str,
    *,
    role: Literal["operating", "investing", "financing"],
) -> list[dict[str, object]]:
    return [
        {
            "source_concept": concept,
            "source_context": context,
            "amount_jpy": amount,
            "role": role,
            "read_semantics": semantics,
        }
        for concept, amount in amounts.items()
    ]


def _period_payload(period: Period) -> dict[str, object]:
    return {
        **period.model_dump(
            mode="json",
            exclude={
                "reported_cash_amounts",
                "reported_working_capital_amounts",
                "reported_capital_allocation_amounts",
                "reported_combined_equipment_amounts",
                "reported_noncurrent_asset_acquisition_amounts",
                "reported_software_acquisition_amounts",
                "reported_financing_cash_amounts",
                "reported_share_based_compensation_amounts",
                "reported_grant_cash_amounts",
                "reported_operating_investment_adjustment_amounts",
            },
        ),
        "reported_cash_facts": [
            {**_cash_detail(concept, amount), "source_context": period.context}
            for concept, amount in sorted(period.reported_cash_amounts.items())
        ],
        **(
            {
                "reported_working_capital_facts": [
                    {
                        "source_concept": concept,
                        "source_context": period.context,
                        "amount_jpy": amount,
                    }
                    for concept, amount in sorted(period.reported_working_capital_amounts.items())
                ],
                "working_capital_read_semantics": "reported_lines_not_additive_or_normalized",
            }
            if period.reported_working_capital_amounts
            else {}
        ),
        **(
            {
                "reported_combined_equipment_facts": _reported_line_details(
                    period.reported_combined_equipment_amounts,
                    period.context,
                    "reported_combined_line_not_additive_or_ttm",
                    role="investing",
                )
            }
            if period.reported_combined_equipment_amounts
            else {}
        ),
        **(
            {
                "reported_noncurrent_asset_acquisition_facts": _reported_line_details(
                    period.reported_noncurrent_asset_acquisition_amounts,
                    period.context,
                    "reported_fixed_asset_line_not_ppe_intangible_total_or_additive_or_ttm",
                    role="investing",
                )
            }
            if period.reported_noncurrent_asset_acquisition_amounts
            else {}
        ),
        **(
            {
                "reported_software_acquisition_facts": _reported_line_details(
                    period.reported_software_acquisition_amounts,
                    period.context,
                    "reported_named_line_not_total_intangible_or_additive_or_ttm",
                    role="investing",
                )
            }
            if period.reported_software_acquisition_amounts
            else {}
        ),
        **(
            {
                "reported_financing_cash_facts": _reported_line_details(
                    period.reported_financing_cash_amounts,
                    period.context,
                    "reported_financing_line_not_additive_or_ttm",
                    role="financing",
                )
            }
            if period.reported_financing_cash_amounts
            else {}
        ),
        **(
            {
                "reported_share_based_compensation_facts": _reported_line_details(
                    period.reported_share_based_compensation_amounts,
                    period.context,
                    "reported_noncash_operating_adjustment_not_cash_outflow_or_ttm",
                    role="operating",
                )
            }
            if period.reported_share_based_compensation_amounts
            else {}
        ),
        **(
            {
                "reported_grant_cash_facts": _reported_line_details(
                    period.reported_grant_cash_amounts,
                    period.context,
                    "reported_grant_receipt_not_additive_or_ttm",
                    role="operating",
                )
            }
            if period.reported_grant_cash_amounts
            else {}
        ),
        **(
            {
                "reported_operating_investment_adjustment_facts": _reported_line_details(
                    period.reported_operating_investment_adjustment_amounts,
                    period.context,
                    "reported_operating_investment_adjustment_not_cash_receipt_or_ttm",
                    role="operating",
                )
            }
            if period.reported_operating_investment_adjustment_amounts
            else {}
        ),
        **(
            {
                "reported_capital_allocation_facts": [
                    {
                        **_capital_allocation_detail(concept, amount),
                        "source_context": period.context,
                    }
                    for concept, amount in sorted(
                        period.reported_capital_allocation_amounts.items()
                    )
                ]
            }
            if period.reported_capital_allocation_amounts
            else {}
        ),
    }


type _ParsedPeriods = tuple[
    str,
    str,
    tuple[Period, ...] | None,
    _CashBalanceEvidence | None,
    ReportedOrdinaryShareBounds | None,
    dict[str, object] | None,
]
type _InterimObservation = tuple[
    Literal["ordinary_share_bounds", "post_period_events_note"], dict[str, object]
]


def _periods(
    rows: Sequence[Mapping[str, str]],
    ticker: str,
    source: Filing,
    *,
    annual: bool,
    basis: str,
    include_comparative_annual: bool = False,
    include_comparative_interim: bool = True,
) -> _ParsedPeriods | None:
    def dei(name: str) -> str | None:
        return reported_dei_value(rows, name)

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
    capital_allocation = tuple(
        concept
        for concept, (declared, kind, _) in _CAPITAL_ALLOCATION_CONCEPTS.items()
        if declared == standard
        and (
            basis == "consolidated"
            or kind
            not in {
                "subsidiary_shares_acquired_with_scope_change",
                "subsidiary_shares_acquired_with_scope_change_net_cash_receipt",
                "subsidiary_shares_acquired_without_scope_change",
            }
        )
    )
    financing_cash = reported_financing_cash_concepts(standard, annual=annual, basis=basis)
    working_capital = (
        _IFRS_WORKING_CAPITAL_CONCEPTS
        if standard == "IFRS"
        else reported_jgaap_working_capital_concepts()
    )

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
            if key != "operating_cash_flow":
                amount = equipment_cash_paid(amount)
            amounts[key] = amount
        return Period(
            start=begin,
            end=finish,
            context=context,
            amounts=amounts,
            reported_cash_amounts=exact_jpy_amounts(
                rows, reported_cash_concepts(standard), context, _integer_amount
            ),
            reported_working_capital_amounts=exact_jpy_amounts(
                rows, working_capital, context, _integer_amount
            )
            if amounts["operating_cash_flow"] is not None
            else {},
            reported_capital_allocation_amounts=exact_jpy_amounts(
                rows, capital_allocation, context, _integer_amount
            ),
            reported_combined_equipment_amounts=exact_jpy_amounts(
                rows, (_COMBINED_EQUIPMENT_CONCEPTS[standard],), context, _integer_amount
            ),
            reported_noncurrent_asset_acquisition_amounts=exact_jpy_amounts(
                rows, (_NONCURRENT_ASSET_ACQUISITION_CONCEPT,), context, _integer_amount
            )
            if standard == "Japan GAAP"
            else {},
            reported_software_acquisition_amounts=exact_jpy_amounts(
                rows, (_SOFTWARE_ACQUISITION_CONCEPT,), context, _integer_amount
            )
            if standard == "Japan GAAP"
            else {},
            reported_financing_cash_amounts=exact_jpy_amounts(
                rows, financing_cash, context, _integer_amount
            ),
            reported_share_based_compensation_amounts=exact_jpy_amounts(
                rows, (_SHARE_BASED_COMPENSATION_CONCEPTS[standard],), context, _integer_amount
            ),
            reported_grant_cash_amounts=exact_jpy_amounts(
                rows, _GRANT_CASH_CONCEPTS, context, _integer_amount
            )
            if standard == "Japan GAAP"
            else {},
            reported_operating_investment_adjustment_amounts=exact_jpy_amounts(
                rows, _OPERATING_INVESTMENT_ADJUSTMENT_CONCEPTS, context, _integer_amount
            )
            if standard == "Japan GAAP" and amounts["operating_cash_flow"] is not None
            else {},
        )

    bounds = None
    if not annual:
        try:
            period_end = date.fromisoformat(dei("CurrentPeriodEndDate") or "")
        except ValueError:
            pass
        else:
            bounds = ordinary_share_voting_bounds(
                rows, period_end=period_end, filed_on=source.submitted_at.astimezone(JST).date()
            )

    if annual:
        values = [
            period("CurrentYearDuration", "CurrentFiscalYearStartDate", "CurrentFiscalYearEndDate")
        ]
    else:
        values = [
            period("InterimDuration", "CurrentFiscalYearStartDate", "CurrentPeriodEndDate"),
        ]
        if include_comparative_interim:
            values.append(
                period(
                    "Prior1InterimDuration",
                    "PreviousFiscalYearStartDate",
                    "ComparativePeriodEndDate",
                )
            )
    note: dict[str, object] | None = None
    current = values[0]
    # Preserve the proven current consolidated JP half-year note verbatim.
    # A text block is not a typed event, a completion test or a cash-flow item.
    if (
        not annual
        and standard == "Japan GAAP"
        and basis == "consolidated"
        and current is not None
        and dei("TypeOfCurrentPeriod") == "HY"
    ):
        reported = [
            row
            for row in rows
            if row["要素ID"] == EDINET_POST_PERIOD_ISSUE_ELEMENT
            and row["コンテキストID"] == "InterimDuration"
        ]
        if reported and all(row["ユニットID"] == "－" for row in reported):
            texts = {row["値"] for row in reported}
            if len(texts) == 1 and (text := next(iter(texts))) and text.strip():
                note = {
                    "period_start": current.start.isoformat(),
                    "period_end": current.end.isoformat(),
                    "source_concept": EDINET_POST_PERIOD_ISSUE_ELEMENT,
                    "source_context": "InterimDuration",
                    "reported_text": text,
                    "read_semantics": "reported_note_not_verified_event_status_or_cash",
                }
    # A missing comparative period must not erase a verified current period.
    # The pair consumer separately requires both periods before any arithmetic.
    if current is None:
        return (
            (issuer, standard, None, None, bounds, note)
            if bounds is not None or note is not None
            else None
        )
    periods = tuple(p for p in values if p is not None)
    if annual and include_comparative_annual:
        prior = period(
            "Prior1YearDuration", "PreviousFiscalYearStartDate", "PreviousFiscalYearEndDate"
        )
        comparative_end_reported = any(
            row["要素ID"] == "jpdei_cor:ComparativePeriodEndDateDEI"
            and row["コンテキストID"] == "FilingDateInstant"
            for row in rows
        )
        if (
            prior is not None
            and is_annual_period(prior.start, prior.end)
            and prior.end + timedelta(days=1) == periods[0].start
            and (
                not comparative_end_reported
                or dei("ComparativePeriodEndDate") == prior.end.isoformat()
            )
            and (
                any(value is not None for value in prior.amounts.values())
                or any(
                    (
                        prior.reported_cash_amounts,
                        prior.reported_working_capital_amounts,
                        prior.reported_capital_allocation_amounts,
                        prior.reported_combined_equipment_amounts,
                        prior.reported_noncurrent_asset_acquisition_amounts,
                        prior.reported_software_acquisition_amounts,
                        prior.reported_financing_cash_amounts,
                        prior.reported_share_based_compensation_amounts,
                        prior.reported_grant_cash_amounts,
                        prior.reported_operating_investment_adjustment_amounts,
                    )
                )
            )
        ):
            periods += (prior,)
    return (
        issuer,
        standard,
        periods,
        _cash_balance_evidence(
            rows, standard=standard, basis=basis, annual=annual, measurement_date=periods[0].end
        ),
        bounds,
        note,
    )


def _interim_research_observations(
    parsed: _ParsedPeriods,
    ticker: str,
    *,
    basis: str,
    source: Filing,
    receipt: ArchiveMetadata,
) -> Iterator[_InterimObservation]:
    """Emit validated interim stock/note evidence independently of annual cash comparison."""
    if parsed[4] is not None:
        yield (
            "ordinary_share_bounds",
            {
                **parsed[4].model_dump(mode="json"),
                "source_doc_id": source.doc_id,
                "source_archive_sha256": source.sha256,
                "source_submitted_at": source.model_dump(mode="json")["submitted_at"],
                "source_received_at_utc": receipt.model_dump(mode="json")["received_at_utc"],
            },
        )
    if parsed[5] is not None and (
        receipt.received_at_utc is None or receipt.received_at_utc >= source.submitted_at
    ):
        yield (
            "post_period_events_note",
            {
                **parsed[5],
                "source_stored_on": receipt.stored_on.isoformat(),
                "ticker": ticker,
                "issuer": parsed[0],
                "accounting_standard": parsed[1],
                "consolidation_basis": basis,
                "source_doc_id": source.doc_id,
                "source_archive_sha256": source.sha256,
                "source_submitted_at": source.model_dump(mode="json")["submitted_at"],
                "source_received_at_utc": receipt.model_dump(mode="json")["received_at_utc"],
            },
        )


def read_annual_cash_research(
    ticker: str,
    archives: FixedEdinetArchives,
    *,
    doc_id: str,
    submitted_at: datetime,
    expected_period: tuple[date, date],
    basis: str,
    cutoff: datetime,
    reader: SelectedEdinetResearchReader | None = None,
) -> dict[str, object] | None:
    """Read one already selected annual filing, separate from a cash-flow bridge."""
    if basis not in {"consolidated", "non_consolidated"} or not is_annual_period(*expected_period):
        return None
    receipt = archives.metadata(doc_id, 5)
    if receipt is None or not _archive_available(receipt, submitted_at, cutoff):
        return None
    source = Filing(doc_id=doc_id, sha256=receipt.sha256, submitted_at=submitted_at)
    reader = reader or SelectedEdinetResearchReader(archives)
    if reader.archives is not archives:
        raise ValueError("research reader must use the same fixed EDINET archive")
    parsed = _periods(
        reader.read(doc_id),
        ticker,
        source,
        annual=True,
        basis=basis,
        include_comparative_annual=True,
    )
    if parsed is None or parsed[2] is None:
        return None
    period = parsed[2][0]
    if (period.start, period.end) != expected_period:
        return None
    # L2 already contains the reported CFO, acquisition components and cash
    # tax/interest observations. Keep only the exact period and extra facts.
    details = _period_payload(period)
    del details["amounts"], details["reported_cash_facts"]
    return {
        "ticker": ticker,
        "issuer": parsed[0],
        "accounting_standard": parsed[1],
        "consolidation_basis": basis,
        "currency": "JPY",
        "source": {
            **receipt.model_dump(mode="json"),
            "submitted_at": source.model_dump(mode="json")["submitted_at"],
        },
        "period": details,
        **({"comparative_annual": _period_payload(parsed[2][1])} if len(parsed[2]) > 1 else {}),
        **(
            {"reported_cash_balance_evidence": parsed[3].model_dump(mode="json", exclude_none=True)}
            if parsed[3] is not None
            else {}
        ),
        "read_semantics": "reported_annual_period_not_ttm_or_distributable_cash",
    }


def read_selected_interim_research(
    ticker: str,
    reader: SelectedEdinetResearchReader,
    *,
    doc_id: str,
    submitted_at: datetime,
    expected_period: tuple[date, date],
    basis: str,
    cutoff: datetime,
) -> Iterator[_InterimObservation | tuple[Literal["interim_cash_flow"], dict[str, object]]]:
    """Read the selected half-year original, retaining independent stock and note facts."""
    # Reuse the exact selected-source admission (including dates, amendment,
    # receipt, identity and scope), even when no raw fields were requested.
    selected = read_selected_edinet_fields(
        ticker,
        reader,
        doc_id=doc_id,
        document_type="160",
        submitted_at=submitted_at,
        expected_period=expected_period,
        basis=basis,
        cutoff=cutoff,
        requests=(),
    )
    if selected is None or selected["reported_current_period_end"] is None:
        return
    receipt = reader.archives.metadata(doc_id, 5)
    assert receipt is not None
    source = Filing(doc_id=doc_id, sha256=receipt.sha256, submitted_at=submitted_at)
    parsed = _periods(
        reader.read(doc_id),
        ticker,
        source,
        annual=False,
        basis=basis,
        include_comparative_interim=False,
    )
    if parsed is None:
        return
    yield from _interim_research_observations(
        parsed, ticker, basis=basis, source=source, receipt=receipt
    )
    if parsed[2] is None:
        return
    yield "interim_cash_flow", _interim_cash_payload(parsed, ticker, basis, selected["source"])


def _interim_cash_payload(
    parsed: _ParsedPeriods, ticker: str, basis: str, source: object
) -> dict[str, object]:
    assert parsed[2] is not None
    details = _period_payload(parsed[2][0])
    # As in the annual-only path, the current L2 amounts are not repeated.
    del details["amounts"], details["reported_cash_facts"]
    return {
        "ticker": ticker,
        "issuer": parsed[0],
        "accounting_standard": parsed[1],
        "consolidation_basis": basis,
        "currency": "JPY",
        "source": source,
        "period": details,
        **(
            {"reported_cash_balance_evidence": parsed[3].model_dump(mode="json", exclude_none=True)}
            if parsed[3] is not None
            else {}
        ),
        "read_semantics": "reported_interim_period_not_ttm_or_distributable_cash",
    }


def read_cash_bridge(
    ticker: str,
    sources: CashBridgeSources,
    archives: FixedEdinetArchives,
    *,
    basis: str,
    cutoff: datetime,
) -> dict[str, object] | None:
    """欠測は成分別に残し、既存の実績や候補を代替しない。"""
    for kind, result in read_edinet_pair_research(
        ticker, sources, archives, basis=basis, cutoff=cutoff
    ):
        if kind == "cash_flow":
            return result
    return None


def read_edinet_pair_research(
    ticker: str,
    sources: CashBridgeSources,
    archives: FixedEdinetArchives,
    *,
    basis: str,
    cutoff: datetime,
    reader: SelectedEdinetResearchReader | None = None,
    prior_annual_requests: tuple[SourceFieldRequest, ...] = (),
    prior_annual_labels: tuple[SourceLabelRequest, ...] = (),
    selected_interim_period: tuple[date, date] | None = None,
) -> Iterator[
    tuple[
        Literal[
            "ordinary_share_bounds",
            "post_period_events_note",
            "interim_cash_flow",
            "cash_flow",
            "prior_annual_source_fields",
        ],
        dict[str, object],
    ]
]:
    """Read each retained original once; a current stock fact is not a TTM operand.

    A proven interim observation is returned independently of a subsequently
    unavailable or incomparable annual source. A current-source failure cannot
    produce either observation.
    """
    if basis not in {"consolidated", "non_consolidated"}:
        return

    def verified(src: Filing) -> ArchiveMetadata | None:
        receipt = archives.metadata(src.doc_id, 5)
        if (
            receipt is None
            or receipt.sha256 != src.sha256
            or not _archive_available(receipt, src.submitted_at, cutoff)
        ):
            return None
        return receipt

    reader = reader or SelectedEdinetResearchReader(
        archives, sources.interim.doc_id if selected_interim_period is not None else None
    )
    if reader.archives is not archives:
        raise ValueError("research reader must use the same fixed EDINET archive")
    interim_receipt = verified(sources.interim)
    if interim_receipt is None:
        return
    h = _periods(
        reader.read(sources.interim.doc_id),
        ticker,
        sources.interim,
        annual=False,
        basis=basis,
    )
    if h is None:
        return
    yield from _interim_research_observations(
        h, ticker, basis=basis, source=sources.interim, receipt=interim_receipt
    )
    if selected_interim_period is not None and h[2] is not None:
        # Independently establish the currently selected original before the
        # preceding annual read can fail. The decoded current ZIP is shared.
        selected = read_selected_edinet_fields(
            ticker,
            reader,
            doc_id=sources.interim.doc_id,
            document_type="160",
            submitted_at=sources.interim.submitted_at,
            expected_period=selected_interim_period,
            basis=basis,
            cutoff=cutoff,
            requests=(),
            pinned_source=sources.interim,
        )
        if selected is not None and selected["reported_current_period_end"] is not None:
            yield "interim_cash_flow", _interim_cash_payload(h, ticker, basis, selected["source"])
    if (
        sources.annual.doc_id == sources.interim.doc_id
        or sources.annual.submitted_at >= sources.interim.submitted_at
        or h[2] is None
        or len(h[2]) != 2
        or verified(sources.annual) is None
    ):
        return
    # Cache the preceding annual's decoded cells only when raw fields were
    # requested, reusing the same selected-source reader and fixed archive.
    annual_reader = (
        SelectedEdinetResearchReader(archives, sources.annual.doc_id)
        if prior_annual_requests or prior_annual_labels
        else reader
    )
    a = _periods(
        annual_reader.read(sources.annual.doc_id),
        ticker,
        sources.annual,
        annual=True,
        basis=basis,
    )
    if not a or a[2] is None or a[:2] != h[:2]:
        return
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
        return
    totals: dict[str, int | None] = {}
    for key in _TAGS:
        x, y, z = fy.amounts[key], cur.amounts[key], prior.amounts[key]
        if x is None or y is None or z is None:
            totals[key] = None
            continue
        # Gross acquisition payments cannot be established by a negative
        # preceding half masked by positive current-period acquisition.
        preceding_half = x - z
        totals[key] = (
            None if key != "operating_cash_flow" and preceding_half < 0 else preceding_half + y
        )
    cfo = totals["operating_cash_flow"]
    ppe = totals["ppe_acquisitions"]
    intangible = totals["intangible_acquisitions"]
    # Same exact standard concept, and known in all three periods. In particular
    # net tax is not inferred from paid/refund and ambiguous JGAAP roles stay so.
    common = (
        fy.reported_cash_amounts.keys()
        & cur.reported_cash_amounts.keys()
        & prior.reported_cash_amounts.keys()
    )
    balance_evidence = {
        name: observation.model_dump(mode="json", exclude_none=True)
        for name, observation in (("annual", a[3]), ("interim", h[3]))
        if observation is not None
    }
    yield (
        "cash_flow",
        {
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
            **({"reported_cash_balance_evidence": balance_evidence} if balance_evidence else {}),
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
        },
    )
    if prior_annual_requests or prior_annual_labels:
        fields = read_selected_edinet_fields(
            ticker,
            annual_reader,
            doc_id=sources.annual.doc_id,
            document_type="120",
            submitted_at=sources.annual.submitted_at,
            expected_period=(fy.start, fy.end),
            basis=basis,
            cutoff=cutoff,
            requests=prior_annual_requests,
            pinned_source=sources.annual,
            labels=prior_annual_labels,
        )
        if fields is not None:
            yield "prior_annual_source_fields", fields
