"""Separate reported consolidated pretax profit from evidenced nonrecurring effects."""

from datetime import date
from decimal import Decimal, localcontext
from typing import Annotated, Literal, Self

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

from baibai_engine.investment_judgment.contracts import _date, _tuple
from baibai_engine.primitives.numbers import finite_decimal

_Source = Annotated[str, StringConstraints(min_length=1, strip_whitespace=True)]
_Amount = Annotated[
    Decimal, Field(max_digits=22, decimal_places=6), BeforeValidator(finite_decimal)
]
_Date = Annotated[date, BeforeValidator(_date)]


class _Observation(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")

    period_start: _Date
    period_end: _Date
    currency: Literal["JPY", "USD"]
    source: _Source

    @model_validator(mode="after")
    def _valid_period(self) -> Self:
        if self.period_start > self.period_end:
            raise ValueError("period starts after it ends")
        return self


class _Adjustment(_Observation):
    label: _Source
    inclusion: Literal["included", "outside", "unconfirmed"]
    signed_pretax_amount: _Amount | None = None
    components: Annotated[tuple[_Source, ...], BeforeValidator(_tuple)] = ()


class EarningsSensitivityInput(_Observation):
    """Amounts are in whole currency units, not millions or per-share figures."""

    reported_consolidated_pretax: _Amount
    adjustments: Annotated[tuple[_Adjustment, ...], Field(min_length=1), BeforeValidator(_tuple)]

    @model_validator(mode="after")
    def _check_adjustments(self) -> Self:
        labels: set[str] = set()
        included_components: set[str] = set()
        for index, row in enumerate(self.adjustments):
            if row.label in labels:
                raise ValueError("duplicate adjustment label")
            labels.add(row.label)
            if row.inclusion != "included":
                continue
            mismatches = [
                field
                for field, value, reported in (
                    ("period_start", row.period_start, self.period_start),
                    ("period_end", row.period_end, self.period_end),
                    ("currency", row.currency, self.currency),
                )
                if value != reported
            ]
            if mismatches:
                fields = ", ".join(mismatches)
                raise ValueError(
                    f"adjustments[{index}]: included adjustment does not match reported {fields}"
                )
            if row.signed_pretax_amount is None:
                raise ValueError("included adjustment requires a signed pretax amount")
            if not row.components:
                raise ValueError("included adjustment requires source components")
            for component in row.components:
                if component in included_components:
                    raise ValueError(f"overlapping adjustment components: {component}")
                included_components.add(component)
        return self


def calculate_earnings_sensitivity(inputs: EarningsSensitivityInput) -> dict[str, object]:
    applied = [
        row.signed_pretax_amount
        for row in inputs.adjustments
        if row.inclusion == "included" and row.signed_pretax_amount is not None
    ]
    unconfirmed = any(row.inclusion == "unconfirmed" for row in inputs.adjustments)
    with localcontext() as arithmetic:
        arithmetic.prec = 50
        adjusted = (
            None
            if unconfirmed
            else str(inputs.reported_consolidated_pretax - sum(applied, Decimal(0)))
        )
    return {
        **inputs.model_dump(mode="json"),
        "pretax_without_specified_effects": adjusted,
    }
