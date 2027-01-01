"""EDINET開示観測の純粋な型。HTTP取得・保存処理は読み込まない。"""

from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Final, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic.dataclasses import dataclass

from baibai_engine.machine_analysis.observations.financials.edinet_cash_evidence import (
    EdinetReportedCashFact,
    canonical_cash_evidence,
    reported_cash_context,
)
from baibai_engine.machine_analysis.observations.financials.metric_quality import TTMQuality
from baibai_engine.machine_analysis.observations.scalars import JpTicker, ObservedFloat
from baibai_engine.primitives.time import JST

_MODEL_CONFIG = ConfigDict(strict=True, arbitrary_types_allowed=False)
REPORTED_DEBT_LOWER_BOUND = "reported_debt_components_lower_bound"
CASH_MARGIN_SCOPE_UNCONFIRMED: Final = "cash_margin_scope_unconfirmed_discontinued_operations"


def balance_date_matches_filing(
    measured: date,
    document_type: str | None,
    period_start: date | None,
    period_end: date | None,
    submitted: str | None,
) -> bool:
    """Bound a measured instant by the selected filing period and filing clock.

    Half-year filings may identify their current half-year endpoint
    rather than the fiscal-year end; the source parser proves that distinction.
    """
    if (
        document_type not in {"120", "130", "140", "150", "160", "170"}
        or period_start is None
        or period_end is None
        or not submitted
    ):
        return False
    try:
        stamp = datetime.fromisoformat(submitted)
    except ValueError:
        return False
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=JST)
    if not period_start < measured <= min(period_end, stamp.astimezone(JST).date()):
        return False
    return document_type in {"160", "170"} or (measured == period_end) == (
        document_type in {"120", "130"}
    )


@dataclass(frozen=True, slots=True, config=ConfigDict(strict=True, extra="forbid"))
class EdinetOrdinaryShareBasis:
    """Same-year-end ordinary shares with explicit no-treasury annual evidence."""

    issued_shares: Annotated[int, Field(gt=0)]
    reported_filing_date_shares: Annotated[int, Field(gt=0)]
    archive_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    treasury_shares: Annotated[int, Field(ge=0, le=0)]
    source_context: Literal["CurrentYearDuration_NonConsolidatedMember", "FilingDateInstant"]
    method: Literal["annual_note_no_treasury", "annual_major_shareholders_no_treasury"]

    @model_validator(mode="after")
    def _same_reported_counts(self) -> Self:
        if self.issued_shares != self.reported_filing_date_shares:
            raise ValueError("period-end and filing-date reported shares differ")
        if (self.method == "annual_note_no_treasury") != (
            self.source_context == "CurrentYearDuration_NonConsolidatedMember"
        ):
            raise ValueError("ordinary share evidence method and context differ")
        return self


EDINET_POST_PERIOD_ISSUE_ELEMENT = (
    "jpcrp_cor:NotesSignificantEventsAfterReportingPeriod"
    "SemiAnnualConsolidatedFinancialStatementsTextBlock"
)


@dataclass(frozen=True, slots=True, config=ConfigDict(strict=True, extra="forbid"))
class EdinetCompletedPostPeriodIssue:
    """Dated ordinary issued counts and a realized issue, not an exact present net count."""

    period_start: date
    period_end: date
    fiscal_year_end: date
    filed_on: date
    paid_on: date
    period_end_ordinary_shares: Annotated[int, Field(gt=0, le=2**53)]
    filing_date_ordinary_shares: Annotated[int, Field(gt=0, le=2**53)]
    issued_shares_delta: Annotated[int, Field(gt=0, le=2**53)]
    period_end_treasury_shares: Annotated[int, Field(ge=0, le=2**53)] | None
    issue_price_yen: Annotated[int, Field(gt=0, le=2**53)]
    gross_proceeds_yen: Annotated[int, Field(gt=0, le=2**53)]
    archive_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    archive_received_at_utc: datetime
    source_context: Literal["InterimDuration"] = "InterimDuration"
    method: Literal["completed_post_period_ordinary_issue"] = "completed_post_period_ordinary_issue"

    @model_validator(mode="after")
    def _consistent_reported_issue(self) -> Self:
        if (
            not self.period_start <= self.period_end < self.paid_on <= self.filed_on
            or self.period_end >= self.fiscal_year_end
            or self.filing_date_ordinary_shares - self.period_end_ordinary_shares
            != self.issued_shares_delta
            or self.issued_shares_delta * self.issue_price_yen != self.gross_proceeds_yen
            or (
                self.period_end_treasury_shares is not None
                and self.period_end_treasury_shares >= self.period_end_ordinary_shares
            )
            or self.archive_received_at_utc.utcoffset() != timedelta(0)
        ):
            raise ValueError("inconsistent reported post-period ordinary issue")
        return self


