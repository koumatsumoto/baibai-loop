"""EDINET CSV-ZIP financial statement parsing into metric records.

Extracts current statement balances and flows with their reported-period quality,
without annualizing interim statements. This is pure parsing over downloaded bytes,
separate from the API provider.
"""

from __future__ import annotations

import csv
import io
import zipfile
import zlib
from collections.abc import Callable, Mapping, Sequence
from datetime import date, datetime, timedelta
from math import inf, isfinite
from typing import Literal

from baibai_engine.data_collection.providers.edinet.fields import issuer_code_in_report_qname
from baibai_engine.data_collection.providers.edinet.models import EDINETProviderError
from baibai_engine.machine_analysis.observations.financials.edinet_cash_evidence import (
    EdinetReportedCashFact,
    canonical_cash_evidence,
    reported_cash_concepts,
    reported_cash_context,
)
from baibai_engine.machine_analysis.observations.financials.edinet_decode import to_float
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.share_basis import (
    completed_post_period_issue_basis,
    completed_post_period_treasury_disposal_basis,
    ordinary_share_basis,
)
from baibai_engine.machine_analysis.observations.financials.edinet_models import (
    CASH_MARGIN_SCOPE_UNCONFIRMED,
    REPORTED_DEBT_LOWER_BOUND,
    EdinetCashCurrencyContrast,
    EdinetMetricRecord,
    balance_date_matches_filing,
)
from baibai_engine.machine_analysis.observations.financials.metric_quality import TTMQuality
from baibai_engine.primitives.dates import add_months_clamped
from baibai_engine.primitives.time import JST


def parse_csv_zip_metric_record(
    *,
    ticker: str,
    doc_id: str,
    doc_type_code: str,
    content: bytes,
    submit_datetime: str | None = None,
    period_start: date | None = None,
    period_end: date | None = None,
    archive_received_at_utc: datetime | None = None,
    hy_amendment_parent: tuple[str, str] | None = None,
) -> EdinetMetricRecord:
    native_rows = read_csv_zip_rows(content)
    if not native_rows:
        return EdinetMetricRecord(
            ticker=ticker,
            source_doc_id=doc_id,
            document_type=doc_type_code,
            source_submit_datetime=submit_datetime,
            source_period_start=period_start,
            source_period_end=period_end,
            failure_reasons=("csv_parse_failed",),
        )

    quality = _flow_period_quality(doc_type_code, period_start, period_end, submit_datetime)
    consolidation_dei = _consolidation_dei_status(native_rows)
    statement_rows, accounting_standard, accounting_failure = _accounting_standard_rows(native_rows)
    rows, basis = _select_statement_rows(
        statement_rows, doc_type_code, consolidation_dei, accounting_standard=accounting_standard
    )
    has_ifrs_core = any(_row_element(row) in _IFRS_ELEMENTS for row in rows)
    if has_ifrs_core and any(_row_element(row) not in _IFRS_ELEMENTS for row in rows):
        rows, basis = [], None
        accounting_failure = "accounting_standard_dei_missing_for_mixed_facts"
    failures: list[str] = [accounting_failure] if accounting_failure is not None else []
    if consolidation_dei == "true" and basis is None:
        failures.append("consolidated_dei_no_supported_current_facts")
    elif consolidation_dei in {"conflict", "invalid"}:
        failures.append(f"consolidation_dei_{consolidation_dei}")
    elif consolidation_dei == "missing" and basis == "non_consolidated":
        failures.append("consolidation_dei_missing")
    if basis == "non_consolidated":
        failures.append("non_consolidated_fallback")

    sales_observations = _metric_observations(rows, _TAGS["sales"])
    preferred_sales = next(
        (sales_observations[tag] for tag in _TAGS["sales"] if tag in sales_observations), set()
    )
    sales = next(iter(preferred_sales)) if len(preferred_sales) == 1 else None
    # Distinct finite JPY observations of the preferred current concept are
    # not an absent sales observation. Keep both outcomes numerically unknown.
    sales_conflict = len({v for v in preferred_sales if v is not None and isfinite(v)}) > 1
    if (
        quality is TTMQuality.EXACT
        and accounting_standard == "Japan GAAP"
        and period_start is not None
        and period_end is not None
        and submit_datetime is not None
        and (
            (basis == "consolidated" and consolidation_dei == "true")
            or (basis == "non_consolidated" and consolidation_dei == "false")
        )
    ):
        context = (
            "CurrentYearDuration"
            if basis == "consolidated"
            else "CurrentYearDuration_NonConsolidatedMember"
        )
        if sales is None and not sales_observations:
            sales = _annual_completed_service_sales(
                statement_rows, context=context, period_start=period_start, period_end=period_end
            )
        elif sales is not None:
            operating_revenue = _annual_reported_operating_revenue(
                statement_rows,
                ticker=ticker,
                context=context,
                period_start=period_start,
                period_end=period_end,
                selected_sales=sales,
            )
            if operating_revenue is not None:
                sales = operating_revenue
    ocf = _single_metric(rows, _TAGS["ocf"])
    operating_profit = _single_metric(rows, _TAGS["operating_profit"])
    cash = _single_metric(rows, _TAGS["cash"])
    investment_securities = _single_metric(rows, _TAGS["investment_securities"])
    equity = _single_metric(rows, _TAGS["equity"])
    total_assets = _single_metric(rows, _TAGS["total_assets"])
    debt, debt_failures = _debt_metric(
        rows,
        statement_rows=statement_rows,
        accounting_standard=accounting_standard,
        ticker=ticker,
        basis=basis,
    )
    failures.extend(debt_failures)
    depreciation = _depreciation_metric(rows)
    capex_paid = _capex_metric(rows)
    annual = doc_type_code in {"120", "130"}
    interim = doc_type_code in {"160", "170"}
    if (
        annual
        and accounting_standard == "IFRS"
        and consolidation_dei == "true"
        and basis == "consolidated"
        and sales is not None
        and isfinite(sales)
        and ocf is not None
        and isfinite(ocf)
    ):
        # A reported discontinued-operation P&L amount does not say how much
        # cash belongs to it. The sales and aggregate CF scopes need review.
        concept = "jpigp_cor:ProfitLossBeforeTaxFromDiscontinuedOperationsIFRS"
        discontinued = exact_jpy_amounts(
            native_rows, (concept,), "CurrentYearDuration", _csv_value
        ).get(concept)
        if discontinued is not None and isfinite(discontinued) and discontinued != 0:
            failures.append(CASH_MARGIN_SCOPE_UNCONFIRMED)
    details = _capex_details(rows) if annual or interim else {}
    context = "CurrentYearDuration" if annual else "InterimDuration"
    if basis == "non_consolidated":
        context += "_NonConsolidatedMember"
    operating_rows = rows if annual else None
    if interim and accounting_standard == "Japan GAAP" and basis is not None:
        current_flows = [row for row in rows if _row_context(row) == context]
        operating_cash = _single_metric(current_flows, _TAGS["ocf"])
        if operating_cash is not None and isfinite(operating_cash):
            # Same-period components explain CFO; they do not change the reported total.
            operating_rows = current_flows
    if operating_rows is not None:
        details.update(
            _operating_cash_details(
                operating_rows,
                statement_rows=statement_rows,
                jgaap_current_context=(
                    context if accounting_standard == "Japan GAAP" and basis is not None else None
                ),
            )
        )
    if accounting_failure is None and consolidation_dei not in {"conflict", "invalid"}:
        if accounting_standard == "IFRS":
            if (annual and consolidation_dei == "true" and basis == "consolidated") or (
                interim and consolidation_dei in {"true", "false"} and basis is not None
            ):
                details.update(
                    _ifrs_cash_details(
                        native_rows, rows, annual=annual, standalone=basis == "non_consolidated"
                    )
                )
        elif not has_ifrs_core:
            # With no declaration, domestic notes do not belong to an IFRS core statement.
            details.update(_financing_cash_flow_details(statement_rows, doc_type_code, basis))
    ebitda = (
        operating_profit + depreciation
        if operating_profit is not None and depreciation is not None
        else None
    )
    fcf = ocf - capex_paid if ocf is not None and capex_paid is not None else None
    net_cash = (
        cash - debt
        if cash is not None and debt is not None and REPORTED_DEBT_LOWER_BOUND not in debt_failures
        else None
    )

    for name, value in (
        ("sales", sales),
        ("ocf", ocf),
        ("cash", cash),
        ("investment_securities", investment_securities),
        ("capex", capex_paid),
    ):
        if value is None:
            failures.append(
                "metric_conflict:sales"
                if name == "sales" and sales_conflict
                else f"metric_unavailable:{name}"
            )
    if debt is None:
        failures.append("metric_unavailable:debt")

    return EdinetMetricRecord(
        ticker=ticker,
        sales_ttm=sales,
        ocf_ttm=ocf,
        debt=debt,
        cash=cash,
        investment_securities=investment_securities,
        ebitda_ttm=ebitda,
        consolidation_basis=basis,
        ttm_quality_ev_ebitda=quality if ebitda is not None else TTMQuality.UNAVAILABLE,
        ttm_quality_p_s=quality if sales is not None else TTMQuality.UNAVAILABLE,
        ttm_quality_pcfr=quality if ocf is not None else TTMQuality.UNAVAILABLE,
        operating_profit_ttm=operating_profit,
        depreciation_and_amortization_ttm=depreciation,
        capex_ttm=capex_paid,
        ocf_receivables_cash_effect=details.get("ocf_receivables_cash_effect"),
        ocf_inventories_cash_effect=details.get("ocf_inventories_cash_effect"),
        ocf_payables_cash_effect=details.get("ocf_payables_cash_effect"),
        ocf_contract_liabilities_cash_effect=details.get("ocf_contract_liabilities_cash_effect"),
        ocf_advances_received_cash_effect=details.get("ocf_advances_received_cash_effect"),
        ocf_unearned_revenue_cash_effect=details.get("ocf_unearned_revenue_cash_effect"),
        ocf_construction_advances_cash_effect=details.get("ocf_construction_advances_cash_effect"),
        ocf_other_payables_cash_effect=details.get("ocf_other_payables_cash_effect"),
        capex_ppe_reported=details.get("capex_ppe_reported"),
        capex_intangible_reported=details.get("capex_intangible_reported"),
        financing_lease_repayments_cash_effect=details.get(
            "financing_lease_repayments_cash_effect"
        ),
        financing_noncontrolling_dividends_cash_effect=details.get(
            "financing_noncontrolling_dividends_cash_effect"
        ),
        fcf_ttm=fcf,
        net_cash=net_cash,
        equity=equity,
        total_assets=total_assets,
        ttm_quality_fcf=quality if fcf is not None else TTMQuality.UNAVAILABLE,
        ttm_quality_net_cash=TTMQuality.EXACT if net_cash is not None else TTMQuality.UNAVAILABLE,
        source_doc_id=doc_id,
        document_type=doc_type_code,
        source_submit_datetime=submit_datetime,
        source_period_start=period_start,
        source_period_end=period_end,
        reported_ordinary_share_basis=ordinary_share_basis(
            native_rows,
            content=content,
            doc_type=doc_type_code,
            period_end=period_end,
            submit_datetime=submit_datetime,
        )
        or (
            completed_post_period_issue_basis(
                native_rows,
                ticker=ticker,
                content=content,
                doc_type=doc_type_code,
                period_start=period_start,
                period_end=period_end,
                submit_datetime=submit_datetime,
                archive_received_at_utc=archive_received_at_utc,
            )
            or completed_post_period_treasury_disposal_basis(
                native_rows,
                ticker=ticker,
                content=content,
                doc_type=doc_type_code,
                period_start=period_start,
                period_end=period_end,
                submit_datetime=submit_datetime,
                archive_received_at_utc=archive_received_at_utc,
            )
            if accounting_standard == "Japan GAAP" and basis == "consolidated"
            else None
        ),
        reported_cash_flow_evidence=_reported_cash_flow_evidence(
            native_rows,
            rows,
            accounting_standard=accounting_standard,
            basis=basis,
            doc_type_code=doc_type_code,
        ),
        reported_cash_currency_contrast=(
            _reported_cash_currency_contrast(
                native_rows, ticker, period_start, period_end, submit_datetime
            )
            if doc_type_code == "160"
            and accounting_standard == "IFRS"
            and consolidation_dei == "true"
            and basis == "consolidated"
            else None
        ),
        balance_sheet_date=_reported_balance_date(
            native_rows,
            rows,
            ticker=ticker,
            hy_amendment_parent=(
                hy_amendment_parent
                if hy_amendment_parent is not None and hy_amendment_parent[0] != doc_id
                else None
            ),
            doc_type=doc_type_code,
            basis=basis,
            period_start=period_start,
            period_end=period_end,
            submitted=submit_datetime,
            cash=cash,
            debt=debt,
            securities=investment_securities,
        ),
        capex_source="purchase_of_fixed_assets" if capex_paid is not None else None,
        failure_reasons=tuple(dict.fromkeys(failures)),
    )


