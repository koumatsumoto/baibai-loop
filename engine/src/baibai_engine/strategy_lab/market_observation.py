"""Compact domestic observations for the Strategy Map, not market forecasts or buy rules."""

from __future__ import annotations

import json
from collections.abc import Sequence
from contextlib import closing
from datetime import date
from pathlib import Path
from typing import Annotated, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from baibai_engine.data_collection.receipts.native_sources.records import read_snapshots
from baibai_engine.data_collection.receipts.native_sources.store import open_read_only_connection
from baibai_engine.machine_analysis.observations.economic_indicators.definitions import (
    load_definitions,
)
from baibai_engine.machine_analysis.observations.economic_indicators.estat import estat_values
from baibai_engine.machine_analysis.observations.economic_indicators.observations import (
    ObservationRecord,
)
from baibai_engine.machine_analysis.observations.economic_indicators.reader import (
    build_store_observation_reader,
)
from baibai_engine.primitives.dates import add_months_clamped
from baibai_engine.primitives.json import unique_json_object
from baibai_engine.storage.snapshots.sources import sha256_file

_HOUSING_SOURCE = "estat-dashboard-housing-starts"
type MarketSeriesId = Literal["jp.real_consumption", "jp.policy_rate", "jp.10y"]
type MarketSeriesUnit = Literal["index", "percent"]
_SERIES: tuple[tuple[MarketSeriesId, MarketSeriesUnit], ...] = (
    ("jp.real_consumption", "index"),
    ("jp.policy_rate", "percent"),
    ("jp.10y", "percent"),
)


class MarketPoint(BaseModel):
    """One actual observation and its stored receipt clock, not first public availability."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    observed_at: date
    value: float
    received_at: AwareDatetime


class MarketSeries(BaseModel):
    """At most twelve calendar months, with actual observation days and no interpolation."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    series_id: MarketSeriesId
    unit: MarketSeriesUnit
    points: Annotated[tuple[MarketPoint, ...], Field(max_length=12)]

    @model_validator(mode="after")
    def ordered_months(self) -> Self:
        months = tuple(point.observed_at.replace(day=1) for point in self.points)
        if months != tuple(sorted(set(months))):
            raise ValueError("market observations require ordered distinct months")
        if months and months[0] < add_months_clamped(months[-1], -11):
            raise ValueError("market observations span over twelve calendar months")
        if self.series_id == "jp.real_consumption" and any(
            point.observed_at.day != 1 or point.value <= 0 for point in self.points
        ):
            raise ValueError("consumption is a positive monthly index")
        return self


class HousingStartsComparison(BaseModel):
    """New housing units, raw nationwide monthly counts from e-Stat final prints."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    unit: Literal["dwellings"]
    latest: MarketPoint
    previous_year: MarketPoint | None
    year_on_year_pct: float | None

    @model_validator(mode="after")
    def same_month(self) -> Self:
        if any(
            point.observed_at.day != 1 or point.value < 0 or not point.value.is_integer()
            for point in (self.latest, self.previous_year)
            if point is not None
        ):
            raise ValueError("housing starts must be monthly dwelling counts")
        if self.previous_year is not None and self.previous_year.observed_at != add_months_clamped(
            self.latest.observed_at, -12
        ):
            raise ValueError("housing starts comparison must use the same month a year earlier")
        if self.year_on_year_pct != _housing_yoy(self.latest, self.previous_year):
            raise ValueError("housing starts year-on-year must follow the same-month counts")
        return self


def _housing_yoy(latest: MarketPoint, previous: MarketPoint | None) -> float | None:
    return (
        100 * (latest.value / previous.value - 1)
        if previous is not None and previous.value > 0
        else None
    )


class MarketObservation(BaseModel):
    """Fixed current economic store projection; not a point-in-time reconstruction."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    as_of: date
    economic_sha256: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
    series: tuple[MarketSeries, ...]
    housing_starts: HousingStartsComparison | None

    @model_validator(mode="after")
    def fixed_series(self) -> Self:
        if tuple((item.series_id, item.unit) for item in self.series) != _SERIES:
            raise ValueError("market observations require the three defined series and units")
        if any(point.observed_at > self.as_of for point in self.all_points()):
            raise ValueError("market observation is after its observation cutoff")
        return self

    def all_points(self) -> tuple[MarketPoint, ...]:
        housing = self.housing_starts
        return (
            *(point for item in self.series for point in item.points),
            *((housing.latest,) if housing is not None else ()),
            *(
                (housing.previous_year,)
                if housing is not None and housing.previous_year is not None
                else ()
            ),
        )