EDINET_CB_DISPOSAL_ELEMENT = "jpcrp_cor:OtherInformationOnShareAcquisitionRightsTextBlock"
EDINET_TREASURY_DISPOSAL_ELEMENT = "jpcrp_cor:DisposalsOrHoldingOfAcquiredTreasurySharesTextBlock"


@dataclass(frozen=True, slots=True, config=ConfigDict(strict=True, extra="forbid"))
class EdinetCompletedPostPeriodTreasuryDisposal:
    """Reported CB settlement with delivered treasury shares; not a current treasury pair."""

    period_start: date
    period_end: date
    filed_on: date
    delivered_on: date
    period_end_ordinary_shares: Annotated[int, Field(gt=0, le=2**53)]
    filing_date_ordinary_shares: Annotated[int, Field(gt=0, le=2**53)]
    period_end_treasury_shares: Annotated[int, Field(gt=0, le=2**53)]
    reported_subsequent_treasury_shares: Annotated[int, Field(ge=0, le=2**53)]
    ordinary_shares_delivered: Annotated[int, Field(gt=0, le=2**53)]
    cash_consideration_yen: Annotated[int, Field(gt=0, le=2**53)]
    reported_disposal_amount_yen: Annotated[int, Field(gt=0, le=2**53)]
    treasury_acquisitions_excluded_from: date
    archive_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    archive_received_at_utc: datetime
    source_context: Literal["FilingDateInstant"] = "FilingDateInstant"
    method: Literal["completed_post_period_treasury_disposal"] = (
        "completed_post_period_treasury_disposal"
    )

    @model_validator(mode="after")
    def _consistent_disposal(self) -> Self:
        if (
            not self.period_start <= self.period_end < self.delivered_on <= self.filed_on
            or not self.period_end < self.treasury_acquisitions_excluded_from <= self.filed_on
            or self.period_end_ordinary_shares != self.filing_date_ordinary_shares
            or self.period_end_treasury_shares >= self.period_end_ordinary_shares
            or self.reported_subsequent_treasury_shares >= self.filing_date_ordinary_shares
            or self.period_end_treasury_shares - self.ordinary_shares_delivered
            != self.reported_subsequent_treasury_shares
            or self.archive_received_at_utc.utcoffset() != timedelta(0)
        ):
            raise ValueError("inconsistent reported post-period treasury disposal")
        return self


type EdinetOrdinaryShareEvidence = Annotated[
    EdinetOrdinaryShareBasis
    | EdinetCompletedPostPeriodIssue
    | EdinetCompletedPostPeriodTreasuryDisposal,
    Field(discriminator="method"),
]


@dataclass(frozen=True, slots=True, config=ConfigDict(strict=True, extra="forbid"))
class EdinetCashCurrencyContrast:
    """Literal USD main/JPY convenience reported cash figures; not FX conversions."""

    interim_end: date
    prior_fiscal_start: date
    prior_fiscal_end: date
    interim_cfo_usd: int
    interim_cfo_jpy: int
    interim_cash_eq_usd: int
    interim_cash_eq_jpy: int
    prior_fy_cfo_usd: int
    prior_fy_cfo_jpy: int
    prior_fy_cash_eq_usd: int
    prior_fy_cash_eq_jpy: int

    @model_validator(mode="after")
    def _distinct_reported_amounts(self) -> Self:
        flows = (
            (self.interim_cfo_usd, self.interim_cfo_jpy),
            (self.prior_fy_cfo_usd, self.prior_fy_cfo_jpy),
        )
        balances = (
            (self.interim_cash_eq_usd, self.interim_cash_eq_jpy),
            (self.prior_fy_cash_eq_usd, self.prior_fy_cash_eq_jpy),
        )
        if (
            not self.prior_fiscal_start < self.prior_fiscal_end < self.interim_end
            or any(a == b or a * b <= 0 or max(abs(a), abs(b)) > 2**53 for a, b in flows)
            or any(a == b or min(a, b) <= 0 or max(a, b) > 2**53 for a, b in balances)
        ):
            raise ValueError("EDINET USD and JPY reported currency contrast is ambiguous")
        return self