# Only standard IFRS concepts whose statement meaning has been checked against
# native CSV/XBRL are aliases. Issuer extensions and similarly named totals are
# not inferred. In particular, bonds/borrowings alone do not establish complete
# financial debt, and other financial assets are not investment securities.
_IFRS_ALIASES = {
    "jpigp_cor:RevenueIFRS": "jppfs_cor:NetSales",
    "jpigp_cor:NetSalesIFRS": "jppfs_cor:NetSales",
    "jpigp_cor:NetCashProvidedByUsedInOperatingActivitiesIFRS": (
        "jppfs_cor:NetCashProvidedByUsedInOperatingActivities"
    ),
    "jpigp_cor:OperatingProfitLossIFRS": "jppfs_cor:OperatingIncome",
    "jpigp_cor:CashAndCashEquivalentsIFRS": "jppfs_cor:CashAndCashEquivalents",
    "jpigp_cor:EquityIFRS": "jppfs_cor:NetAssets",
    "jpigp_cor:AssetsIFRS": "jppfs_cor:Assets",
    "jpigp_cor:DepreciationAndAmortizationOpeCFIFRS": "jppfs_cor:DepreciationAndAmortizationOpeCF",
    "jpigp_cor:DecreaseIncreaseInInventoriesOpeCFIFRS": (
        "jppfs_cor:DecreaseIncreaseInInventoriesOpeCF"
    ),
    "jpigp_cor:PurchaseOfPropertyPlantAndEquipmentInvCFIFRS": (
        "jppfs_cor:PurchaseOfPropertyPlantAndEquipmentInvCF"
    ),
    "jpigp_cor:PurchaseOfIntangibleAssetsInvCFIFRS": "jppfs_cor:PurchaseOfIntangibleAssetsInvCF",
    "jpigp_cor:PurchaseOfPropertyPlantAndEquipmentAndIntangibleAssetsInvCFIFRS": (
        "jppfs_cor:PurchaseOfPropertyPlantAndEquipmentAndIntangibleAssetsInvCF"
    ),
}

_IFRS_AGGREGATE_BORROWINGS = (
    "jpigp_cor:BondsAndBorrowingsCLIFRS",
    "jpigp_cor:BondsAndBorrowingsNCLIFRS",
)
_IFRS_LEASE_COMPONENTS = (
    "jpigp_cor:LeaseLiabilitiesCLIFRS",
    "jpigp_cor:LeaseLiabilitiesNCLIFRS",
)
_IFRS_DEBT_COMPONENTS = _IFRS_AGGREGATE_BORROWINGS + _IFRS_LEASE_COMPONENTS
_IFRS_BORROWINGS_COMPONENTS = (
    "jpigp_cor:BorrowingsCLIFRS",
    "jpigp_cor:BorrowingsNCLIFRS",
)
_IFRS_ELEMENTS = _IFRS_ALIASES.keys() | set(_IFRS_DEBT_COMPONENTS + _IFRS_BORROWINGS_COMPONENTS)


# ガス事業会計規則の１年内固定負債は、期限の分類であって利子負担の分類ではない。
_GAS_MIXED_CURRENT_LIABILITY = "jppfs_cor:CurrentPortionOfNoncurrentLiabilitiesCLGAS"

