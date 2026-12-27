"""Issuer-declared share units for a single dated earnings forecast."""

from datetime import date

from pydantic import BaseModel, ConfigDict, PositiveInt


class ForecastEpsSplitBasis(BaseModel):
    """同じ通期予想に明記された普通株の単位。権利落日や過去価格を推定しない。"""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)
    before_eps_yen: float
    after_eps_yen: float
    effective_on: date
    before_units: PositiveInt
    after_units: PositiveInt
