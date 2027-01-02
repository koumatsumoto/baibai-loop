"""One fixed USD-share comparison against yen cash; no live prices or orders."""

from decimal import Decimal
from fractions import Fraction
from hashlib import sha256
from typing import Self

from pydantic import BaseModel, ConfigDict, model_validator

from baibai_engine.opportunities.model import Nonnegative, Positive, Text
from baibai_engine.primitives.json import encode_json
from baibai_engine.strategy_lab.comparison import (
    Count,
    Digest,
    Fee,
    ProposalEntryBound,
    ReturnFraction,
    StrategyCost,
    StrategyScope,
    display_entry_bound,
    display_return,
    net_price_return,
)
from baibai_engine.strategy_lab.source import StrategyInput, StrategySourceReceipt


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)


class YenCashAssumptions(_Record):
    """Illustrative rates, not a forecast, observed execution or account return."""

    cost: StrategyCost
    cash_annual_return: Nonnegative
    reference_jpy_per_usd: Positive
    fx_cost_jpy_per_usd: Nonnegative
    yen_strengthening_fraction: Fee

    @model_validator(mode="after")
    def valid_currency_comparison(self) -> Self:
        reference = Fraction(self.reference_jpy_per_usd)
        shock = Fraction(self.yen_strengthening_fraction)
        if not shock or reference * (1 - shock) <= Fraction(self.fx_cost_jpy_per_usd):
            raise ValueError("yen cash comparison requires distinct positive effective FX ratios")
        return self


class YenCashInput(_Record):
    source: StrategyInput
    assumptions: YenCashAssumptions

    @model_validator(mode="after")
    def us_source(self) -> Self:
        if self.source.scope.market != "US":
            raise ValueError("yen cash comparison requires a fixed US source")
        return self

    @property
    def seed_sha256(self) -> str:
        return sha256(encode_json(self.model_dump(mode="json")).encode()).hexdigest()


class YenCashRow(_Record):
    assessment_id: Digest
    ticker: Text
    company_name: Text | None
    share_class: Text
    quote_price: Positive
    usual_label: Text
    recession_label: Text | None
    usual_usd_return: ReturnFraction
    usual_neutral_yen_return: ReturnFraction
    usual_stressed_yen_return: ReturnFraction
    recession_neutral_yen_return: ReturnFraction | None
    recession_stressed_yen_return: ReturnFraction | None
    recession_unavailable_reason: Text | None
    neutral_cash_meets: bool
    stressed_cash_meets: bool
    neutral_entry_bound: ProposalEntryBound
    stressed_entry_bound: ProposalEntryBound


class YenCashComparison(_Record):
    source: StrategyScope
    receipt: StrategySourceReceipt
    input_seed_sha256: Digest
    assumptions: YenCashAssumptions
    period_days: Count
    cash_period_return: ReturnFraction
    neutral_fx_ratio: ReturnFraction
    stressed_fx_ratio: ReturnFraction
    neutral_cash_meets: Count
    stressed_cash_meets: Count
    rows: tuple[YenCashRow, ...]

    @model_validator(mode="after")
    def source_and_counts(self) -> Self:
        if (
            self.source.market != "US"
            or self.receipt.market != self.source.market
            or self.receipt.reviewed_collection_sha256 != self.source.collection_sha256
            or self.receipt.selected_report_count != self.source.report_count
            or self.source.report_count != len(self.rows)
            or self.neutral_cash_meets != sum(row.neutral_cash_meets for row in self.rows)
            or self.stressed_cash_meets != sum(row.stressed_cash_meets for row in self.rows)
        ):
            raise ValueError("yen cash comparison differs from its fixed source or results")
        return self


def _display(value: Fraction) -> Decimal:
    result = display_return(value)
    assert result is not None
    return result


def compare_yen_cash(fixed: YenCashInput) -> YenCashComparison:
    """D0 after-fee USD sale proceeds in yen, compared with an identical yen outlay.

    Keep the report's as-of to horizon period (ACT/365, simple assumed cash
    return), price and role-bound terminal values fixed. Currency conversion
    costs are included in the effective rate ratio only once. Decisions and
    reference entry ceilings use exact fractions, not rounded display values.
    """
    source = fixed.source
    assumptions = fixed.assumptions
    period_days = (source.scope.horizon_end - source.scope.as_of).days
    cash_return = Fraction(assumptions.cash_annual_return) * period_days / 365
    cash_gross = 1 + cash_return
    rate = Fraction(assumptions.reference_jpy_per_usd)
    fx_cost = Fraction(assumptions.fx_cost_jpy_per_usd)
    shock = Fraction(assumptions.yen_strengthening_fraction)
    neutral = (rate - fx_cost) / (rate + fx_cost)
    stressed = (rate * (1 - shock) - fx_cost) / (rate + fx_cost)
    rows = []
    for subject in source.subjects:
        usual = subject.usual
        assert usual is not None  # StrategyInput requires an explicit usual role.
        local = net_price_return(subject.quote_price, usual.terminal_value, assumptions.cost)
        neutral_gross = (1 + local) * neutral
        stressed_gross = (1 + local) * stressed
        recession = subject.recession
        recession_gross = (
            1 + net_price_return(subject.quote_price, recession.terminal_value, assumptions.cost)
            if recession is not None
            else None
        )
        rows.append(
            YenCashRow(
                assessment_id=subject.assessment_id,
                ticker=subject.ticker,
                company_name=subject.company_name,
                share_class=subject.share_class,
                quote_price=subject.quote_price,
                usual_label=usual.label,
                recession_label=recession.label if recession is not None else None,
                usual_usd_return=_display(local),
                usual_neutral_yen_return=_display(neutral_gross - 1),
                usual_stressed_yen_return=_display(stressed_gross - 1),
                recession_neutral_yen_return=display_return(
                    recession_gross * neutral - 1 if recession_gross is not None else None
                ),
                recession_stressed_yen_return=display_return(
                    recession_gross * stressed - 1 if recession_gross is not None else None
                ),
                recession_unavailable_reason=subject.recession_unavailable_reason,
                neutral_cash_meets=neutral_gross >= cash_gross,
                stressed_cash_meets=stressed_gross >= cash_gross,
                neutral_entry_bound=display_entry_bound(
                    Fraction(subject.quote_price) * neutral_gross / cash_gross, "US"
                ),
                stressed_entry_bound=display_entry_bound(
                    Fraction(subject.quote_price) * stressed_gross / cash_gross, "US"
                ),
            )
        )
    return YenCashComparison(
        source=source.scope,
        receipt=source.receipt,
        input_seed_sha256=fixed.seed_sha256,
        assumptions=assumptions,
        period_days=period_days,
        cash_period_return=_display(cash_return),
        neutral_fx_ratio=_display(neutral),
        stressed_fx_ratio=_display(stressed),
        neutral_cash_meets=sum(row.neutral_cash_meets for row in rows),
        stressed_cash_meets=sum(row.stressed_cash_meets for row in rows),
        rows=tuple(rows),
    )
