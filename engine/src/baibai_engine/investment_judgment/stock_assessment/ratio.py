"""計算用の入力と記録する指標で、比率の単位・根拠・算式を共有する。"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, field_validator

from baibai_engine.investment_judgment.company_research.contracts import ObservedFact
from baibai_engine.investment_judgment.contracts import _CONFIG, NonEmptyStr, _date, _tuple


class RatioDefinition(BaseModel):
    model_config = _CONFIG

    metric_id: NonEmptyStr
    unit: NonEmptyStr
    as_of: date
    formula: Literal["ratio"]
    formula_version: Literal["ratio-v1"]
    input_fact_ids: tuple[NonEmptyStr, NonEmptyStr]
    assumption: NonEmptyStr
    source_ids: tuple[NonEmptyStr, ...]

    @field_validator("as_of", mode="before")
    @classmethod
    def _parse_date(cls, value: object) -> date:
        return _date(value)

    @field_validator("source_ids", "input_fact_ids", mode="before")
    @classmethod
    def _parse_sources(cls, value: object) -> object:
        return _tuple(value)


def ratio_value_from_facts(
    *,
    metric_id: str,
    input_fact_ids: tuple[str, str],
    unit: str,
    facts: Mapping[str, ObservedFact],
    as_of: date | None = None,
    check_share_facts: bool = True,
) -> tuple[Decimal | None, list[str]]:
    errors: list[str] = []
    inputs = [facts.get(fact_id) for fact_id in input_fact_ids]
    if any(item is None for item in inputs):
        errors.append(f"metric {metric_id} references unknown input fact")
        return None, errors
    values: list[Decimal] = []
    units: list[str] = []
    for item in inputs:
        assert item is not None
        if as_of is not None and item.as_of > as_of:
            errors.append(f"metric {metric_id} predates input fact {item.fact_id}")
        if isinstance(item.value, bool | str):
            errors.append(f"metric {metric_id} input facts must be numeric")
            break
        value = Decimal(str(item.value))
        if (
            check_share_facts
            and item.fact_kind == "shares_outstanding"
            and (item.unit != "shares" or value < 0)
        ):
            errors.append(
                f"metric {metric_id} shares_outstanding input {item.fact_id} "
                "must be non-negative and measured in shares"
            )
        if abs(value) > Decimal("1e30"):
            errors.append(f"metric {metric_id} input fact magnitude is too large")
            break
        values.append(value)
        units.append(item.unit)
    if len(values) != 2:
        return None, errors
    if values[1] == 0:
        errors.append(f"metric {metric_id} ratio denominator cannot be zero")
        return None, errors
    expected = values[0] / values[1]
    if abs(expected) > Decimal("1e300"):
        errors.append(f"metric {metric_id} ratio result magnitude is too large")
        return None, errors
    expected_unit = {
        ("JPY", "shares"): "JPY_per_share",
        ("JPY", "JPY"): "ratio",
        ("shares", "shares"): "ratio",
    }.get((units[0], units[1]))
    if expected_unit is None or unit != expected_unit:
        errors.append(f"metric {metric_id} unit mismatch for ratio inputs {tuple(units)}")
    return expected, errors