# Issuer extensions observed in the current BS of early lease adopters.
# These local names are uncertainty markers, not standard amount aliases.
_ISSUER_LEASE_BALANCE_NAMES = frozenset(
    {
        "LeaseLiabilitiesCL",
        "LeaseLiabilitiesNCL",
        "LeaseLiabilitiesNewCL",
        "LeaseLiabilitiesNewNCL",
    }
)
# The two current issuer-specific installment disclosures are confirmed
# in S100ZFS6 and S100Z7R4. Keep the latter's literal spelling.
_STANDARD_INSTALLMENT_BALANCE = "jppfs_cor:LongTermAccountsPayableInstallmentPurchase"
_ISSUER_INSTALLMENT_BALANCE_NAMES = {
    "E03295": "AccountsPayableInstallmentPurchaseCL",
    "E05264": "CurrentPortionOfLongTermAccountsPayableInstallmentPurchaesCL",
}
_INSTALLMENT_BALANCE_UNCERTAINTY = "unresolved_installment_purchase_balance"

_JP_BANK_LOAN_COMPONENTS = (
    "jppfs_cor:ShortTermLoansPayable",
    "jppfs_cor:CurrentPortionOfLongTermLoansPayable",
    "jppfs_cor:LongTermLoansPayable",
)


# Exact qualified standard concepts. Issuer local-name homonyms are not aliases.
_TAGS: dict[str, tuple[str, ...]] = {
    "sales": (
        "jppfs_cor:NetSales",
        "jpcrp_cor:RevenuesFromExternalCustomers",
    ),
    "ocf": ("jppfs_cor:NetCashProvidedByUsedInOperatingActivities",),
    "operating_profit": ("jppfs_cor:OperatingIncome",),
    "cash": (
        "jppfs_cor:CashAndDeposits",
        "jppfs_cor:CashAndCashEquivalents",
    ),
    "investment_securities": ("jppfs_cor:InvestmentSecurities",),
    "equity": ("jppfs_cor:NetAssets",),
    "total_assets": ("jppfs_cor:Assets",),
    "debt_components": (
        *_JP_BANK_LOAN_COMPONENTS,
        "jppfs_cor:CommercialPapersLiabilities",
        "jppfs_cor:CurrentPortionOfBonds",
        "jppfs_cor:BondsPayable",
        "jppfs_cor:ConvertibleBondTypeBondsWithSubscriptionRightsToShares",
        "jppfs_cor:LeaseObligationsCL",
        "jppfs_cor:LeaseObligationsNCL",
    ),
    # These balances occur beside the supported debt components in bank-style
    # statements. Their presence does not define complete bank debt or justify
    # treating deposits and other funding as ordinary corporate debt.
    "unsupported_debt_components": (
        "jppfs_cor:BorrowedMoneyLiabilitiesBNK",
        "jppfs_cor:ShortTermBondsPayable",
    ),
    "ifrs_debt_components": _IFRS_DEBT_COMPONENTS,
    "depreciation": (
        "jppfs_cor:DepreciationAndAmortizationOpeCF",
        "jppfs_cor:DepreciationAndOtherAmortizationOpeCF",
        "jppfs_cor:AmortizationOfGoodwillOpeCF",
    ),
    "capex_total": ("jppfs_cor:PurchaseOfPropertyPlantAndEquipmentAndIntangibleAssetsInvCF",),
    "capex_tangible": ("jppfs_cor:PurchaseOfPropertyPlantAndEquipmentInvCF",),
    "capex_intangible": ("jppfs_cor:PurchaseOfIntangibleAssetsInvCF",),
    "ocf_receivables_cash_effect": (
        "jppfs_cor:DecreaseIncreaseInNotesAndAccountsReceivableTradeOpeCF",
    ),
    "ocf_inventories_cash_effect": ("jppfs_cor:DecreaseIncreaseInInventoriesOpeCF",),
    "ocf_payables_cash_effect": ("jppfs_cor:IncreaseDecreaseInNotesAndAccountsPayableTradeOpeCF",),
    "ocf_contract_liabilities_cash_effect": (
        "jppfs_cor:IncreaseDecreaseInContractLiabilitiesOpeCF",
    ),
    "ocf_advances_received_cash_effect": ("jppfs_cor:IncreaseDecreaseInAdvancesReceivedOpeCF",),
    "ocf_other_payables_cash_effect": ("jppfs_cor:IncreaseDecreaseInAccountsPayableOtherOpeCF",),
}


# A reported combined operating-cash-flow line is an alternative detail, not a
# core statement/scope anchor or an amount to add to the narrower concept.
_COMBINED_RECEIVABLES_TAG = (
    "jppfs_cor:DecreaseIncreaseInAccountsReceivableTradeAndContractAssetsOpeCF"
)
# Separate reported details, not aliases or economic addends to other obligations.
_JGAAP_REPORTED_CASH_DETAIL_TAGS = {
    "ocf_unearned_revenue_cash_effect": "jppfs_cor:IncreaseDecreaseInUnearnedRevenueOpeCF",
    "ocf_construction_advances_cash_effect": (
        "jppfs_cor:IncreaseDecreaseInAdvancesReceivedOnUncompletedConstructionContractsOpeCFCNS"
    ),
}


_JGAAP_WORKING_CAPITAL_FIELDS = (
    "ocf_receivables_cash_effect",
    "ocf_inventories_cash_effect",
    "ocf_payables_cash_effect",
    "ocf_contract_liabilities_cash_effect",
    "ocf_advances_received_cash_effect",
    "ocf_other_payables_cash_effect",
)


def reported_jgaap_working_capital_concepts() -> tuple[str, ...]:
    """Exact Japanese reported operating-CF lines for period comparisons."""
    return (
        *(tag for field in _JGAAP_WORKING_CAPITAL_FIELDS for tag in _TAGS[field]),
        _COMBINED_RECEIVABLES_TAG,
        *_JGAAP_REPORTED_CASH_DETAIL_TAGS.values(),
        # Timing evidence only; never fold a general provision line into bonus provision.
        "jppfs_cor:IncreaseDecreaseInProvisionForBonusesOpeCF",
        # Customer/agency deposits can reverse; the signed reported line is no surplus cash.
        "jppfs_cor:IncreaseDecreaseInDepositsReceivedOpeCF",
        # Tax-account movements in operating CF, not actual tax payments or refunds.
        "jppfs_cor:DecreaseIncreaseInConsumptionTaxesRefundReceivableOpeCF",
        "jppfs_cor:IncreaseDecreaseInAccruedConsumptionTaxesOpeCF",
    )


def read_csv_zip_rows(content: bytes) -> list[dict[str, str]]:
    try:
        archive = zipfile.ZipFile(io.BytesIO(content))
    except zipfile.BadZipFile as exc:
        raise EDINETProviderError("zip_invalid") from exc
    with archive:
        rows: list[dict[str, str]] = []
        for member in archive.infolist():
            if not member.filename.lower().endswith(".csv"):
                continue
            try:
                raw = archive.read(member)
            except (EOFError, OSError, zipfile.BadZipFile, zlib.error) as exc:
                raise EDINETProviderError("zip_invalid") from exc
            text = _decode_csv(raw)
            try:
                reader = csv.DictReader(io.StringIO(text), delimiter="\t")
                headers = ["".join(name.split()) for name in (reader.fieldnames or [])]
                required = {"要素ID", "コンテキストID", "ユニットID", "値"}
                if len(headers) != len(set(headers)) or not required.issubset(headers):
                    raise EDINETProviderError(
                        "csv_parse_failed: missing or duplicate native headers"
                    )
                reader.fieldnames = headers
                rows.extend(dict(row) for row in reader if row)
            except csv.Error as exc:
                # The native parser can reject either its header or a later value.
                # Keep the whole filing in the existing provider-failure boundary.
                raise EDINETProviderError("csv_parse_failed") from exc
    return rows


def _decode_csv(content: bytes) -> str:
    try:
        return content.decode("utf-16-le").lstrip("\ufeff")
    except UnicodeDecodeError as exc:
        raise EDINETProviderError("csv_parse_failed") from exc


