"""Project accepted SEC operands into independent US financial discovery paths."""

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Context, Decimal, localcontext
from typing import TYPE_CHECKING, Literal
from zoneinfo import ZoneInfo

from baibai_engine.machine_analysis.models.company_financials.reported_comparisons import (
    sec_reported_change,
)
from baibai_engine.machine_analysis.observations.financials.sec_companyfacts import (
    SecIssuerUsdObservation,
    SecReportedDuration,
    SecRevenueAmbiguity,
    SecStatementComparison,
)
from baibai_engine.machine_analysis.screening.policies.financial_growth import (
    GrowthCheck,
    GrowthDiscovery,
    growth_discovery_from_checks,
)

if TYPE_CHECKING:
    from baibai_engine.machine_analysis.observations.financials.sec_fiscal_observations import (
        SecIssuerFinancialObservations,
    )

_OBSERVATION_PRECISION = Context(prec=34)
_NY = ZoneInfo("America/New_York")

type RecoveryInputGap = Literal["issuer_capitalization_unverified"]


@dataclass(frozen=True, slots=True)
class USQuarterEndEquity:
    """Issuer equity from the same accepted US GAAP filing's balance sheet."""

    issuer_cik: str
    accession: str
    period_end: date
    amount_usd: Decimal


@dataclass(frozen=True, slots=True)
class USTTMOperatingIncome:
    """Admitted US GAAP trailing operating income, never a substitute prior FY."""

    issuer_cik: str
    period: SecReportedDuration
    amount_usd: Decimal


@dataclass(frozen=True, slots=True)
class USIssuerCapitalization:
    """Observed issuer-wide common equity value, not one class's price times issuer shares."""

    issuer_cik: str
    price_session: date
    amount_usd: Decimal


@dataclass(frozen=True, slots=True)
class USOperatingRecovery:
    """The same two quarter-recovery coordinates used in JP, with a USD denominator."""

    operating_improvement_to_capitalization: Decimal
    operating_margin_improvement: Decimal


@dataclass(frozen=True, slots=True)
class USFinancialDiscovery:
    growth: GrowthDiscovery
    operating_recovery: USOperatingRecovery | None = None
    recovery_input_gap: RecoveryInputGap | None = None

    @property
    def admits_research(self) -> bool:
        return admits_financial_research(self.growth, self.operating_recovery)


def admits_financial_research(
    growth: GrowthDiscovery, operating_recovery: USOperatingRecovery | None
) -> bool:
    return growth.state == "research_candidate" or operating_recovery is not None


