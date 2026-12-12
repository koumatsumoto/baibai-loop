"""日本株の開示と価格で共通の観測値。"""

from __future__ import annotations

from math import isfinite
from typing import Annotated

from pydantic import AfterValidator, BeforeValidator

from baibai_engine.primitives.stocks import normalize_ticker


def validate_finite(value: float | None) -> float | None:
    if value is not None and not isfinite(value):
        raise ValueError("numeric values must be finite")
    return value


JpTicker = Annotated[str, BeforeValidator(normalize_ticker)]
ObservedFloat = Annotated[float, AfterValidator(validate_finite)]