# These details must not establish or change the scope of the existing metrics.
_FINANCING_CASH_TAGS = {
    "financing_lease_repayments_cash_effect": (
        "jppfs_cor:RepaymentsOfLeaseObligationsFinCF",
        "jppfs_cor:RepaymentsOfFinanceLeaseObligationsFinCF",
    ),
    "financing_noncontrolling_dividends_cash_effect": (
        "jppfs_cor:DividendsPaidToNonControllingInterestsFinCF",
    ),
}
_IFRS_FINANCING_CASH_TAGS = {
    "financing_lease_repayments_cash_effect": "jpigp_cor:RepaymentsOfLeaseObligationsFinCFIFRS",
    "financing_noncontrolling_dividends_cash_effect": (
        "jpigp_cor:DividendsPaidToNonControllingInterestsFinCFIFRS"
    ),
}
_IFRS_INTERIM_CASH_TAGS = {
    "ocf_contract_liabilities_cash_effect": (
        "jpigp_cor:IncreaseDecreaseInContractLiabilitiesOpeCFIFRS"
    ),
    **_IFRS_FINANCING_CASH_TAGS,
}


def reported_financing_cash_concepts(
    accounting_standard: str, *, annual: bool, basis: str
) -> tuple[str, ...]:
    """Qualified reported lines for research; do not combine lease alternatives."""
    if basis not in {"consolidated", "non_consolidated"}:
        return ()
    if accounting_standard == "Japan GAAP":
        return (
            *(
                tag
                for name, tags in _FINANCING_CASH_TAGS.items()
                if basis == "consolidated" or name == "financing_lease_repayments_cash_effect"
                for tag in tags
            ),
            "jppfs_cor:PurchaseOfTreasuryStockFinCF",
            "jppfs_cor:ProceedsFromDisposalOfTreasuryStockFinCF",
            "jppfs_cor:ProceedsFromSalesOfTreasuryStockFinCF",
            "jppfs_cor:ProceedsFromIssuanceOfCommonStockFinCF",
            "jppfs_cor:CashDividendsPaidFinCF",
        )
    if accounting_standard == "IFRS" and (not annual or basis == "consolidated"):
        return (
            *(
                tag
                for name, tag in _IFRS_FINANCING_CASH_TAGS.items()
                if basis == "consolidated" or name == "financing_lease_repayments_cash_effect"
            ),
            "jpigp_cor:DividendsPaidFinCFIFRS",
            "jpigp_cor:ProceedsFromIssuanceOfSharesFinCFIFRS",
            *(
                ("jpigp_cor:CapitalContributionFromNonControllingInterestsFinCFIFRS",)
                if basis == "consolidated"
                else ()
            ),
        )
    return ()


def _financing_cash_flow_details(
    rows: Sequence[Mapping[str, str]], doc_type_code: str, basis: str | None
) -> dict[str, float | None]:
    if basis is None or doc_type_code not in {"120", "130", "160", "170"}:
        return {}
    context = "CurrentYearDuration" if doc_type_code in {"120", "130"} else "InterimDuration"
    if basis == "non_consolidated":
        context += "_NonConsolidatedMember"
    selected = [row for row in rows if _row_context(row) == context]
    # Reported financing cash effects, not debt balances, NCI earnings, or new FCF.
    return {
        name: _single_metric(selected, tags)
        for name, tags in _FINANCING_CASH_TAGS.items()
        if basis == "consolidated" or name == "financing_lease_repayments_cash_effect"
    }


def _ifrs_cash_details(
    native_rows: Sequence[Mapping[str, str]],
    core_rows: Sequence[Mapping[str, str]],
    *,
    annual: bool,
    standalone: bool,
) -> dict[str, float | None]:
    duration, instant = (
        ("CurrentYearDuration", "CurrentYearInstant")
        if annual
        else ("InterimDuration", "InterimInstant")
    )
    suffix = "_NonConsolidatedMember" if standalone else ""

    def core_amount(context: str, metric: str) -> float | None:
        value = _single_metric(
            [row for row in core_rows if _row_context(row) == context + suffix], _TAGS[metric]
        )
        return value if value is not None and isfinite(value) else None

    has_ocf = core_amount(duration, "ocf") is not None
    if not has_ocf and core_amount(instant, "total_assets") is None:
        return {}
    current = [row for row in native_rows if _row_context(row) == duration + suffix]
    tags = _IFRS_FINANCING_CASH_TAGS if annual else _IFRS_INTERIM_CASH_TAGS
    amounts = _metric_values(current, tuple(tags.values()))
    result = {}
    for name, tag in tags.items():
        if not has_ocf and name == "ocf_contract_liabilities_cash_effect":
            continue
        if standalone and name == "financing_noncontrolling_dividends_cash_effect":
            continue
        value = amounts.get(tag)
        result[name] = value if value is not None and isfinite(value) else None
    if has_ocf and not annual and not standalone:
        # Only the IFRS core has resolved the inventory alias without domestic reference figures.
        inventory = "ocf_inventories_cash_effect"
        result[inventory] = core_amount(duration, inventory)
    return result


def _flow_period_quality(
    doc_type_code: str,
    period_start: date | None,
    period_end: date | None,
    submit_datetime: str | None,
) -> TTMQuality:
    # A short fiscal year is still an annual filing, not a twelve-month flow.
    # Interim document metadata can describe the full fiscal year, so it never
    # upgrades an InterimDuration fact to exact TTM.
    if doc_type_code not in {"120", "130"} or period_start is None or period_end is None:
        return TTMQuality.APPROXIMATED
    if period_end <= period_start or period_end.year <= 1:
        return TTMQuality.APPROXIMATED
    if submit_datetime is not None:
        try:
            submitted = datetime.fromisoformat(submit_datetime)
        except ValueError:
            return TTMQuality.APPROXIMATED
        # EDINET's native timezone-free submission time is JST. Offset-bearing
        # values are compared on that same calendar date, not their written date.
        submitted_on = (
            submitted.date() if submitted.tzinfo is None else submitted.astimezone(JST).date()
        )
        if period_end > submitted_on:
            return TTMQuality.APPROXIMATED
    annual_start = add_months_clamped(period_end, -12) + timedelta(days=1)
    return TTMQuality.EXACT if period_start == annual_start else TTMQuality.APPROXIMATED


_DeclaredAccountingStandard = Literal["IFRS", "Japan GAAP"]
_ConsolidationDEIStatus = Literal["true", "false", "missing", "conflict", "invalid"]
_CONSOLIDATION_DEI_ELEMENT = "jpdei_cor:WhetherConsolidatedFinancialStatementsArePreparedDEI"


def _consolidation_dei_status(rows: Sequence[Mapping[str, str]]) -> _ConsolidationDEIStatus:
    facts = [
        row
        for row in rows
        if _row_element(row) == _CONSOLIDATION_DEI_ELEMENT
        and _row_context(row) == "FilingDateInstant"
    ]
    if not facts:
        return "missing"
    if any(
        row.get("ユニットID") != "－" or row.get("値") not in {"true", "false"} for row in facts
    ):
        return "invalid"
    values = {row["値"] for row in facts}
    return "conflict" if len(values) > 1 else "true" if "true" in values else "false"


def _select_statement_rows(
    rows: Sequence[Mapping[str, str]],
    doc_type_code: str,
    consolidation_dei: _ConsolidationDEIStatus,
    *,
    accounting_standard: _DeclaredAccountingStandard | None,
) -> tuple[list[Mapping[str, str]], str | None]:
    # Financial-statement contexts, not arbitrary current-looking IDs. Quarterly
    # flow values use YTD, not the standalone quarter. Extra dimensions are not
    # company totals; prior periods never fill missing current facts.
    if doc_type_code in {"120", "130"}:
        contexts = {"CurrentYearInstant", "CurrentYearDuration"}
    elif doc_type_code in {"160", "170"}:
        contexts = {"InterimInstant", "InterimDuration"}
    elif doc_type_code in {"140", "150"}:
        contexts = {"CurrentQuarterInstant", "CurrentYTDDuration"}
    else:
        raise EDINETProviderError(f"unsupported financial statement type: {doc_type_code}")
    tags = tuple(tag for group in _TAGS.values() for tag in group)
    if accounting_standard == "IFRS":
        tags += _IFRS_BORROWINGS_COMPONENTS
    financial = [row for row in rows if _element_matches(_row_element(row), tags)]
    # Unqualified contexts can occur outside the individual financial statements.
    # A malformed or conflicting declaration cannot establish either scope.
    if consolidation_dei in {"true", "missing"}:
        consolidated = [row for row in financial if _row_context(row) in contexts]
        if consolidated:
            return consolidated, "consolidated"
    if consolidation_dei not in {"false", "missing"}:
        return [], None
    individual_contexts = {f"{context}_NonConsolidatedMember" for context in contexts}
    individual = [row for row in financial if _row_context(row) in individual_contexts]
    return individual, "non_consolidated" if individual else None


