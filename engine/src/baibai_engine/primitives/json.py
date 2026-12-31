"""Stable JSON representation used by create-only domain importers."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import date, datetime
from decimal import Decimal
from math import isfinite
from typing import Any


def canonical_json(value: object) -> str:
    """Serialize supported domain values without filling or dropping fields."""
    return encode_json(_normalize(value))


def encode_json(value: object) -> str:
    """Encode JSON values canonically without normalizing or copying the tree."""
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def unique_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """Decode one JSON object without choosing between repeated member names."""
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("ambiguous JSON object")
        result[key] = value
    return result


def require_unicode_scalars(value: object) -> None:
    """Reject decoded JSON strings that cannot be represented as UTF-8."""
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, str):
            if not item.isascii():
                item.encode("utf-8")
        elif isinstance(item, dict):
            pending.extend(item)
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)


def _normalize(value: object) -> Any:
    if value is None or isinstance(value, (str, int, bool)):
        return value
    if isinstance(value, float):
        if not isfinite(value):
            raise ValueError(f"Out of range float values are not JSON compliant: {value!r}")
        return value
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, Mapping):
        return normalize_json_object(value)
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [_normalize(item) for item in value]
    raise TypeError(f"unsupported canonical JSON value: {type(value).__name__}")


def normalize_json_object[K](value: Mapping[K, object]) -> dict[str, Any]:
    """Prepare typed model values; canonical ordering belongs to the output writer."""
    normalized: dict[str, Any] = {}
    for key, item in value.items():
        text_key = str(key)
        if text_key in normalized:
            raise ValueError("duplicate canonical JSON mapping key")
        normalized[text_key] = _normalize(item)
    return normalized


__all__ = [
    "canonical_json",
    "encode_json",
    "normalize_json_object",
    "require_unicode_scalars",
    "unique_json_object",
]
