"""Reuse verified native J-Quants receipt rows during one projection."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from baibai_engine.data_collection.providers.jquants.contracts import JQuantsRequest, JQuantsSource
from baibai_engine.machine_analysis.observations.jquants_decode import JQuantsProviderError
from baibai_engine.machine_analysis.observations.normalization import NormalizedRows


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