def _accounting_standard_rows(
    rows: Sequence[Mapping[str, str]],
) -> tuple[Sequence[Mapping[str, str]], _DeclaredAccountingStandard | None, str | None]:
    """A filing may show IFRS and Japanese GAAP in the very same context.

    Select the filing's declared standard before choosing consolidated/individual
    contexts. Otherwise identical metric aliases falsely conflict, or amounts
    from different accounting standards get combined into one balance/flow.
    """
    facts = [
        row
        for row in rows
        if _row_element(row) == "jpdei_cor:AccountingStandardsDEI"
        and _row_context(row) == "FilingDateInstant"
    ]
    if not facts:
        return rows, None, None
    if any(row.get("ユニットID") != "－" or not row.get("値") for row in facts):
        return [], None, "accounting_standard_dei_invalid"
    standards = {row["値"] for row in facts}
    if len(standards) != 1:
        return [], None, "accounting_standard_dei_conflict"
    standard = next(iter(standards))
    if standard == "IFRS":
        return [row for row in rows if _row_element(row) in _IFRS_ELEMENTS], "IFRS", None
    if standard == "Japan GAAP":
        selected = [row for row in rows if not _row_element(row).startswith("jpigp_cor:")]
        return selected, "Japan GAAP", None
    return [], None, "accounting_standard_dei_unsupported"


def _metric_observations(
    rows: Sequence[Mapping[str, str]], tags: tuple[str, ...]
) -> dict[str, set[float | None]]:
    grouped: dict[str, set[float | None]] = {}
    for row in rows:
        name = _metric_element(_row_element(row))
        if name not in tags:
            continue
        values = grouped.setdefault(name, set())
        if row.get("ユニットID") == "JPY":
            values.add(_csv_value(row.get("値")))
    return grouped


def _metric_values(
    rows: Sequence[Mapping[str, str]], tags: tuple[str, ...]
) -> dict[str, float | None]:
    return {
        name: next(iter(values)) if len(values) == 1 else None
        for name, values in _metric_observations(rows, tags).items()
    }


def _single_metric(rows: Sequence[Mapping[str, str]], tags: tuple[str, ...]) -> float | None:
    values = _metric_values(rows, tags)
    # Alias preference is explicit, not dependent on CSV row order. A present
    # but unusable preferred concept is not silently replaced with another one.
    return next((values[tag] for tag in tags if tag in values), None)


def _sum_metric(rows: Sequence[Mapping[str, str]], tags: tuple[str, ...]) -> float | None:
    values = _metric_values(rows, tags)
    if not values or any(value is None for value in values.values()):
        return None
    return sum(value for value in values.values() if value is not None)


def reported_dei_value(rows: Sequence[Mapping[str, str]], name: str) -> str | None:
    """Read a unique reported type-5 DEI value, not the list's fiscal metadata."""
    found = [
        row
        for row in rows
        if _row_element(row) == "jpdei_cor:" + name + "DEI"
        and _row_context(row) == "FilingDateInstant"
    ]
    if any(row.get("ユニットID") != "－" or not row.get("値") for row in found):
        return None
    values = {row["値"] for row in found}
    return next(iter(values)) if len(values) == 1 else None


def _reported_balance_date(
    native_rows: Sequence[Mapping[str, str]],
    rows: Sequence[Mapping[str, str]],
    *,
    ticker: str,
    hy_amendment_parent: tuple[str, str] | None,
    doc_type: str,
    basis: str | None,
    period_start: date | None,
    period_end: date | None,
    submitted: str | None,
    cash: float | None,
    debt: float | None,
    securities: float | None,
) -> date | None:
    # Only the retained known balances are dated. A date cannot prove a missing
    # amount or repair the numeric parser's existing selection across contexts.
    if (
        basis not in {"consolidated", "non_consolidated"}
        or period_start is None
        or period_end is None
        or submitted is None
        or all(value is None for value in (cash, debt, securities))
    ):
        return None
    annual = doc_type in {"120", "130"}
    context = (
        "CurrentYearInstant"
        if annual
        else "InterimInstant"
        if doc_type in {"160", "170"}
        else "CurrentQuarterInstant"
    )
    if basis == "non_consolidated":
        context += "_NonConsolidatedMember"
    try:
        raw_date = reported_dei_value(native_rows, "CurrentPeriodEndDate")
        measured = date.fromisoformat(raw_date or "")
    except ValueError:
        return None
    if (
        raw_date != measured.isoformat()
        or reported_dei_value(native_rows, "CurrentFiscalYearStartDate") != period_start.isoformat()
        or not balance_date_matches_filing(measured, doc_type, period_start, period_end, submitted)
    ):
        return None
    fiscal_end_raw = reported_dei_value(native_rows, "CurrentFiscalYearEndDate")
    if fiscal_end_raw == period_end.isoformat():
        # Existing list representation: the selected endpoint is the fiscal-year end.
        if not annual and measured == period_end:
            return None
    else:
        # Some HY list records instead name the actual current endpoint.
        # The original proves it directly; a correction must additionally match
        # the source-qualified original HY parent and issuer from the fixed list.
        try:
            fiscal_end = date.fromisoformat(fiscal_end_raw or "")
        except ValueError:
            return None
        flags = tuple(
            reported_dei_value(native_rows, flag)
            for flag in ("AmendmentFlag", "ReportAmendmentFlag", "XBRLAmendmentFlag")
        )
        original_hy = doc_type == "160" and flags == ("false", "false", "false")
        corrected_hy = (
            doc_type == "170"
            and hy_amendment_parent is not None
            and flags in {("true", "true", "false"), ("true", "false", "true")}
            and reported_dei_value(native_rows, "IdentificationOfDocumentSubjectToAmendment")
            == hy_amendment_parent[0]
            and reported_dei_value(native_rows, "EDINETCode") == hy_amendment_parent[1]
        )
        if (
            not (original_hy or corrected_hy)
            or measured != period_end
            or fiscal_end_raw != fiscal_end.isoformat()
            or fiscal_end <= measured
            or reported_dei_value(native_rows, "TypeOfCurrentPeriod") != "HY"
            or reported_dei_value(native_rows, "SecurityCode") != ticker + "0"
            or not reported_dei_value(native_rows, "EDINETCode")
            or reported_dei_value(native_rows, "AccountingStandards") not in {"IFRS", "Japan GAAP"}
            or reported_dei_value(native_rows, "WhetherConsolidatedFinancialStatementsArePrepared")
            != ("true" if basis == "consolidated" else "false")
        ):
            return None

    def at_instant(fact: Mapping[str, str]) -> bool:
        return (
            _row_context(fact) == context
            and fact.get("ユニットID") == "JPY"
            and fact.get("期間・時点", "時点") in {"", "時点"}
        )

    for amount, tags in ((cash, _TAGS["cash"]), (securities, _TAGS["investment_securities"])):
        if amount is None:
            continue
        values = _metric_values(rows, tags)
        chosen = next(tag for tag in tags if tag in values)
        if any(not at_instant(row) for row in rows if _metric_element(_row_element(row)) == chosen):
            return None
    if debt is not None:
        debt_tags = _TAGS["debt_components"] + _IFRS_DEBT_COMPONENTS + _IFRS_BORROWINGS_COMPONENTS
        # The ordinary Japanese debt sum uses selected rows (not just instants).
        # Retain its numeric result, but never claim a date for mixed contexts.
        if any(
            not at_instant(row) for row in rows if _element_matches(_row_element(row), debt_tags)
        ):
            return None
    return measured


