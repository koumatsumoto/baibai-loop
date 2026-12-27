"""Issuer-declared share units for a single dated forecast."""

from datetime import date

from pydantic import BaseModel, ConfigDict, NonNegativeFloat, PositiveInt


class ForecastEpsSplitBasis(BaseModel):
    """同じ通期予想に明記された普通株の単位。権利落日や過去価格を推定しない。"""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)
    before_eps_yen: float
    after_eps_yen: float
    effective_on: date
    before_units: PositiveInt
    after_units: PositiveInt


class ForecastDividendSplitBasis(BaseModel):
    """会社が明記した分割前普通株単位の年度配当額。支払額や権利を推定しない。"""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)
    annual_before_split_yen: NonNegativeFloat
    effective_on: date
    before_units: PositiveInt
    after_units: PositiveInt
