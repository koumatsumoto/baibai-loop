"""Source-row normalization shared by market projections."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from baibai_engine.data_collection.providers.jquants.contracts import JQuantsRequest, JQuantsSource
from baibai_engine.machine_analysis.observations.jquants_decode import JQuantsProviderError
from baibai_engine.machine_analysis.observations.jquants_decode import to_float as to_float
from baibai_engine.primitives.missing import is_missing_scalar
from baibai_engine.primitives.stocks import SecurityCodeError, parse_security_code_parts


@dataclass(frozen=True, slots=True)
class NormalizedRows:
    rows: list[tuple[Any, ...]]
    rejected_count: int = 0
    excluded_count: int = 0

    @property
    def status(self) -> str:
        return "partial" if self.rejected_count else "ok"

    @property
    def error(self) -> str | None:
        if not self.rejected_count:
            return None
        return f"{self.rejected_count} rejected records during normalization"


@dataclass(slots=True)
class PreparedDayRows:
    """Reuse normalized rows from a verified, bounded native receipt within one projection."""

    source: JQuantsSource
    normalize: Callable[[Iterable[Mapping[str, Any]]], NormalizedRows]
    _prepared: dict[str, tuple[JQuantsRequest, NormalizedRows]] = field(
        default_factory=dict, init=False
    )

    def consume(
        self, identity: str, request: JQuantsRequest, records: list[dict[str, Any]]
    ) -> None:
        if request.source != self.source or set(request.params) != {"date"}:
            return
        try:
            rows = self.normalize(records)
        except (JQuantsProviderError, ValueError, TypeError, OverflowError, RecursionError):
            # Raise a normalization error only if this receipt actually wins selection.
            return
        self._prepared[identity] = request, rows

    def get(self, identity: str, request: JQuantsRequest) -> NormalizedRows | None:
        pair = self._prepared.get(identity)
        return pair[1] if pair is not None and pair[0] is request else None


def code_quality(value: object, *, require_text: bool = False) -> tuple[str | None, str]:
    if not require_text and value in (None, ""):
        return None, "rejected"
    try:
        ticker, common_code = parse_security_code_parts(value, require_text=require_text)
    except SecurityCodeError:
        return None, "rejected"
    if not common_code:
        return None, "excluded"
    return ticker, "ok"


def normalize_ticker_or_none(value: Any) -> str | None:
    return code_quality(value)[0]


def first(record: Mapping[str, Any], *keys: str) -> Any:
    for key in keys:
        if key not in record:
            continue
        value = record[key]
        if value is None or (isinstance(value, str) and value == ""):
            continue
        return value
    return None


def to_str_or_none(value: Any) -> str | None:
    if is_missing_scalar(value):
        return None
    return str(value).strip()


def date_iso(value: object) -> str | None:
    """Canonicalize a native J-Quants calendar date, including a retained ISO midnight."""
    if not isinstance(value, str):
        return None
    text = value.removesuffix("T00:00:00")
    try:
        canonical = date.fromisoformat(text).isoformat()
    except ValueError:
        return None
    return canonical if canonical == text else None


def distinct_source_rows(
    rows: Iterable[tuple[Any, ...]], *, identity_columns: int, source: str
) -> list[tuple[Any, ...]]:
    """Collapse repeated observations, but never choose a conflicting value by row order."""
    by_identity: dict[tuple[Any, ...], tuple[Any, ...]] = {}
    for row in rows:
        identity = row[:identity_columns]
        if by_identity.setdefault(identity, row) != row:
            raise JQuantsProviderError(f"conflicting {source} observation: {identity}")
    return list(by_identity.values())