def _unresolved_additional_debt_balances(
    statement_rows: Sequence[Mapping[str, str]],
    *,
    selected_contexts: set[str],
    ticker: str,
    basis: str | None,
) -> tuple[str, ...]:
    possible = [
        row
        for row in statement_rows
        if _row_context(row) in selected_contexts
        and (
            _row_element(row) == _STANDARD_INSTALLMENT_BALANCE
            or _row_element(row).partition(":")[2] in _ISSUER_LEASE_BALANCE_NAMES
            or _row_element(row).partition(":")[2] in _ISSUER_INSTALLMENT_BALANCE_NAMES.values()
        )
    ]
    if not possible:
        return ()
    issuer = reported_dei_value(statement_rows, "EDINETCode")
    if (
        not issuer
        or basis not in {"consolidated", "non_consolidated"}
        or reported_dei_value(statement_rows, "SecurityCode") != ticker + "0"
        or reported_dei_value(statement_rows, "WhetherConsolidatedFinancialStatementsArePrepared")
        != ("true" if basis == "consolidated" else "false")
    ):
        return ()
    # A missing or invalid amount cannot prove the additional reported balance
    # is zero. Even equal standard/custom amounts need not be the same concept.
    reasons: set[str] = set()
    for row in possible:
        if row.get("ユニットID") == "JPY" and _csv_value(row.get("値")) == 0:
            continue
        concept = _row_element(row)
        if concept == _STANDARD_INSTALLMENT_BALANCE:
            reasons.add(_INSTALLMENT_BALANCE_UNCERTAINTY)
        elif issuer_code_in_report_qname(concept) == issuer:
            local = concept.partition(":")[2]
            if local in _ISSUER_LEASE_BALANCE_NAMES:
                reasons.add("unresolved_issuer_lease_balance")
            elif local == _ISSUER_INSTALLMENT_BALANCE_NAMES.get(issuer):
                reasons.add(_INSTALLMENT_BALANCE_UNCERTAINTY)
    return tuple(sorted(reasons))


def _debt_metric(
    rows: Sequence[Mapping[str, str]],
    *,
    statement_rows: Sequence[Mapping[str, str]],
    accounting_standard: _DeclaredAccountingStandard | None,
    ticker: str,
    basis: str | None,
) -> tuple[float | None, tuple[str, ...]]:
    balances = [
        row
        for row in rows
        if _row_context(row).removesuffix("_NonConsolidatedMember").endswith("Instant")
    ]
    values = _metric_values(balances, _IFRS_DEBT_COMPONENTS + _IFRS_BORROWINGS_COMPONENTS)
    if values:
        aggregate = [values.get(tag) for tag in _IFRS_DEBT_COMPONENTS]
        if all(value is not None for value in aggregate):
            # 完全な標準4科目。借入金の内訳を社債及び借入金へ加算しない。
            return sum(value for value in aggregate if value is not None), ()
        if accounting_standard != "IFRS":
            return None, ()
        # IFRSの標準借入金科目が両満期で確認できれば、報告された債務の下限。
        # aggregateが存在するならその額が根拠であり、未解決のaggregateを内訳で修復しない。
        borrowings = [
            values.get(aggregate_tag) if aggregate_tag in values else values.get(borrowings_tag)
            for aggregate_tag, borrowings_tag in zip(
                _IFRS_AGGREGATE_BORROWINGS, _IFRS_BORROWINGS_COMPONENTS, strict=True
            )
        ]
        if any(
            value is None or not isfinite(value) or value < 0 for value in borrowings
        ) or not any(value is not None and value > 0 for value in borrowings):
            return None, ()
        # leaseがその他金融負債等に含まれる場合は額が未確認。明示された同一範囲の額だけ加える。
        leases = [
            value
            for tag in _IFRS_LEASE_COMPONENTS
            if (value := values.get(tag)) is not None and isfinite(value) and value >= 0
        ]
        lower_bound = sum(value for value in borrowings if value is not None) + sum(leases)
        return (lower_bound, (REPORTED_DEBT_LOWER_BOUND,)) if isfinite(lower_bound) else (None, ())
    unsupported = _metric_values(balances, _TAGS["unsupported_debt_components"])
    failures = tuple(
        f"unsupported_debt_component:{tag}"
        for tag, value in sorted(unsupported.items())
        if value is None or value != 0
    )
    if failures:
        # Ignoring a known nonzero/unresolved balance would turn a supported
        # subtotal into complete debt and an exact cash-minus-debt result.
        return None, failures
    # The mixed account cannot establish a statement scope or accounting basis.
    selected_contexts = {_row_context(row) for row in balances}
    mixed_facts = [
        row
        for row in statement_rows
        if _row_element(row) == _GAS_MIXED_CURRENT_LIABILITY
        and _row_context(row) in selected_contexts
    ]
    if mixed_facts and (
        any(row.get("ユニットID") != "JPY" for row in mixed_facts)
        or _single_metric(mixed_facts, (_GAS_MIXED_CURRENT_LIABILITY,)) != 0
    ):
        # The current portion may include non-interest-bearing liabilities; never add
        # the combined amount to individually identified debt, even when documented.
        mixed_failure = (f"mixed_debt_component:{_GAS_MIXED_CURRENT_LIABILITY}",)
        debt_tags = _TAGS["debt_components"]
        facts = [row for row in balances if _row_element(row) in debt_tags]
        if any(row.get("ユニットID") != "JPY" for row in facts):
            return None, mixed_failure
        reported = _metric_values(facts, debt_tags)
        # Explicit nil is not zero, but does not negate other disjoint confirmed balances.
        if any(
            reported[_row_element(row)] is None and (row.get("値") or "").strip() != "－"
            for row in facts
        ):
            return None, mixed_failure
        amounts = [amount for amount in reported.values() if amount is not None]
        if any(not isfinite(amount) or amount < 0 for amount in amounts):
            return None, mixed_failure
        lower_bound = sum(amounts)
        if not isfinite(lower_bound) or lower_bound <= 0:
            return None, mixed_failure
        return lower_bound, (*mixed_failure, REPORTED_DEBT_LOWER_BOUND)
    reported_debt = _sum_metric(rows, _TAGS["debt_components"])
    if reported_debt is not None:
        uncertainties = (
            _unresolved_additional_debt_balances(
                statement_rows,
                selected_contexts=selected_contexts,
                ticker=ticker,
                basis=basis,
            )
            if accounting_standard == "Japan GAAP"
            else ()
        )
        if uncertainties:
            # Only withdraw the assertion of complete debt. Never add an
            # uninterpreted issuer extension or the gross installment amount.
            debt_tags = _TAGS["debt_components"]
            facts = [row for row in rows if _row_element(row) in debt_tags]
            known_amounts = _metric_values(facts, debt_tags).values()
            if (
                not isfinite(reported_debt)
                or reported_debt <= 0
                or any(
                    row.get("ユニットID") != "JPY"
                    or _row_context(row) not in selected_contexts
                    or row.get("期間・時点", "時点") not in {"", "時点"}
                    for row in facts
                )
                or any(
                    amount is None or not isfinite(amount) or amount < 0 for amount in known_amounts
                )
            ):
                return None, uncertainties
            return reported_debt, (*uncertainties, REPORTED_DEBT_LOWER_BOUND)
        return reported_debt, ()
    if accounting_standard != "Japan GAAP":
        return None, ()

    # EDINET's full-width bar is nil, not a numeric zero. Disjoint reported
    # balances can still establish a lower bound in the source-backed cases
    # below: bank lines, noncurrent bond with a positive current bond, or
    # only current bond nil with all three bank balances explicitly reported.
    # An empty, foreign or conflicting amount cannot establish this lower bound.
    debt_tags = _TAGS["debt_components"]
    facts = [row for row in balances if _row_element(row) in debt_tags]
    if any(row.get("ユニットID") != "JPY" for row in facts):
        return None, ()
    reported = _metric_values(facts, debt_tags)
    missing = {tag for tag, amount in reported.items() if amount is None}
    noncurrent_bond_nil = (
        missing == {"jppfs_cor:BondsPayable"}
        and (reported.get("jppfs_cor:CurrentPortionOfBonds") or 0) > 0
    )
    current_bond_nil = missing == {"jppfs_cor:CurrentPortionOfBonds"} and all(
        reported.get(tag) is not None for tag in _JP_BANK_LOAN_COMPONENTS
    )
    if (
        not missing
        or (
            not missing.issubset(_JP_BANK_LOAN_COMPONENTS)
            and not noncurrent_bond_nil
            and not current_bond_nil
        )
        or any(
            (row.get("値") or "").strip() != "－" for row in facts if _row_element(row) in missing
        )
        or not any((reported.get(tag) or 0) > 0 for tag in _JP_BANK_LOAN_COMPONENTS)
    ):
        return None, ()
    amounts = [amount for amount in reported.values() if amount is not None]
    if any(not isfinite(amount) or amount < 0 for amount in amounts):
        return None, ()
    lower_bound = sum(amounts)
    return (lower_bound, (REPORTED_DEBT_LOWER_BOUND,)) if isfinite(lower_bound) else (None, ())