def evaluate_us_financial_discovery(
    symbol: str,
    *,
    issuer: SecIssuerFinancialObservations | None,
    common_stock: bool | None,
    operating_margin_applicable: bool | None,
    equity: USQuarterEndEquity | None,
    annual: USTTMOperatingIncome | None,
    capitalization: USIssuerCapitalization | None,
    price_close_at: datetime,
) -> USFinancialDiscovery:
    """Use point-in-time operands from the caller's fixed inputs; never fetch or rank."""
    if price_close_at.utcoffset() is None:
        raise ValueError("US financial discovery requires an aware closing time")
    price_session = price_close_at.astimezone(_NY).date()
    if common_stock is False:
        return USFinancialDiscovery(GrowthDiscovery("not_selected", (), ()))
    if common_stock is None:
        # A withdrawn filing may also remove the only cover identifying the share class.
        if issuer is not None and symbol in issuer.symbols and isinstance(issuer.periodic, str):
            return _unresolved("common_stock_unverified", issuer.periodic)
        return _unresolved("common_stock_unverified")
    if issuer is None:
        return _unresolved("issuer_unverified")
    if symbol not in issuer.symbols:
        raise ValueError("SEC issuer does not identify the US screening symbol")
    if isinstance(issuer.periodic, str):
        return _unresolved(issuer.periodic)

    rows = tuple(
        row
        for row in issuer.periodic
        if row.basis == "quarter" and row.current_period.end == issuer.periodic_period_end
    )
    release = issuer.year_end_release if not rows else None
    if not rows and release is None:
        return _unresolved("quarter_comparatives_missing")
    sales, operating = (_quarter_operand(rows, key) for key in ("revenue", "operating_income"))
    aligned = release is not None or (
        sales is not None
        and operating is not None
        and (sales.current_period, sales.prior_period)
        == (operating.current_period, operating.prior_period)
    )
    observed_equity = (
        equity.amount_usd
        if equity is not None
        and (equity.issuer_cik, equity.accession, equity.period_end)
        == (issuer.issuer_cik, issuer.periodic_accession, issuer.periodic_period_end)
        else None
    )
    equity_ready = _available(observed_equity) == "met"
    if release is None:
        quarter_end = operating.current_period.end if operating is not None else None
        operating_change = sec_reported_change(operating)[0] if operating is not None else None
        sales_change = sec_reported_change(sales)[0] if sales is not None else None
        operating_prior = _amount(operating.prior) if operating is not None else None
        operating_current = _amount(operating.current) if operating is not None else None
        sales_prior = _amount(sales.prior) if sales is not None else None
        current_sales = _amount(sales.current) if sales is not None else None
        current_aligned = (
            sales is not None
            and operating is not None
            and sales.current_period == operating.current_period
        )
        public_by_close = (
            sales is not None
            and operating is not None
            and _reported_by(sales.current, price_session, price_close_at)
            and _reported_by(operating.current, price_session, price_close_at)
        )
    else:
        # These are directly reported amounts from the two GAAP Q4 columns, not 10-K minus Q3.
        quarter_end = release.current_end
        operating_prior = Decimal(release.prior_operating_income_usd)
        operating_current = Decimal(release.current_operating_income_usd)
        sales_prior = Decimal(release.prior_revenue_usd)
        current_sales = Decimal(release.current_revenue_usd)
        operating_change = Decimal(
            release.current_operating_income_usd - release.prior_operating_income_usd
        )
        sales_change = Decimal(release.current_revenue_usd - release.prior_revenue_usd)
        current_aligned = True
        public_by_close = (
            release.current_end <= price_session and release.received_at <= price_close_at
        )
    annual_aligned = (
        annual is not None
        and annual.issuer_cik == issuer.issuer_cik
        and annual.period.end == quarter_end
        and annual.period.fits_regular_fiscal_year
    )
    comparable_margin_change = (
        _margin_change(sales_prior, current_sales, operating_prior, operating_current)
        if aligned
        and sales_change is not None
        and operating_change is not None
        and operating_margin_applicable is not False
        else None
    )
    margin_change = comparable_margin_change if operating_margin_applicable else None
    # 当期売上の実額が0以下なら、利益率は定義できない。原額を取り直す欠測とは別。
    margin_inapplicable = operating_margin_applicable is False or (
        operating_margin_applicable is True
        and current_aligned
        and current_sales is not None
        and current_sales <= 0
        and operating_current is not None
    )
    margin_check: GrowthCheck = (
        "not_applicable" if margin_inapplicable else _positive(margin_change)
    )
    # Current margin needs this quarter's amounts, not a usable prior-year comparison.
    current_margin_observed = (
        operating_margin_applicable is True
        and current_aligned
        and current_sales is not None
        and current_sales > 0
        and operating_current is not None
    )
    growth = growth_discovery_from_checks(
        {
            "positive_net_assets": _positive(observed_equity),
            "positive_annual_operating_profit": _positive(
                annual.amount_usd if annual is not None and annual_aligned else None
            ),
            "positive_quarter_operating_profit": _positive(operating_current),
            "quarter_sales_increase": _positive(sales_change),
            "quarter_operating_profit_increase": _positive(operating_change),
            "quarter_operating_margin_increase": margin_check,
            "quarter_operating_profit_observed": _available(operating_current),
            "quarter_operating_margin_observed": (
                "not_applicable"
                if margin_inapplicable
                else "met"
                if current_margin_observed
                else "missing"
            ),
            "balance_quarter_basis": (
                "met" if quarter_end is not None and equity_ready else "missing"
            ),
            "annual_quarter_basis": "met" if annual_aligned else "missing",
            "growth_comparison_interval": "met" if aligned else "missing",
            "recovery_comparison_interval": "met" if aligned else "missing",
            # No prior-FY substitute is inferred in the absence of an admitted TTM.
            "full_fy_without_newer_income_reversal": "met",
        }
    )
    if (
        growth.state == "input_unresolved"
        and operating_margin_applicable is None
        and comparable_margin_change is not None
    ):
        # 金額を再取得しても、この業種に営業利益率を使えるかは判明しない。
        missing = set(growth.missing) - {
            "quarter_operating_margin_increase",
            "quarter_operating_margin_observed",
        }
        missing.add("operating_margin_applicability_unverified")
        growth = GrowthDiscovery(growth.state, growth.matched_paths, tuple(sorted(missing)))
    elif (
        growth.state == "input_unresolved"
        and operating_margin_applicable is True
        and aligned
        and operating_change is not None
        and sales is not None
        and isinstance(sales.current, SecRevenueAmbiguity)
        and isinstance(sales.prior, SecRevenueAmbiguity)
    ):
        # 収益の候補は観測済み。どの科目を分母にするかが未解決で、営業利益の欠測ではない。
        missing = set(growth.missing) - {
            "quarter_sales_increase",
            "quarter_operating_margin_increase",
            "quarter_operating_margin_observed",
        }
        missing.add("quarter_revenue_basis_unresolved")
        growth = GrowthDiscovery(growth.state, growth.matched_paths, tuple(sorted(missing)))
    # Like JP's economic path, observed improvement can be independently relevant
    # even when the positive-net-assets Growth route is not met.
    if (
        operating_change is None
        or operating_change <= 0
        or margin_change is None
        or margin_change <= 0
        or not public_by_close
    ):
        return USFinancialDiscovery(growth)
    if (
        capitalization is None
        or (capitalization.issuer_cik, capitalization.price_session)
        != (issuer.issuer_cik, price_session)
        or _positive(capitalization.amount_usd) != "met"
    ):
        # Only an otherwise supported recovery merits inspecting its missing denominator.
        return USFinancialDiscovery(
            growth,
            recovery_input_gap="issuer_capitalization_unverified"
            if growth.state != "research_candidate"
            else None,
        )
    return USFinancialDiscovery(
        growth, _recovery(operating_change, margin_change, capitalization.amount_usd)
    )