@dataclass(frozen=True, slots=True, config=_MODEL_CONFIG)
class EdinetMetricRecord:
    ticker: JpTicker
    sales_ttm: ObservedFloat | None = None
    ocf_ttm: ObservedFloat | None = None
    debt: ObservedFloat | None = None
    cash: ObservedFloat | None = None
    investment_securities: ObservedFloat | None = None
    ebitda_ttm: ObservedFloat | None = None
    consolidation_basis: str | None = None
    ttm_quality_ev_ebitda: TTMQuality | None = None
    ttm_quality_p_s: TTMQuality = TTMQuality.UNAVAILABLE
    ttm_quality_pcfr: TTMQuality = TTMQuality.UNAVAILABLE
    operating_profit_ttm: ObservedFloat | None = None
    depreciation_and_amortization_ttm: ObservedFloat | None = None
    capex_ttm: ObservedFloat | None = None
    ocf_receivables_cash_effect: ObservedFloat | None = None
    ocf_inventories_cash_effect: ObservedFloat | None = None
    ocf_payables_cash_effect: ObservedFloat | None = None
    ocf_contract_liabilities_cash_effect: ObservedFloat | None = None
    ocf_advances_received_cash_effect: ObservedFloat | None = None
    ocf_unearned_revenue_cash_effect: ObservedFloat | None = None
    ocf_construction_advances_cash_effect: ObservedFloat | None = None
    ocf_other_payables_cash_effect: ObservedFloat | None = None
    capex_ppe_reported: ObservedFloat | None = None
    capex_intangible_reported: ObservedFloat | None = None
    financing_lease_repayments_cash_effect: ObservedFloat | None = None
    financing_noncontrolling_dividends_cash_effect: ObservedFloat | None = None
    fcf_ttm: ObservedFloat | None = None
    net_cash: ObservedFloat | None = None
    equity: ObservedFloat | None = None
    total_assets: ObservedFloat | None = None
    ttm_quality_fcf: TTMQuality | None = None
    ttm_quality_net_cash: TTMQuality = TTMQuality.UNAVAILABLE
    snapshot_asof: date | None = None
    snapshot_recorded_at_utc: str | None = None
    source_doc_id: str | None = None
    document_type: str | None = None
    source_submit_datetime: str | None = None
    source_period_start: date | None = None
    source_period_end: date | None = None
    capex_source: str | None = None
    failure_reasons: tuple[str, ...] = ()
    reported_ordinary_share_basis: EdinetOrdinaryShareEvidence | None = None
    reported_cash_flow_evidence: tuple[EdinetReportedCashFact, ...] | None = None
    balance_sheet_date: date | None = None
    reported_cash_currency_contrast: EdinetCashCurrencyContrast | None = None

    @field_validator("reported_cash_flow_evidence")
    @classmethod
    def _canonical_cash_evidence(
        cls, value: tuple[EdinetReportedCashFact, ...] | None
    ) -> tuple[EdinetReportedCashFact, ...] | None:
        return canonical_cash_evidence(value) if value is not None else None

    @model_validator(mode="after")
    def _reported_evidence_selected_statement(self) -> Self:
        if self.balance_sheet_date is not None and (
            not self.source_doc_id
            or self.consolidation_basis not in {"consolidated", "non_consolidated"}
            or not balance_date_matches_filing(
                self.balance_sheet_date,
                self.document_type,
                self.source_period_start,
                self.source_period_end,
                self.source_submit_datetime,
            )
            or all(value is None for value in (self.cash, self.debt, self.investment_securities))
        ):
            raise ValueError("EDINET balance date is outside the selected statement")
        currencies = self.reported_cash_currency_contrast
        if currencies is not None and (
            self.document_type != "160"
            or self.consolidation_basis != "consolidated"
            or not self.source_doc_id
            or self.source_period_start is None
            or self.source_period_end is None
            or currencies.interim_end >= self.source_period_end
            or currencies.prior_fiscal_end != self.source_period_start - timedelta(days=1)
            or not balance_date_matches_filing(
                currencies.interim_end,
                self.document_type,
                self.source_period_start,
                self.source_period_end,
                self.source_submit_datetime,
            )
        ):
            raise ValueError("EDINET cash currency contrast is outside the selected statement")
        facts = self.reported_cash_flow_evidence
        if facts is not None and (
            not self.source_doc_id
            or self.ocf_ttm is None
            or facts[0].source_context
            != reported_cash_context(self.document_type, self.consolidation_basis)
        ):
            raise ValueError("EDINET cash evidence is outside the selected statement")
        issue = self.reported_ordinary_share_basis
        if isinstance(
            issue, EdinetCompletedPostPeriodIssue | EdinetCompletedPostPeriodTreasuryDisposal
        ):
            is_issue = isinstance(issue, EdinetCompletedPostPeriodIssue)
            if (
                self.document_type != ("160" if is_issue else "120")
                or self.consolidation_basis != "consolidated"
                or not self.source_doc_id
                or not self.source_submit_datetime
                or self.source_period_start != issue.period_start
                or self.source_period_end
                != (
                    issue.fiscal_year_end
                    if isinstance(issue, EdinetCompletedPostPeriodIssue)
                    else issue.period_end
                )
            ):
                raise ValueError("EDINET capital evidence is outside the selected statement")
            submitted = datetime.fromisoformat(self.source_submit_datetime)
            if submitted.tzinfo is None:
                submitted = submitted.replace(tzinfo=JST)
            if (
                submitted.astimezone(JST).date() != issue.filed_on
                or submitted.astimezone(UTC) > issue.archive_received_at_utc
            ):
                raise ValueError("EDINET capital evidence has inconsistent source clocks")
        return self

    @property
    def debt_is_lower_bound(self) -> bool:
        return REPORTED_DEBT_LOWER_BOUND in self.failure_reasons

    @property
    def reported_debt_lower_bound(self) -> float | None:
        return self.debt if self.debt_is_lower_bound else None

    @field_validator("investment_securities")
    @classmethod
    def _nonnegative_investment_securities(cls, value: float | None) -> float | None:
        if value is not None and value < 0:
            raise ValueError("investment_securities must be nonnegative")
        return value

    @field_validator("failure_reasons", mode="before")
    @classmethod
    def _tuple_failure_reasons(
        cls, value: list[str] | tuple[str, ...] | str | None
    ) -> tuple[str, ...]:
        if isinstance(value, str):
            return (value,)
        return tuple(value or ())