def _depreciation_metric(rows: Sequence[Mapping[str, str]]) -> float | None:
    primary, other_amortization, goodwill_tag = _TAGS["depreciation"]
    values = _metric_values(rows, _TAGS["depreciation"])
    # The broader standard line is an alternative, not another addend. A
    # present but unusable ordinary line cannot be repaired by an alias.
    depreciation = values.get(primary)
    if (
        primary not in values
        and other_amortization in values
        and all(
            row.get("ユニットID") == "JPY"
            and _row_context(row).removesuffix("_NonConsolidatedMember").endswith("Duration")
            for row in rows
            if _row_element(row) == other_amortization
        )
    ):
        depreciation = values[other_amortization]
    goodwill = values.get(goodwill_tag, 0.0)
    if goodwill is None:
        goodwill_rows = [row for row in rows if _row_element(row) == goodwill_tag]
        # An explicit dash in the optional current CF line adds no reported
        # amount, just like omission of that line. It is not a measured zero.
        if goodwill_rows and all(
            row.get("ユニットID") == "JPY"
            and _row_context(row).removesuffix("_NonConsolidatedMember").endswith("Duration")
            and (row.get("値") or "").strip() == "－"
            for row in goodwill_rows
        ):
            goodwill = 0.0
    # The alternative includes other amortization; a separately reported
    # nonzero goodwill amount may overlap. Goodwill alone is never D&A.
    if primary not in values and goodwill != 0.0:
        return None
    return depreciation + goodwill if depreciation is not None and goodwill is not None else None


def equipment_cash_paid[Amount: (int, float)](amount: Amount | None) -> Amount | None:
    """A reported acquisition outflow, not a positive reversal or receipt."""
    if amount is None or not -inf < amount <= 0:
        return None
    return abs(amount)


def _capex_metric(rows: Sequence[Mapping[str, str]]) -> float | None:
    totals = _metric_values(rows, _TAGS["capex_total"])
    if totals:
        # A reported but unresolved total is not an absent total. Do not hide
        # conflicting, missing or non-JPY source values behind component sums.
        return equipment_cash_paid(next(iter(totals.values())))
    tangible = equipment_cash_paid(_single_metric(rows, _TAGS["capex_tangible"]))
    intangible = equipment_cash_paid(_single_metric(rows, _TAGS["capex_intangible"]))
    if tangible is None or intangible is None:
        return None
    combined = tangible + intangible
    return combined if isfinite(combined) else None


def _operating_cash_details(
    rows: Sequence[Mapping[str, str]],
    *,
    statement_rows: Sequence[Mapping[str, str]],
    jgaap_current_context: str | None,
) -> dict[str, float | None]:
    details = {field: _single_metric(rows, _TAGS[field]) for field in _JGAAP_WORKING_CAPITAL_FIELDS}
    receivables = "ocf_receivables_cash_effect"
    if jgaap_current_context is not None:
        current = [row for row in statement_rows if _row_context(row) == jgaap_current_context]
        if not _metric_values(rows, _TAGS[receivables]):
            value = _single_metric(current, (_COMBINED_RECEIVABLES_TAG,))
            if value is not None and isfinite(value):
                details[receivables] = value
        # Present separately; prior-period timing and overlapping obligations
        # cannot justify another deduction from the reported total.
        for field, tag in _JGAAP_REPORTED_CASH_DETAIL_TAGS.items():
            value = _single_metric(current, (tag,))
            if value is not None and isfinite(value):
                details[field] = value
    return details


def _capex_details(rows: Sequence[Mapping[str, str]]) -> dict[str, float | None]:
    # A reported component remains useful when another component is unknown.
    # It neither completes total CapEx nor changes the statement's period quality.
    ppe = _single_metric(rows, _TAGS["capex_tangible"])
    intangible = _single_metric(rows, _TAGS["capex_intangible"])
    return {
        "capex_ppe_reported": equipment_cash_paid(ppe),
        "capex_intangible_reported": equipment_cash_paid(intangible),
    }


def _row_element(row: Mapping[str, str]) -> str:
    return row.get("要素ID", "")


def _row_context(row: Mapping[str, str]) -> str:
    return row.get("コンテキストID", "")


def _metric_element(value: str) -> str:
    return _IFRS_ALIASES.get(value, value)


def _element_matches(element: str, tags: tuple[str, ...]) -> bool:
    return _metric_element(element) in tags


def csv_amount_text(raw: str | None) -> str:
    """EDINET CSV 金額の値欄だけで、半角ハイフンは明示ゼロ。単位・表示には適用しない。"""
    value = (raw or "").strip()
    return "0" if value == "-" else value


def _csv_value(raw: str | None) -> float | None:
    return to_float(csv_amount_text(raw))


def exact_jpy_amounts[CashAmount: (int, float)](
    native_rows: Sequence[Mapping[str, str]],
    concepts: tuple[str, ...],
    context: str,
    parse_value: Callable[[str | None], CashAmount | None],
) -> dict[str, CashAmount]:
    """Read one qualified native statement context, rejecting conflicting/non-JPY facts.

    The caller establishes statement scope and the financial concept semantics.
    Each amount is independent: do not infer financial components from other tags.
    """
    values: dict[str, set[CashAmount | None]] = {}
    for row in native_rows:
        concept = _row_element(row)
        if concept not in concepts or _row_context(row) != context:
            continue
        value = parse_value(row.get("値")) if row.get("ユニットID") == "JPY" else None
        values.setdefault(concept, set()).add(value)
    result: dict[str, CashAmount] = {}
    for concept, observed in values.items():
        if len(observed) == 1 and (amount := next(iter(observed))) is not None:
            result[concept] = amount
    return result


def _annual_fiscal_period_matches(
    rows: Sequence[Mapping[str, str]], period_start: date, period_end: date
) -> bool:
    return all(
        reported_dei_value(rows, name) == value
        for name, value in (
            ("CurrentFiscalYearStartDate", period_start.isoformat()),
            ("CurrentFiscalYearEndDate", period_end.isoformat()),
            ("CurrentPeriodEndDate", period_end.isoformat()),
        )
    )


def _positive_integer_yen(raw: str | None) -> int | None:
    text = csv_amount_text(raw)
    if not 1 <= len(text) <= 16 or not text.isascii() or not text.isdecimal():
        return None
    value = int(text)
    return value if 0 < value <= 2**53 else None


def _annual_completed_service_sales(
    rows: Sequence[Mapping[str, str]],
    *,
    context: str,
    period_start: date,
    period_end: date,
) -> float | None:
    """A standard completed-service line is total sales only with a same-scope total.

    The statutory summary must report the same amount, not a rounded or inferred
    equivalent. The caller already established the annual statement and excludes
    even unresolved existing sales concepts. No general contract subtotal alias.
    """
    if not _annual_fiscal_period_matches(rows, period_start, period_end):
        return None

    completed = "jppfs_cor:ContractsCompletedRevOA"
    summary = "jpcrp_cor:NetSalesSummaryOfBusinessResults"
    values = exact_jpy_amounts(rows, (completed, summary), context, _positive_integer_yen)
    amount = values.get(completed)
    return float(amount) if amount is not None and amount == values.get(summary) else None


