"""J-Quants共通の値・日付・code正規化。取得処理から独立したprovider固有の変換。"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import date, datetime
from math import isfinite
from typing import Any

from baibai_engine.primitives.missing import is_missing_scalar
from baibai_engine.primitives.stocks import SecurityCodeError, parse_security_code_parts

# A changed interpretation invalidates only the disposable credit/short projections.
JQUANTS_NUMERIC_PROJECTION_REVISION = "jquants-numeric-v4"


class JQuantsProviderError(RuntimeError):
    """Raised when a required J-Quants fetch or normalization fails."""


def parse_jquants_code_parts(code: object, *, require_text: bool = False) -> tuple[str, bool]:
    """Decode the primary issue suffix; ETF/REIT classification requires master ProdCat."""
    try:
        return parse_security_code_parts(code, require_text=require_text)
    except SecurityCodeError as exc:
        raise JQuantsProviderError(f"invalid J-Quants code: {code!r}") from exc


def financial_field_text(value: Any) -> str | None:
    """Read native financial text using the provider's retained missing markers."""
    text = str(value).strip() if value is not None else ""
    return None if text in {"", "nan", "NaN", "NaT", "<NA>"} else text


def normalize_ex_right_type(value: Any) -> str | None:
    """Keep the source event kind; unknown future values are not relabelled as splits."""
    return None if is_missing_scalar(value) else str(value).strip() or None


def parse_date(value: Any) -> date:
    if is_missing_scalar(value):
        raise JQuantsProviderError("missing date field in payload")
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def parse_optional_date(value: Any) -> date | None:
    if is_missing_scalar(value):
        return None
    return parse_date(value)


def to_period(value: Any) -> str | None:
    if is_missing_scalar(value):
        return None
    return str(value).strip().upper()


def to_float(value: Any) -> float | None:
    if isinstance(value, bool) or is_missing_scalar(value) or value == "-":
        return None
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    # ClientV2 DataFrames preserve pandas' non-finite markers when converted to
    # records. They are not numeric observations. Fiscal-period selection is independent
    # of value availability; an unknown number cannot select another forecast period.
    if not isfinite(result):
        return None
    return result


def has_period_slot(record: Mapping[str, Any], key: str) -> bool:
    """Whether a period-specific field is present rather than explicitly empty.

    A non-finite DataFrame scalar represents an unknown value for that period.  It is
    still a selected period slot and must not make a different forecast period win.
    """

    if key not in record or record[key] is None:
        return False
    value = record[key]
    return not (isinstance(value, str) and value.strip() in {"", "-", "null"})


def provider_record_payload(record: Mapping[str, Any]) -> str:
    """Retain every SDK field; non-finite missing markers are strings, not JSON NaN."""
    values = {
        str(key): str(value) if isinstance(value, float) and not isfinite(value) else value
        for key, value in record.items()
    }
    return json.dumps(values, ensure_ascii=False, sort_keys=True, allow_nan=False, default=str)