def _monthly_tail(rows: Sequence[ObservationRecord], *, first: date) -> tuple[MarketPoint, ...]:
    tails: dict[date, MarketPoint] = {}
    for row in rows:
        month = row.observed_at.replace(day=1)
        if month >= first and row.vintage_at is not None:
            tails[month] = MarketPoint(
                observed_at=row.observed_at, value=row.value, received_at=row.vintage_at
            )
    return tuple(tails[key] for key in sorted(tails))


def read_market_observation(path: Path, *, as_of: date) -> MarketObservation:
    """Reduce the retained, verified economic copy in one read-only transaction.

    The current registered reader supplies rates and consumption. Housing is
    research-only L1; use the same native e-Stat final-cell interpretation
    without adding it to the L2 registry or the daily generation.
    """
    if not path.is_file():
        raise FileNotFoundError(path)
    first = add_months_clamped(as_of.replace(day=1), -11)
    definitions = load_definitions()
    by_id = definitions.by_id()
    series = []
    with closing(open_read_only_connection(path)) as connection:
        connection.execute("BEGIN")
        read = build_store_observation_reader(connection, series=definitions.series)
        for series_id, unit in _SERIES:
            definition = by_id[series_id]
            if definition.unit != unit:
                raise ValueError("registered market observation unit changed")
            # Lagged monthly release: anchor the twelve-month window on the last
            # actual retained observation; rates use the current calendar window.
            start = add_months_clamped(first, -3) if unit == "index" else first
            rows = tuple(read(series_id, start, as_of))
            window = (
                add_months_clamped(rows[-1].observed_at.replace(day=1), -11)
                if unit == "index" and rows
                else first
            )
            series.append(
                MarketSeries(
                    series_id=series_id, unit=unit, points=_monthly_tail(rows, first=window)
                )
            )

        def housing_points(start: date, end: date) -> tuple[MarketPoint, ...]:
            snapshots = tuple(read_snapshots(connection, start, end, source_id=_HOUSING_SOURCE))
            records = {snapshot.observed_at: snapshot.records for snapshot in snapshots}
            if any(
                row.get("@unit") != "066"
                for rows in records.values()
                for row in rows
                if row.get("@isProvisional") == "0"
            ):
                raise ValueError("housing starts unit changed from dwellings")
            values = estat_values(records, final_only=True)
            return tuple(
                MarketPoint(
                    observed_at=snapshot.observed_at,
                    value=values[snapshot.observed_at],
                    received_at=snapshot.fetched_at,
                )
                for snapshot in snapshots
                if snapshot.observed_at in values
            )

        housing_rows = housing_points(first, as_of)
        housing = None
        if housing_rows:
            latest = housing_rows[-1]
            previous_month = add_months_clamped(latest.observed_at, -12)
            previous = housing_points(previous_month, previous_month)
            housing = HousingStartsComparison(
                unit="dwellings",
                latest=latest,
                previous_year=previous[0] if previous else None,
                year_on_year_pct=_housing_yoy(latest, previous[0] if previous else None),
            )
    return MarketObservation(
        as_of=as_of, economic_sha256=sha256_file(path), series=tuple(series), housing_starts=housing
    )


def read_market_observation_input(path: Path) -> MarketObservation:
    return MarketObservation.model_validate(
        json.loads(path.read_bytes(), object_pairs_hook=unique_json_object)
    )