def _annual_reported_operating_revenue(
    rows: Sequence[Mapping[str, str]],
    *,
    ticker: str,
    context: str,
    period_start: date,
    period_end: date,
    selected_sales: float,
) -> float | None:
    """Use a proved reported operating-revenue total, not a constructed sum.

    Some Japanese annual statements explicitly report NetSales as only one
    operating-revenue component. The same-statement total and statutory
    summary must agree exactly. A separately reported secondary revenue
    distinguishes this case from an unrelated/overlapping sales alias.
    """
    if not 0 < selected_sales <= 2**53:
        return None
    sales = "jppfs_cor:NetSales"
    total = "jppfs_cor:OperatingRevenue1"
    summary = "jpcrp_cor:OperatingRevenue1SummaryOfBusinessResults"
    secondary = ("jppfs_cor:OtherOperatingRevenue1RevOA", "jppfs_cor:OperatingRevenue2")
    concepts = (sales, total, summary, *secondary)
    # Normal filings without this specific total need no extra DEI scans.
    present = {
        element
        for row in rows
        if _row_context(row) == context and (element := _row_element(row)) in concepts
    }
    secondary_present = present.intersection(secondary)
    if (
        not {sales, total, summary} <= present
        or len(secondary_present) != 1
        or reported_dei_value(rows, "SecurityCode") != ticker + "0"
        or reported_dei_value(rows, "TypeOfCurrentPeriod") != "FY"
        or not _annual_fiscal_period_matches(rows, period_start, period_end)
    ):
        return None
    values = exact_jpy_amounts(rows, concepts, context, _positive_integer_yen)
    direct_sales, direct_total = values.get(sales), values.get(total)
    other = values.get(next(iter(secondary_present)))
    if (
        direct_sales is None
        or direct_sales != selected_sales
        or direct_total is None
        or direct_total <= direct_sales
        or values.get(summary) != direct_total
        or other is None
    ):
        return None
    # Totals can be reported at independently rounded precision. Neither the
    # visible components nor a tolerance-based equivalence derive this amount.
    return float(direct_total)


def _reported_cash_flow_evidence(
    native_rows: Sequence[Mapping[str, str]],
    selected_rows: Sequence[Mapping[str, str]],
    *,
    accounting_standard: _DeclaredAccountingStandard | None,
    basis: str | None,
    doc_type_code: str,
) -> tuple[EdinetReportedCashFact, ...] | None:
    # A cash detail is not an independent statement or scope anchor. Require a
    # genuine current CFO from the already selected accounting standard and basis.
    context = reported_cash_context(doc_type_code, basis)
    if accounting_standard is None or context is None:
        return None
    current = [row for row in selected_rows if _row_context(row) == context]
    ocf = _single_metric(current, _TAGS["ocf"])
    if ocf is None or not isfinite(ocf):
        return None

    # Use native, exact qualified concepts, not normalized metric aliases. Equal
    # repeated JPY values are one fact; any invalid/conflicting value leaves that
    # concept unresolved, without erasing the other observed lines.
    values = exact_jpy_amounts(
        native_rows, reported_cash_concepts(accounting_standard), context, _csv_value
    )
    return canonical_cash_evidence(
        tuple(
            EdinetReportedCashFact(concept, context, value)
            for concept, value in values.items()
            if isfinite(value)
        )
    )


def _reported_cash_currency_contrast(
    rows: Sequence[Mapping[str, str]],
    ticker: str,
    period_start: date | None,
    period_end: date | None,
    submit_datetime: str | None,
) -> EdinetCashCurrencyContrast | None:
    """An exact mixed-unit source, not a general non-JPY statement parser."""
    ocf_main = "jpigp_cor:NetCashProvidedByUsedInOperatingActivitiesIFRS"
    if not any(
        row.get("要素ID") == ocf_main
        and row.get("コンテキストID") == "InterimDuration"
        and row.get("ユニットID") == "USD"
        for row in rows
    ):
        return None

    def dei(name: str) -> str | None:
        return reported_dei_value(rows, name)

    if (
        dei("SecurityCode") != ticker + "0"
        or not dei("EDINETCode")
        or dei("AccountingStandards") != "IFRS"
        or dei("WhetherConsolidatedFinancialStatementsArePrepared") != "true"
        or dei("TypeOfCurrentPeriod") != "HY"
        or any(
            dei(flag) != "false"
            for flag in ("AmendmentFlag", "ReportAmendmentFlag", "XBRLAmendmentFlag")
        )
        or not period_start
        or not period_end
        or dei("CurrentFiscalYearStartDate") != period_start.isoformat()
        or dei("CurrentFiscalYearEndDate") != period_end.isoformat()
    ):
        return None

    def dei_date(name: str) -> date | None:
        raw = dei(name)
        try:
            value = date.fromisoformat(raw or "")
        except ValueError:
            return None
        return value if value.isoformat() == raw else None

    interim = dei_date("CurrentPeriodEndDate")
    prior_start = dei_date("PreviousFiscalYearStartDate")
    prior_end = dei_date("PreviousFiscalYearEndDate")
    if (
        interim is None
        or prior_start is None
        or prior_end is None
        or not prior_start < prior_end == period_start - timedelta(days=1)
        or interim >= period_end
        or not balance_date_matches_filing(
            interim, "160", period_start, period_end, submit_datetime
        )
    ):
        return None

    # Only explicit literal cell amounts, not a magnitude-based currency inference.
    def exact(concept: str, context: str, units: tuple[str, ...]) -> dict[str, int] | None:
        found: dict[str, int] = {}
        for row in rows:
            if row.get("要素ID") != concept or row.get("コンテキストID") != context:
                continue
            unit, raw = row.get("ユニットID"), row.get("値")
            if (
                not unit
                or unit not in units
                or not raw
                or not raw.isascii()
                or len(raw) > 17
                or not (raw[1:] if raw[0] in "+-" else raw).isdigit()
            ):
                return None
            amount = int(raw)
            if abs(amount) > 2**53 or (unit in found and found[unit] != amount):
                return None
            found[unit] = amount
        return found if set(found) == set(units) else None

    cash_main = "jpigp_cor:CashAndCashEquivalentsIFRS"
    ocf_summary = "jpcrp_cor:CashFlowsFromUsedInOperatingActivitiesIFRSSummaryOfBusinessResults"
    cash_summary = "jpcrp_cor:CashAndCashEquivalentsIFRSSummaryOfBusinessResults"
    main_ocf = exact(ocf_main, "InterimDuration", ("USD",))
    main_cash = exact(cash_main, "InterimInstant", ("USD",))
    main_prior_cash = exact(cash_main, "Prior1YearInstant", ("USD",))
    interim_ocf = exact(ocf_summary, "InterimDuration", ("USD", "JPY"))
    interim_cash = exact(cash_summary, "InterimInstant", ("USD", "JPY"))
    prior_ocf = exact(ocf_summary, "Prior1YearDuration", ("USD", "JPY"))
    prior_cash = exact(cash_summary, "Prior1YearInstant", ("USD", "JPY"))
    if (
        main_ocf is None
        or main_cash is None
        or main_prior_cash is None
        or interim_ocf is None
        or interim_cash is None
        or prior_ocf is None
        or prior_cash is None
        or main_ocf["USD"] != interim_ocf["USD"]
        or main_cash["USD"] != interim_cash["USD"]
        or main_prior_cash["USD"] != prior_cash["USD"]
    ):
        return None
    try:
        return EdinetCashCurrencyContrast(
            interim_end=interim,
            prior_fiscal_start=prior_start,
            prior_fiscal_end=prior_end,
            interim_cfo_usd=interim_ocf["USD"],
            interim_cfo_jpy=interim_ocf["JPY"],
            interim_cash_eq_usd=interim_cash["USD"],
            interim_cash_eq_jpy=interim_cash["JPY"],
            prior_fy_cfo_usd=prior_ocf["USD"],
            prior_fy_cfo_jpy=prior_ocf["JPY"],
            prior_fy_cash_eq_usd=prior_cash["USD"],
            prior_fy_cash_eq_jpy=prior_cash["JPY"],
        )
    except ValueError:
        return None