class ReportedOrdinaryShareCounts(BaseModel):
    """A dated report observation, not an independently updated current balance."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    measured_on: date
    issued_shares: int
    treasury_shares: int
    ordinary_shares_ex_treasury: int
    odd_lot_shares_excluded_from_voting: int
    voting_shares: int
    voting_units: int


class EdinetCompletedOrdinaryCapitalReport(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    ticker: str
    edinet_code: str
    doc_id: str
    doc_type: Literal["180"] = "180"
    submitted_at: AwareDatetime
    list_receipt_id: str
    list_day: date
    list_received_at: AwareDatetime
    list_sha256: str
    archive_sha256: str
    archive_received_at: AwareDatetime
    as_of: date
    known_at: AwareDatetime
    completed_on: date

    @property
    def effective_date(self) -> date:
        return self.completed_on

    def after_as_of(self, as_of: date) -> bool:
        return (
            self.completed_on > as_of
            or self.submitted_at.astimezone(JST).date() > as_of
            or self.archive_received_at.astimezone(JST).date() > as_of
            or self.list_received_at.astimezone(JST).date() > as_of
        )


class EdinetCompletedOrdinaryPairReport(EdinetCompletedOrdinaryCapitalReport):
    before_share_register: ReportedOrdinaryShareCounts
    after_reported_allocation: ReportedOrdinaryShareCounts
    issued_share_increase: int
    disposed_treasury_shares: int
    voting_unit_size: int
    read_semantics: Literal["explicit_original_dated_share_pair_not_latest"] = (
        "explicit_original_dated_share_pair_not_latest"
    )


class EdinetCompletedOrdinaryIssueTotalReport(EdinetCompletedOrdinaryCapitalReport):
    """Reported filing-day gross ordinary shares, without treasury evidence."""

    issued_shares: Annotated[int, Field(gt=0)]
    read_semantics: Literal["explicit_original_dated_gross_not_current_net"] = (
        "explicit_original_dated_gross_not_current_net"
    )


type EdinetCompletedOrdinaryReport = (
    EdinetCompletedOrdinaryPairReport | EdinetCompletedOrdinaryIssueTotalReport
)


class EdinetPaidPairCorrectionBarrier(BaseModel):
    """A superseded original is uncertainty, not a completed numeric witness."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    ticker: str
    edinet_code: str
    doc_id: str
    original_submitted_at: AwareDatetime
    original_completed_on: date
    original_list_receipt_id: str
    original_list_received_at: AwareDatetime
    original_list_sha256: str
    original_archive_sha256: str
    original_archive_received_at: AwareDatetime
    correction_doc_id: str
    correction_submitted_at: AwareDatetime
    correction_list_receipt_id: str
    correction_list_received_at: AwareDatetime
    correction_list_sha256: str
    read_semantics: Literal["superseded_original_uncertainty_only"] = (
        "superseded_original_uncertainty_only"
    )

    @property
    def effective_date(self) -> date:
        # The correction's filing day bounds uncertainty; it is not an event date.
        return self.correction_submitted_at.astimezone(JST).date()

    def after_as_of(self, as_of: date) -> bool:
        return (
            self.effective_date > as_of
            or self.original_completed_on > as_of
            or self.original_submitted_at.astimezone(JST).date() > as_of
            or self.original_list_received_at.astimezone(JST).date() > as_of
            or self.original_archive_received_at.astimezone(JST).date() > as_of
            or self.correction_list_received_at.astimezone(JST).date() > as_of
        )
