"""Read option indicators from retained native chains, not old scalar cache rows."""

from __future__ import annotations

import gzip
import sqlite3
from collections.abc import Sequence
from datetime import date, datetime
from typing import TypedDict

from pydantic import TypeAdapter

from baibai_engine.data_collection.receipts.native_sources.records import read_snapshots
from baibai_engine.machine_analysis.observations.economic_indicators.contracts import (
    SeriesDefinition,
)
from baibai_engine.machine_analysis.observations.economic_indicators.observations import (
    ObservationRecord,
)
from baibai_engine.machine_analysis.observations.economic_indicators.option_iv import (
    OptionIvReadings,
    option_iv_readings,
    quotes_from_records,
)
from baibai_engine.machine_analysis.observations.economic_indicators.validation import (
    reading_observation,
)


class _OptionRow(TypedDict, total=False):
    # Read only the six native fields the indicator uses; preserve their JSON types.
    # Originals (including other fields) remain available to other readers.
    EmMrgnTrgDiv: object
    SQD: object
    Strike: object
    IV: object
    UnderPx: object
    PCDiv: object


_OPTION_ROWS = TypeAdapter(list[_OptionRow])
_READING_FIELDS = {
    "n225_iv_30d": "iv_30d",
    "n225_iv_skew": "iv_skew",
    "n225_iv_term": "iv_term",
}


class OptionSeriesReader:
    """Share small calculated readings, never decoded multi-year native chains.

    The owner is one read snapshot or acquisition pass. A changed native vintage
    replaces that day's cached reading; nothing is persisted as another source.
    """

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection
        self._readings: dict[tuple[str, date], tuple[datetime, OptionIvReadings]] = {}

    def read(
        self,
        series: SeriesDefinition,
        *,
        start: date,
        end: date,
    ) -> tuple[ObservationRecord, ...]:
        return self.read_many((series,), start=start, end=end)[series.series_id]

    def read_many(
        self,
        series: Sequence[SeriesDefinition],
        *,
        start: date,
        end: date,
    ) -> dict[str, tuple[ObservationRecord, ...]]:
        """Emit the requested readings from one exact adopted chain window."""
        if not series:
            return {}
        source_id = series[0].source_id
        if any(item.source_id != source_id for item in series):
            raise ValueError("option readings require one source")
        fields = []
        for item in series:
            if item.unit != "percent":
                raise ValueError(f"option series {item.series_id} has inconsistent unit")
            fields.append((item, _READING_FIELDS[item.reading_key]))
        observations: dict[str, list[ObservationRecord]] = {item.series_id: [] for item in series}
        if len(observations) != len(series):
            raise ValueError("duplicate option reading series")
        for chain in read_snapshots(self._connection, start, end, source_id=source_id):
            key = (source_id, chain.observed_at)
            cached = self._readings.get(key)
            if cached is None or cached[0] != chain.fetched_at:
                rows = _OPTION_ROWS.validate_json(gzip.decompress(chain.payload))
                readings = option_iv_readings(quotes_from_records(rows), chain.observed_at)
                self._readings[key] = (chain.fetched_at, readings)
            else:
                readings = cached[1]
            for item, field in fields:
                value = getattr(readings, field)
                if value is None:
                    continue
                observations[item.series_id].append(
                    reading_observation(
                        item,
                        observed_at=chain.observed_at,
                        value=value,
                        vintage_at=chain.fetched_at,
                    )
                )
        return {series_id: tuple(rows) for series_id, rows in observations.items()}