def _unresolved(*reasons: str) -> USFinancialDiscovery:
    return USFinancialDiscovery(GrowthDiscovery("input_unresolved", (), reasons))


def _quarter_operand(
    rows: tuple[SecStatementComparison, ...], metric: str
) -> SecStatementComparison | None:
    found = tuple(row for row in rows if row.metric == metric)
    if len(found) > 1:
        raise ValueError("fixed SEC input repeats a quarterly comparison")
    return found[0] if found else None


def _amount(value: object) -> Decimal | None:
    return (
        value.amount
        if isinstance(value, SecIssuerUsdObservation) and value.amount.is_finite()
        else None
    )


def _reported_by(value: object, session: date, close: datetime) -> bool:
    if not isinstance(value, SecIssuerUsdObservation) or value.period_end > session:
        return False
    public_at = value.filing.published_at
    if public_at is None and value.publicly_observed_by is not None:
        public_at = value.publicly_observed_by.observed_at
    # Financial-only growth uses the later evaluation cutoff. Pricing the
    # improvement against this close requires a public witness by that close.
    return public_at is not None and public_at.utcoffset() is not None and public_at <= close


def _available(value: Decimal | None) -> GrowthCheck:
    return "met" if value is not None and value.is_finite() else "missing"


def _positive(value: Decimal | None) -> GrowthCheck:
    if value is None or not value.is_finite():
        return "missing"
    return "met" if value > 0 else "not_met"


def _margin_change(
    before_sales: Decimal | None,
    after_sales: Decimal | None,
    before_operating: Decimal | None,
    after_operating: Decimal | None,
) -> Decimal | None:
    if (
        before_sales is None
        or after_sales is None
        or before_operating is None
        or after_operating is None
        or before_sales <= 0
        or after_sales <= 0
    ):
        return None
    with localcontext(_OBSERVATION_PRECISION):
        try:
            return after_operating / after_sales - before_operating / before_sales
        except ArithmeticError:
            return None


def _recovery(
    operating_change: Decimal, margin_change: Decimal, capitalization: Decimal
) -> USOperatingRecovery | None:
    with localcontext(_OBSERVATION_PRECISION):
        try:
            change_to_capitalization = operating_change / capitalization
        except ArithmeticError:
            return None
    return (
        USOperatingRecovery(change_to_capitalization, margin_change)
        if change_to_capitalization > 0
        else None
    )
