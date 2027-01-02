"""Compact actual observations for the Strategy Map, not market forecasts or buy rules."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping, Sequence
from contextlib import closing
from datetime import date, datetime, time
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from typing import Annotated, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from baibai_engine.data_collection.catalog import SourceDefinition, load_sources
from baibai_engine.data_collection.providers.estat.dashboard import source_url_selectors
from baibai_engine.data_collection.providers.mlit_existing_housing import (
    read_latest_saved_volume_series,
)
from baibai_engine.data_collection.receipts.native_sources.confirmations import (
    validate_collection_confirmations,
)
from baibai_engine.data_collection.receipts.native_sources.records import (
    decode_records,
    read_snapshot_rows,
    read_snapshots,
)
from baibai_engine.data_collection.receipts.native_sources.store import open_read_only_connection
from baibai_engine.machine_analysis.observations.economic_indicators.contracts import (
    SeriesDefinition,
)
from baibai_engine.machine_analysis.observations.economic_indicators.definitions import (
    load_definitions,
)
from baibai_engine.machine_analysis.observations.economic_indicators.estat import estat_values
from baibai_engine.machine_analysis.observations.economic_indicators.native import (
    read_native_series,
)
from baibai_engine.machine_analysis.observations.economic_indicators.observations import (
    ObservationReader,
    ObservationRecord,
)
from baibai_engine.machine_analysis.observations.economic_indicators.reader import (
    build_store_observation_reader,
)
from baibai_engine.primitives.dates import add_months_clamped
from baibai_engine.primitives.json import unique_json_object
from baibai_engine.primitives.time import JST
from baibai_engine.storage.snapshots.sources import sha256_file

_HOUSING_SOURCE = "estat-dashboard-housing-starts"
_EXISTING_HOUSING_SOURCE = "mlit-existing-housing-volume"
type ExistingHousingSeriesId = Literal[
    "national_total", "national_condominium_ge30", "south_kanto_condominium_ge30"
]
_EXISTING_HOUSING_SERIES: tuple[ExistingHousingSeriesId, ...] = (
    "national_total",
    "national_condominium_ge30",
    "south_kanto_condominium_ge30",
)
type RenovationOrdersSeriesId = Literal[
    "estat-renovation-orders-housing-association-remodeling",
    "estat-renovation-orders-housing-association-repair",
    "estat-renovation-orders-nonhousing-private-remodeling",
    "estat-renovation-orders-nonhousing-private-repair",
]
_RENOVATION_SERIES: tuple[tuple[RenovationOrdersSeriesId, str, str], ...] = (
    ("estat-renovation-orders-housing-association-remodeling", "160", "160"),
    ("estat-renovation-orders-housing-association-repair", "170", "160"),
    ("estat-renovation-orders-nonhousing-private-remodeling", "160", "230"),
    ("estat-renovation-orders-nonhousing-private-repair", "170", "230"),
)
_HOUSEHOLD_SOURCE = "estat-dashboard-cti-household-real-2025"
_HOUSEHOLD_CODE = "0704040300000290000"
_HOUSEHOLD_NATIVE_IDENTITY = {
    "@indicator": _HOUSEHOLD_CODE,
    "@cycle": "1",
    "@isSeasonal": "2",
    "@regionCode": "00000",
}
_PROPERTY_SOURCE = "fred-qjpn628bis"
_LOAN_SOURCE = "boj-new-long-loan-rate"
type CreditConditionSeriesId = Literal[
    "boj-stock-short-loan-rate",
    "boj-stock-long-loan-rate",
    "boj-tankan-sme-funding-position",
    "boj-tankan-sme-lending-attitude",
    "fred-drtscilm",
]
# Exact existing L1 sources only. Tankan coordinates are survey months, SLOOS
# coordinates are the source's quarterly labels, not realized loan volumes.
_CREDIT_SOURCES: tuple[tuple[CreditConditionSeriesId, str, str, str, str | None], ...] = (
    (
        "boj-stock-short-loan-rate",
        "boj_timeseries",
        "IR04:DLLR2CIDBST2",
        "monthly",
        "Percent per annum",
    ),
    (
        "boj-stock-long-loan-rate",
        "boj_timeseries",
        "IR04:DLLR2CIDBST3",
        "monthly",
        "Percent per annum",
    ),
    (
        "boj-tankan-sme-funding-position",
        "boj_timeseries",
        "CO:TK99F0000609GCQ03000",
        "quarterly",
        "% points",
    ),
    (
        "boj-tankan-sme-lending-attitude",
        "boj_timeseries",
        "CO:TK99F0000612GCQ03000",
        "quarterly",
        "% points",
    ),
    ("fred-drtscilm", "fred_csv", "DRTSCILM", "quarterly", None),
)
_STOCK_LOAN_SOURCES = frozenset(("boj-stock-short-loan-rate", "boj-stock-long-loan-rate"))
# BIS changed from urban residential land to residential property in 2008 Q2.
_PROPERTY_BASIS_START = date(2008, 4, 1)
type CapitalGoodsOrderSeriesId = Literal["jp.machinery_orders", "us.core_capex_orders"]
type CapitalGoodsOrderSourceId = Literal["estat-machinery-orders-core", "fred-neworder"]
type CapitalGoodsOrderUnit = Literal["jpy-million", "usd-million"]
_CAPITAL_GOODS_ORDER_SOURCES: tuple[
    tuple[CapitalGoodsOrderSeriesId, CapitalGoodsOrderSourceId, str, str, CapitalGoodsOrderUnit],
    ...,
] = (
    (
        "jp.machinery_orders",
        "estat-machinery-orders-core",
        "estat",
        "0003355222?cdCat01=160&cdCat02=100&cdTab=100",
        "jpy-million",
    ),
    ("us.core_capex_orders", "fred-neworder", "fred_csv", "NEWORDER", "usd-million"),
)

type MarketSeriesId = Literal[
    "jp.real_consumption",
    "jp.policy_rate",
    "jp.10y",
    "estat-dashboard-cti-household-real-2025",
    "jp.consumer_confidence",
    "jp.real_wage_index",
    "jp.unemployment",
    "us.fed_funds.lower",
    "us.fed_funds.upper",
    "us.10y",
    "credit.us_hy_oas",
    "credit.us_ccc_oas",
    "usd_jpy",
]
type MarketSeriesUnit = Literal["index", "percent", "pt", "jpy-per-usd"]
type UsBankDelinquencySeriesId = Literal["fred-drblacbs", "fred-drcclacbs"]
_US_BANK_DELINQUENCY_SERIES: tuple[tuple[UsBankDelinquencySeriesId, str], ...] = (
    ("fred-drblacbs", "DRBLACBS"),
    ("fred-drcclacbs", "DRCCLACBS"),
)
_SERIES: tuple[tuple[MarketSeriesId, MarketSeriesUnit], ...] = (
    ("jp.real_consumption", "index"),
    ("jp.policy_rate", "percent"),
    ("jp.10y", "percent"),
    ("jp.consumer_confidence", "pt"),
    ("jp.real_wage_index", "index"),
    ("jp.unemployment", "percent"),
    ("us.fed_funds.lower", "percent"),
    ("us.fed_funds.upper", "percent"),
    ("us.10y", "percent"),
    ("credit.us_hy_oas", "percent"),
    ("credit.us_ccc_oas", "percent"),
    ("usd_jpy", "jpy-per-usd"),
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
        if self.series_id in ("jp.real_consumption", _HOUSEHOLD_SOURCE) and any(
            point.observed_at.day != 1 or point.value <= 0 for point in self.points
        ):
            raise ValueError("consumption is a positive monthly index")
        return self


class ConsumptionWindowChange(BaseModel):
    """Change in the same complete three calendar months versus the preceding three."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    period_start: date
    period_end: date
    activity_pct: float
    household_pct: float


class HouseholdConsumptionComparison(BaseModel):
    """Real expenditure per household vs real aggregate activity; raw indices retain their bases."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    household: MarketSeries
    common_base_month: date
    recent_change: ConsumptionWindowChange | None


def _consumption_comparison(
    activity: MarketSeries, household: MarketSeries, *, as_of: date
) -> HouseholdConsumptionComparison | None:
    if (household.series_id, household.unit) != (_HOUSEHOLD_SOURCE, "index"):
        raise ValueError("household consumption requires the 2025-base real adjusted index")
    activity_values = {point.observed_at: point.value for point in activity.points}
    household_values = {point.observed_at: point.value for point in household.points}
    common = sorted(activity_values.keys() & household_values.keys())
    if not common:
        return None
    completed = [day for day in common if day < as_of.replace(day=1)]
    change = None
    if completed:
        end = completed[-1]
        months = tuple(add_months_clamped(end, offset) for offset in range(-5, 1))
        if all(month in activity_values and month in household_values for month in months):
            # Comparing adjacent three-month means on each original index's
            # own base avoids treating the two official index levels as comparable.
            def rate(values: dict[date, float]) -> float:
                before = sum(values[day] for day in months[:3])
                after = sum(values[day] for day in months[3:])
                return 100 * (after / before - 1)

            change = ConsumptionWindowChange(
                period_start=months[3],
                period_end=end,
                activity_pct=rate(activity_values),
                household_pct=rate(household_values),
            )
    return HouseholdConsumptionComparison(
        household=household, common_base_month=common[0], recent_change=change
    )


class RealWageWindowChange(BaseModel):
    """Change between adjacent three-month means of the official real wage index."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    period_start: date
    period_end: date
    change_pct: float


class WagePurchasingPower(BaseModel):
    """Japan's same-month official nominal and real cash earnings, not disposable income."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    period_month: date
    nominal_latest: MarketPoint
    nominal_previous_year: MarketPoint | None
    nominal_yoy_pct: float | None
    real_latest: MarketPoint
    real_previous_year: MarketPoint | None
    real_yoy_pct: float | None
    recent_real_change: RealWageWindowChange | None

    @model_validator(mode="after")
    def same_month(self) -> Self:
        if self.period_month.day != 1 or any(
            point.observed_at.day != 1 or point.value <= 0 for point in self.all_points()
        ):
            raise ValueError("wage purchasing power requires positive monthly indices")
        for latest, previous, change in (
            (self.nominal_latest, self.nominal_previous_year, self.nominal_yoy_pct),
            (self.real_latest, self.real_previous_year, self.real_yoy_pct),
        ):
            if (
                latest.observed_at != self.period_month
                or (
                    previous is not None
                    and previous.observed_at != add_months_clamped(self.period_month, -12)
                )
                or change != _percent_change(latest.value, previous.value if previous else None)
            ):
                raise ValueError("wage year-on-year comparison requires the same months")
        return self

    def all_points(self) -> tuple[MarketPoint, ...]:
        return tuple(
            point
            for point in (
                self.nominal_latest,
                self.nominal_previous_year,
                self.real_latest,
                self.real_previous_year,
            )
            if point is not None
        )


def _recent_real_wage_change(
    series: MarketSeries, *, end: date, as_of: date
) -> RealWageWindowChange | None:
    values = {
        point.observed_at: point.value
        for point in series.points
        if point.observed_at.day == 1
        and point.value > 0
        and point.received_at.astimezone(JST).date() <= as_of
    }
    months = tuple(add_months_clamped(end, offset) for offset in range(-5, 1))
    if not all(month in values for month in months):
        return None
    before = sum(values[month] for month in months[:3])
    after = sum(values[month] for month in months[3:])
    return RealWageWindowChange(
        period_start=months[3], period_end=end, change_pct=100 * (after / before - 1)
    )


class HousingStartsPeriod(BaseModel):
    """Three consecutive final monthly counts, retaining each original month and receipt."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    months: Annotated[tuple[MarketPoint, ...], Field(min_length=3, max_length=3)]
    total_dwellings: Annotated[int, Field(ge=0)]

    @model_validator(mode="after")
    def consecutive_months(self) -> Self:
        if any(
            point.observed_at.day != 1 or point.value < 0 or not point.value.is_integer()
            for point in self.months
        ):
            raise ValueError("housing starts must be monthly dwelling counts")
        if tuple(point.observed_at for point in self.months) != tuple(
            add_months_clamped(self.months[0].observed_at, i) for i in range(3)
        ):
            raise ValueError("housing starts period requires three consecutive months")
        if self.total_dwellings != sum(int(point.value) for point in self.months):
            raise ValueError("housing starts period must sum the retained monthly counts")
        return self


class HousingStartsComparison(BaseModel):
    """Nationwide raw new dwelling counts over the same three months in each year."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    unit: Literal["dwellings"]
    latest: HousingStartsPeriod
    previous_year: HousingStartsPeriod | None
    year_on_year_pct: float | None

    @model_validator(mode="after")
    def same_period(self) -> Self:
        if self.previous_year is not None and self.previous_year.months[0].observed_at != (
            add_months_clamped(self.latest.months[0].observed_at, -12)
        ):
            raise ValueError("housing starts comparison must use the same period a year earlier")
        if self.year_on_year_pct != _percent_change(
            self.latest.total_dwellings,
            self.previous_year.total_dwellings if self.previous_year is not None else None,
        ):
            raise ValueError("housing starts year-on-year must follow the same-period totals")
        return self


type ExistingHousingVolumePeriod = Annotated[
    tuple[MarketPoint, ...], Field(min_length=3, max_length=3)
]


class ExistingHousingVolumeSeries(BaseModel):
    """One index's same-edition three-month mean compared with a year earlier."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    series_id: ExistingHousingSeriesId
    latest: ExistingHousingVolumePeriod | None
    previous_year: ExistingHousingVolumePeriod | None
    year_on_year_pct: float | None


class ExistingHousingVolumeComparison(BaseModel):
    """One retained MLIT workbook edition, never prices or newly constructed dwellings."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    source_id: Literal["mlit-existing-housing-volume"]
    unit: Literal["index_2010_average_100_seasonally_adjusted"]
    published_on: date
    received_at: AwareDatetime
    source_url: Annotated[
        str, Field(pattern=r"^https://www\.mlit\.go\.jp/totikensangyo/content/\d+\.xlsx$")
    ]
    body_sha256: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
    landing_sha256: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
    latest_month: date
    series: tuple[ExistingHousingVolumeSeries, ...]

    @model_validator(mode="after")
    def same_edition_and_periods(self) -> Self:
        if (
            self.latest_month.day != 1
            or self.latest_month >= self.published_on.replace(day=1)
            or self.published_on > self.received_at.astimezone(JST).date()
            or tuple(item.series_id for item in self.series) != _EXISTING_HOUSING_SERIES
        ):
            raise ValueError("existing housing volume requires one dated edition and three series")
        for item in self.series:
            for period, end in (
                (item.latest, self.latest_month),
                (item.previous_year, add_months_clamped(self.latest_month, -12)),
            ):
                if period is not None and (
                    tuple(point.observed_at for point in period) != _three_months(end)
                    or any(
                        point.value < 0 or point.received_at != self.received_at for point in period
                    )
                ):
                    raise ValueError("existing housing volume months differ from their edition")
            if item.year_on_year_pct != _existing_housing_change(item.latest, item.previous_year):
                raise ValueError("existing housing volume requires same-period index means")
        return self

    def all_points(self) -> tuple[MarketPoint, ...]:
        return tuple(
            point
            for item in self.series
            for period in (item.latest, item.previous_year)
            if period is not None
            for point in period
        )


def _three_months(end: date) -> tuple[date, ...]:
    return tuple(add_months_clamped(end, offset) for offset in (-2, -1, 0))


def _existing_housing_change(
    latest: ExistingHousingVolumePeriod | None, previous: ExistingHousingVolumePeriod | None
) -> float | None:
    if latest is None or previous is None:
        return None
    # Both period means divide by three; the ratio uses the unrounded native values.
    return _percent_change(
        sum(point.value for point in latest), sum(point.value for point in previous)
    )


def _existing_housing_comparison(document: Mapping[str, object]) -> ExistingHousingVolumeComparison:
    """Reduce the existing exact workbook reader's output, not a second XLSX parser."""
    latest_month = date.fromisoformat(str(document["latest_month"]))
    prior_month = add_months_clamped(latest_month, -12)
    months = {*_three_months(latest_month), *_three_months(prior_month)}
    by_series: dict[str, dict[date, MarketPoint]] = {}
    rows = document["points"]
    if not isinstance(rows, list):
        raise ValueError("existing housing volume receipt has no monthly points")
    for row in rows:
        day = date.fromisoformat(row["observed_month"])
        if day in months and row["index"] is not None:
            by_series.setdefault(row["series_id"], {})[day] = MarketPoint.model_validate(
                {"observed_at": day, "value": row["index"], "received_at": document["received_at"]}
            )

    def period(points: Mapping[date, MarketPoint], end: date) -> ExistingHousingVolumePeriod | None:
        days = _three_months(end)
        return tuple(points[day] for day in days) if all(day in points for day in days) else None

    series = []
    for series_id in _EXISTING_HOUSING_SERIES:
        available = by_series.get(series_id, {})
        latest, previous = period(available, latest_month), period(available, prior_month)
        series.append(
            ExistingHousingVolumeSeries(
                series_id=series_id,
                latest=latest,
                previous_year=previous,
                year_on_year_pct=_existing_housing_change(latest, previous),
            )
        )
    return ExistingHousingVolumeComparison.model_validate(
        {
            **{
                key: document[key]
                for key in (
                    "source_id",
                    "unit",
                    "published_on",
                    "received_at",
                    "source_url",
                    "body_sha256",
                    "landing_sha256",
                    "latest_month",
                )
            },
            "series": series,
        }
    )


def _percent_change(latest: float, previous: float | None) -> float | None:
    return 100 * (latest / previous - 1) if previous is not None and previous > 0 else None


class ResidentialPriceComparison(BaseModel):
    """BIS nationwide nominal residential property index, not transaction volume."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    unit: Literal["nominal_index_2010_100"]
    latest: MarketPoint
    previous_year: MarketPoint | None
    year_on_year_pct: float | None

    @model_validator(mode="after")
    def same_quarter(self) -> Self:
        for point in (self.latest, self.previous_year):
            if point is not None and (
                point.observed_at < _PROPERTY_BASIS_START
                or point.observed_at.day != 1
                or point.observed_at.month not in (1, 4, 7, 10)
                or point.value <= 0
            ):
                raise ValueError("residential prices require the same modern quarterly index")
        _require_previous_year(self.latest, self.previous_year)
        if self.year_on_year_pct != _percent_change(
            self.latest.value, self.previous_year.value if self.previous_year is not None else None
        ):
            raise ValueError("residential prices require a same-quarter year-on-year change")
        return self


class UsRealPersonalAmountComparison(BaseModel):
    """BEA real personal amounts, monthly chained 2017 dollar annual rate."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    unit: Literal["real_billions_2017_usd_saar"]
    collection_checked_at: AwareDatetime
    collection_sha256: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
    latest: MarketPoint
    previous_year: MarketPoint | None
    year_on_year_pct: float | None

    @model_validator(mode="after")
    def same_month_and_edition(self) -> Self:
        for point in (self.latest, self.previous_year):
            if point is not None and (point.observed_at.day != 1 or point.value <= 0):
                raise ValueError("US real personal amount requires positive monthly values")
        _require_previous_year(self.latest, self.previous_year)
        if any(
            point.received_at > self.collection_checked_at
            for point in (self.latest, self.previous_year)
            if point is not None
        ):
            raise ValueError("US real personal amount receipt is after its complete confirmation")
        if self.year_on_year_pct != _percent_change(
            self.latest.value, self.previous_year.value if self.previous_year is not None else None
        ):
            raise ValueError("US real personal amount requires a same-month year-on-year change")
        return self


class UsRealConsumptionComparison(UsRealPersonalAmountComparison):
    """BEA real personal consumption, monthly chained 2017 dollar annual rate."""


class UsRealDisposableIncomeComparison(UsRealPersonalAmountComparison):
    """BEA real disposable personal income, not median or nominal household income."""


class NewLongTermLoanRateComparison(BaseModel):
    """BOJ weighted average annual rate of new long-term loans, not issuer debt costs."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    unit: Literal["annual_percent"]
    latest: MarketPoint
    previous_year: MarketPoint | None
    year_on_year_pp: float | None

    @model_validator(mode="after")
    def same_month(self) -> Self:
        if any(
            point.observed_at.day != 1
            for point in (self.latest, self.previous_year)
            if point is not None
        ):
            raise ValueError("new long-term loan rates require monthly observations")
        _require_previous_year(self.latest, self.previous_year)
        if self.year_on_year_pp != _rate_change(self.latest, self.previous_year):
            raise ValueError("loan rates require a year-on-year percentage-point difference")
        return self


def _require_previous_year(latest: MarketPoint, previous: MarketPoint | None) -> None:
    if previous is not None and previous.observed_at != add_months_clamped(latest.observed_at, -12):
        raise ValueError("market comparison requires the same period a year earlier")


def _rate_change(latest: MarketPoint, previous: MarketPoint | None) -> float | None:
    return latest.value - previous.value if previous is not None else None


class CreditConditionSeries(BaseModel):
    """Actual retained loan rates or survey net responses, not issuer credit costs."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    series_id: CreditConditionSeriesId
    unit: Literal["annual_percent", "percentage_points"]
    latest: MarketPoint | None
    comparison: MarketPoint | None
    comparison_months: Literal[3, 12]
    change_pp: float | None
    collection_checked_at: AwareDatetime | None
    collection_sha256: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")] | None

    @model_validator(mode="after")
    def coherent_periods(self) -> Self:
        rate = self.series_id in _STOCK_LOAN_SOURCES
        sloos = self.series_id == "fred-drtscilm"
        if self.unit != ("annual_percent" if rate else "percentage_points") or (
            self.comparison_months != (3 if sloos else 12)
        ):
            raise ValueError("credit condition unit or comparison period differs")
        if (self.collection_checked_at is None) != (self.collection_sha256 is None) or (
            not sloos and self.collection_checked_at is not None
        ):
            raise ValueError("credit condition collection confirmation differs")
        for point in (self.latest, self.comparison):
            if point is None:
                continue
            month = point.observed_at.month
            if (
                point.observed_at.day != 1
                or (
                    not rate
                    and (
                        month not in ((1, 4, 7, 10) if sloos else (3, 6, 9, 12))
                        or not -100 <= point.value <= 100
                    )
                )
                or (
                    self.collection_checked_at is not None
                    and point.received_at > self.collection_checked_at
                )
            ):
                raise ValueError("credit condition observation basis differs")
        if self.latest is None:
            if self.comparison is not None or self.change_pp is not None:
                raise ValueError("missing credit condition cannot have a comparison")
            return self
        if self.comparison is not None and (
            self.comparison.observed_at
            != add_months_clamped(self.latest.observed_at, -self.comparison_months)
            or (
                sloos
                and self.collection_checked_at is None
                and self.comparison.received_at != self.latest.received_at
            )
        ):
            raise ValueError("credit condition comparison must have the stated period and receipt")
        if self.change_pp != _rate_change(self.latest, self.comparison):
            raise ValueError("credit condition difference must be in percentage points")
        return self


class CommonLoanRates(BaseModel):
    """Compare the same retained loan observation month; never subtract another month."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    unit: Literal["annual_percent"]
    new_long_term: MarketPoint
    stock_long_term: MarketPoint
    stock_short_term: MarketPoint | None
    new_minus_stock_long_pp: float

    @model_validator(mode="after")
    def same_month(self) -> Self:
        if (
            self.new_long_term.observed_at.day != 1
            or self.stock_long_term.observed_at != self.new_long_term.observed_at
            or (
                self.stock_short_term is not None
                and self.stock_short_term.observed_at != self.new_long_term.observed_at
            )
            or self.new_minus_stock_long_pp != self.new_long_term.value - self.stock_long_term.value
        ):
            raise ValueError("loan rate gap must compare the same month")
        return self

    def all_points(self) -> tuple[MarketPoint, ...]:
        return tuple(
            point
            for point in (self.new_long_term, self.stock_long_term, self.stock_short_term)
            if point is not None
        )


class CreditConditions(BaseModel):
    """Existing bank pricing and availability observations, never an investment signal."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    series: tuple[CreditConditionSeries, ...]
    common_loan_rates: CommonLoanRates | None

    @model_validator(mode="after")
    def exact_series(self) -> Self:
        if tuple(row.series_id for row in self.series) != tuple(
            item[0] for item in _CREDIT_SOURCES
        ) or not any(row.latest is not None for row in self.series):
            raise ValueError("credit conditions require the defined series and an observation")
        if self.common_loan_rates is not None:
            by_id = {row.series_id: row.latest for row in self.series}
            common_series: tuple[tuple[CreditConditionSeriesId, MarketPoint | None], ...] = (
                ("boj-stock-short-loan-rate", self.common_loan_rates.stock_short_term),
                ("boj-stock-long-loan-rate", self.common_loan_rates.stock_long_term),
            )
            for series_id, point in common_series:
                if point is None:
                    continue
                latest = by_id[series_id]
                if (
                    latest is None
                    or point.observed_at > latest.observed_at
                    or (point.observed_at == latest.observed_at and point != latest)
                ):
                    raise ValueError("common loan rate differs from its retained series")
        return self

    def all_points(self) -> tuple[MarketPoint, ...]:
        return (
            *(
                point
                for row in self.series
                for point in (row.latest, row.comparison)
                if point is not None
            ),
            *(self.common_loan_rates.all_points() if self.common_loan_rates else ()),
        )


class CapitalGoodsOrderPoint(MarketPoint):
    """The currently adopted native-record gzip row, not original HTTP bytes."""

    adopted_payload_sha256: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
    checked_at: AwareDatetime | None

    @model_validator(mode="after")
    def monthly_receipt(self) -> Self:
        if (
            self.observed_at.day != 1
            or self.value <= 0
            or (self.checked_at is not None and self.checked_at < self.received_at)
        ):
            raise ValueError(
                "capital goods orders require positive monthly values and valid clocks"
            )
        return self


class CapitalGoodsOrderSeries(BaseModel):
    """Nominal seasonally adjusted orders; each geography has a distinct scope/unit."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    series_id: CapitalGoodsOrderSeriesId
    source_id: CapitalGoodsOrderSourceId
    unit: CapitalGoodsOrderUnit
    latest: CapitalGoodsOrderPoint | None
    previous_month: CapitalGoodsOrderPoint | None
    previous_year: CapitalGoodsOrderPoint | None
    month_on_month_pct: float | None
    year_on_year_pct: float | None

    @model_validator(mode="after")
    def same_series_periods(self) -> Self:
        if (self.series_id, self.source_id, self.unit) not in {
            (series, source, unit) for series, source, _, _, unit in _CAPITAL_GOODS_ORDER_SOURCES
        }:
            raise ValueError("capital goods order source or unit differs")
        if self.latest is None:
            if (
                self.all_points()
                or self.month_on_month_pct is not None
                or self.year_on_year_pct is not None
            ):
                raise ValueError("missing orders cannot have comparisons")
            return self
        for months, point, change in (
            (1, self.previous_month, self.month_on_month_pct),
            (12, self.previous_year, self.year_on_year_pct),
        ):
            if (
                point is not None
                and point.observed_at != add_months_clamped(self.latest.observed_at, -months)
            ) or change != _percent_change(self.latest.value, point.value if point else None):
                raise ValueError("capital goods orders comparison differs from its actual period")
        return self

    def all_points(self) -> tuple[CapitalGoodsOrderPoint, ...]:
        return tuple(
            point
            for point in (self.latest, self.previous_month, self.previous_year)
            if point is not None
        )


class RenovationOrdersSeries(BaseModel):
    """Quarterly nominal orders for one work and client category."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    series_id: RenovationOrdersSeriesId
    latest: MarketPoint | None
    previous_year: MarketPoint | None
    year_on_year_pct: float | None


class RenovationOrdersComparison(BaseModel):
    """Same-quarter orders from the four retained MLIT series."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    unit: Literal["nominal_oku_yen"]
    latest_quarter: date
    series: tuple[RenovationOrdersSeries, ...]

    @model_validator(mode="after")
    def same_quarter(self) -> Self:
        if (
            self.latest_quarter.day != 1
            or self.latest_quarter.month not in (1, 4, 7, 10)
            or tuple(item.series_id for item in self.series)
            != tuple(source_id for source_id, _, _ in _RENOVATION_SERIES)
            or not any(item.latest is not None for item in self.series)
        ):
            raise ValueError("renovation orders require one quarter and four series")
        prior = add_months_clamped(self.latest_quarter, -12)
        for item in self.series:
            for point, day in (
                (item.latest, self.latest_quarter),
                (item.previous_year, prior),
            ):
                if point is not None and (point.observed_at != day or point.value < 0):
                    raise ValueError("renovation orders require same-quarter nominal amounts")
            change = (
                _percent_change(
                    item.latest.value,
                    item.previous_year.value if item.previous_year else None,
                )
                if item.latest is not None
                else None
            )
            if item.year_on_year_pct != change:
                raise ValueError("renovation orders change must follow the retained amounts")
        return self

    def all_points(self) -> tuple[MarketPoint, ...]:
        return tuple(
            point
            for item in self.series
            for point in (item.latest, item.previous_year)
            if point is not None
        )


def _delinquency_year_change(
    points: Sequence[MarketPoint], *, collection_checked_at: datetime | None = None
) -> float | None:
    if not points:
        return None
    latest = points[-1]
    prior_quarter = add_months_clamped(latest.observed_at, -12)
    prior = next(
        (
            point
            for point in points
            if point.observed_at == prior_quarter
            and (collection_checked_at is not None or point.received_at == latest.received_at)
        ),
        None,
    )
    if prior is None:
        return None
    # The source's decimal values determine the difference before display rounding.
    return float(Decimal(str(latest.value)) - Decimal(str(prior.value)))


class UsBankDelinquencySeries(BaseModel):
    """Quarter-end loan delinquency rates; year-on-year in one verified edition."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    series_id: UsBankDelinquencySeriesId
    points: Annotated[tuple[MarketPoint, ...], Field(max_length=8)]
    year_on_year_pp: float | None
    collection_checked_at: AwareDatetime | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    collection_sha256: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def ordered_quarters(self) -> Self:
        days = tuple(point.observed_at for point in self.points)
        if (
            days != tuple(sorted(set(days)))
            or any(
                point.observed_at.day != 1
                or point.observed_at.month not in (1, 4, 7, 10)
                or not 0 <= point.value <= 100
                for point in self.points
            )
            or (days and days[0] < add_months_clamped(days[-1], -21))
        ):
            raise ValueError("US bank delinquency requires ordered quarterly percentages")
        checked_at = self.collection_checked_at
        if (checked_at is None) != (self.collection_sha256 is None) or (
            checked_at is not None and any(point.received_at > checked_at for point in self.points)
        ):
            raise ValueError("US bank delinquency requires its complete confirmation proof")
        if self.year_on_year_pp != _delinquency_year_change(
            self.points, collection_checked_at=checked_at
        ):
            raise ValueError(
                "US bank delinquency change requires a same-edition prior-year quarter"
            )
        return self


class UsBankDelinquencyObservation(BaseModel):
    """Separate US bank business and credit card balances, not issuer or private-credit risk."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    unit: Literal["percent"]
    series: tuple[UsBankDelinquencySeries, ...]

    @model_validator(mode="after")
    def fixed_series(self) -> Self:
        if tuple(item.series_id for item in self.series) != tuple(
            source_id for source_id, _ in _US_BANK_DELINQUENCY_SERIES
        ):
            raise ValueError("US bank delinquency requires the two defined loan series")
        points = self.all_points()
        if not points or min(point.observed_at for point in points) < add_months_clamped(
            max(point.observed_at for point in points), -21
        ):
            raise ValueError(
                "US bank delinquency requires a shared eight-quarter observation window"
            )
        return self

    def all_points(self) -> tuple[MarketPoint, ...]:
        return tuple(point for item in self.series for point in item.points)


class MarketObservation(BaseModel):
    """Fixed current economic store projection; not a point-in-time reconstruction."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    as_of: date
    economic_sha256: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
    series: tuple[MarketSeries, ...]
    household_consumption: HouseholdConsumptionComparison | None
    housing_starts: HousingStartsComparison | None
    existing_housing_volume: ExistingHousingVolumeComparison | None
    residential_price: ResidentialPriceComparison | None
    new_long_term_loan_rate: NewLongTermLoanRateComparison | None
    us_real_consumption: UsRealConsumptionComparison | None
    us_real_disposable_income: UsRealDisposableIncomeComparison | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    renovation_orders: RenovationOrdersComparison | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    us_bank_delinquency: UsBankDelinquencyObservation | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    credit_conditions: CreditConditions | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    capital_goods_orders: tuple[CapitalGoodsOrderSeries, ...] = Field(
        default=(), exclude_if=lambda rows: not rows
    )
    wage_purchasing_power: WagePurchasingPower | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def fixed_series(self) -> Self:
        if tuple((item.series_id, item.unit) for item in self.series) != _SERIES:
            raise ValueError("market observations require the defined series and units")
        if self.household_consumption is not None and self.household_consumption != (
            _consumption_comparison(
                next(item for item in self.series if item.series_id == "jp.real_consumption"),
                self.household_consumption.household,
                as_of=self.as_of,
            )
        ):
            raise ValueError("consumption comparison differs from shared actual months")
        if self.wage_purchasing_power is not None:
            wage = self.wage_purchasing_power
            real = next(item for item in self.series if item.series_id == "jp.real_wage_index")
            if (
                add_months_clamped(wage.period_month, 1) > self.as_of
                or wage.real_latest not in real.points
                or any(
                    point.received_at.astimezone(JST).date() > self.as_of
                    for point in wage.all_points()
                )
                or wage.recent_real_change
                != _recent_real_wage_change(real, end=wage.period_month, as_of=self.as_of)
            ):
                raise ValueError("wage comparison differs from retained actual real-wage months")
        if self.us_real_disposable_income is not None and (
            self.us_real_disposable_income.latest.observed_at >= self.as_of.replace(day=1)
            or self.us_real_disposable_income.collection_checked_at.astimezone(JST).date()
            > self.as_of
        ):
            raise ValueError("real disposable income requires a received completed month")
        if any(point.observed_at > self.as_of for point in self.all_points()):
            raise ValueError("market observation is after its observation cutoff")
        if self.housing_starts is not None and self.housing_starts.latest.months[
            -1
        ].observed_at >= self.as_of.replace(day=1):
            raise ValueError("housing starts can only compare completed calendar months")
        if (
            self.existing_housing_volume is not None
            and self.existing_housing_volume.received_at.astimezone(JST).date() > self.as_of
        ):
            raise ValueError("existing housing volume receipt is after its observation date")
        if self.renovation_orders is not None and (
            add_months_clamped(self.renovation_orders.latest_quarter, 3) > self.as_of
            or any(
                point.received_at.astimezone(JST).date() > self.as_of
                for point in self.renovation_orders.all_points()
            )
        ):
            raise ValueError("renovation orders require a completed and received quarter")
        if self.us_bank_delinquency is not None and any(
            add_months_clamped(point.observed_at, 3) > self.as_of
            or point.received_at.astimezone(JST).date() > self.as_of
            for point in self.us_bank_delinquency.all_points()
        ):
            raise ValueError("US bank delinquency requires completed and received quarters")
        if self.us_bank_delinquency is not None and any(
            item.collection_checked_at is not None
            and item.collection_checked_at.astimezone(JST).date() > self.as_of
            for item in self.us_bank_delinquency.series
        ):
            raise ValueError("US bank delinquency confirmation is after its observation cutoff")
        if self.credit_conditions is not None:
            credit = self.credit_conditions
            if any(
                point.received_at.astimezone(JST).date() > self.as_of
                for point in credit.all_points()
            ) or any(
                row.collection_checked_at is not None
                and row.collection_checked_at.astimezone(JST).date() > self.as_of
                for row in credit.series
            ):
                raise ValueError("credit conditions require receipts by the observation date")
            if credit.common_loan_rates is not None:
                common_new = credit.common_loan_rates.new_long_term
                comparison = self.new_long_term_loan_rate
                if (
                    comparison is None
                    or common_new.observed_at > comparison.latest.observed_at
                    or (
                        common_new.observed_at == comparison.latest.observed_at
                        and common_new != comparison.latest
                    )
                ):
                    raise ValueError("common loan rate differs from retained new long-term loans")
        if self.capital_goods_orders and (
            tuple(row.series_id for row in self.capital_goods_orders)
            != tuple(item[0] for item in _CAPITAL_GOODS_ORDER_SOURCES)
            or not any(row.latest is not None for row in self.capital_goods_orders)
            or any(
                add_months_clamped(point.observed_at, 1) > self.as_of
                or point.received_at.astimezone(JST).date() > self.as_of
                or (
                    point.checked_at is not None
                    and point.checked_at.astimezone(JST).date() > self.as_of
                )
                for row in self.capital_goods_orders
                for point in row.all_points()
            )
        ):
            raise ValueError(
                "capital goods orders require defined series and received completed months"
            )
        return self

    def confirmation_clocks(self) -> tuple[datetime, ...]:
        """Receipt clocks beyond individual observation rows, shared by both views."""
        clocks = []
        if self.existing_housing_volume is not None:
            clocks.append(self.existing_housing_volume.received_at)
        for comparison in (self.us_real_consumption, self.us_real_disposable_income):
            if comparison is not None:
                clocks.append(comparison.collection_checked_at)
        for observation in (self.us_bank_delinquency, self.credit_conditions):
            if observation is not None:
                clocks.extend(
                    row.collection_checked_at
                    for row in observation.series
                    if row.collection_checked_at is not None
                )
        clocks.extend(
            point.checked_at
            for row in self.capital_goods_orders
            for point in row.all_points()
            if point.checked_at is not None
        )
        return tuple(clocks)

    def all_points(self) -> tuple[MarketPoint, ...]:
        housing_periods = (
            (self.housing_starts.latest, self.housing_starts.previous_year)
            if self.housing_starts is not None
            else ()
        )
        return (
            *(point for item in self.series for point in item.points),
            *(self.household_consumption.household.points if self.household_consumption else ()),
            *(point for period in housing_periods if period is not None for point in period.months),
            *(self.existing_housing_volume.all_points() if self.existing_housing_volume else ()),
            *(self.renovation_orders.all_points() if self.renovation_orders else ()),
            *(self.us_bank_delinquency.all_points() if self.us_bank_delinquency else ()),
            *(self.credit_conditions.all_points() if self.credit_conditions else ()),
            *(point for row in self.capital_goods_orders for point in row.all_points()),
            *(self.wage_purchasing_power.all_points() if self.wage_purchasing_power else ()),
            *(
                point
                for comparison in (
                    self.residential_price,
                    self.new_long_term_loan_rate,
                    self.us_real_consumption,
                    self.us_real_disposable_income,
                )
                if comparison is not None
                for point in (comparison.latest, comparison.previous_year)
                if point is not None
            ),
        )


def _renovation_orders(
    connection: sqlite3.Connection,
    sources: Mapping[str, SourceDefinition],
    *,
    as_of: date,
) -> RenovationOrdersComparison | None:
    """Read the registered quarterly cells without substituting an older quarter."""

    quarter = date(as_of.year, (as_of.month - 1) // 3 * 3 + 1, 1)
    end = add_months_clamped(quarter, -3)
    start = add_months_clamped(end, -21)
    by_series: dict[RenovationOrdersSeriesId, dict[date, MarketPoint]] = {}
    observed_quarters: set[date] = set()
    for source_id, work, client in _RENOVATION_SERIES:
        source = sources[source_id]
        if (source.provider, source.frequency, source.provider_series_id) != (
            "estat",
            "quarterly",
            f"0003360930?cdCat01={work}&cdCat02={client}&cdTab=150",
        ):
            raise ValueError("renovation orders source definition differs")
        records: dict[date, Sequence[Mapping[str, object]]] = {}
        receipts: dict[date, datetime] = {}
        for snapshot in read_snapshots(connection, start, end, source_id=source_id):
            native_rows = snapshot.records
            # Native scoped acquisition also retains empty calendar days. Only
            # actual quarter cells (including an explicit missing value) date
            # the observation; an empty day is not a quarterly print.
            if not native_rows:
                continue
            day = snapshot.observed_at
            if day.day != 1 or day.month not in (1, 4, 7, 10):
                raise ValueError("renovation orders require calendar quarters")
            expected = {
                "@tab": "150",
                "@cat01": work,
                "@cat02": client,
                "@unit": "億円",
                "@time": f"{day.year}00{day.month:02d}{day.month + 2:02d}",
            }
            if any(row.get(key) != value for row in native_rows for key, value in expected.items()):
                raise ValueError("renovation orders native series identity differs")
            records[day] = native_rows
            receipts[day] = snapshot.fetched_at
        observed_quarters.update(records)
        by_series[source_id] = {
            day: MarketPoint(observed_at=day, value=value, received_at=receipts[day])
            for day, value in estat_values(records).items()
        }
    if not observed_quarters:
        return None
    latest_quarter = max(observed_quarters)
    previous_quarter = add_months_clamped(latest_quarter, -12)
    rows = []
    for source_id, _, _ in _RENOVATION_SERIES:
        points = by_series[source_id]
        latest, previous = points.get(latest_quarter), points.get(previous_quarter)
        rows.append(
            RenovationOrdersSeries(
                series_id=source_id,
                latest=latest,
                previous_year=previous,
                year_on_year_pct=(
                    _percent_change(latest.value, previous.value if previous else None)
                    if latest is not None
                    else None
                ),
            )
        )
    if not any(item.latest is not None for item in rows):
        return None
    return RenovationOrdersComparison(
        unit="nominal_oku_yen", latest_quarter=latest_quarter, series=tuple(rows)
    )


def _estat_market_points(
    connection: sqlite3.Connection,
    source_id: str,
    start: date,
    end: date,
    *,
    expected_unit: str,
    label: str,
    expected_identity: Mapping[str, str] | None = None,
) -> tuple[MarketPoint, ...]:
    snapshots = tuple(read_snapshots(connection, start, end, source_id=source_id))
    records = {snapshot.observed_at: snapshot.records for snapshot in snapshots}
    for rows in records.values():
        for row in rows:
            if row.get("@isProvisional") != "0":
                continue
            if row.get("@unit") != expected_unit:
                raise ValueError(f"{label} unit changed")
            if expected_identity is not None and any(
                row.get(key) != value for key, value in expected_identity.items()
            ):
                raise ValueError(f"{label} native series identity differs")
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


def _housing_period(points: Sequence[MarketPoint], *, end: date) -> HousingStartsPeriod | None:
    by_month = {point.observed_at: point for point in points}
    dates = tuple(add_months_clamped(end, offset) for offset in (-2, -1, 0))
    if any(day not in by_month for day in dates):
        return None
    months = (by_month[dates[0]], by_month[dates[1]], by_month[dates[2]])
    return HousingStartsPeriod(months=months, total_dwellings=sum(int(p.value) for p in months))


def _monthly_tail(rows: Sequence[ObservationRecord], *, first: date) -> tuple[MarketPoint, ...]:
    tails: dict[date, MarketPoint] = {}
    for row in rows:
        month = row.observed_at.replace(day=1)
        if month >= first and row.vintage_at is not None:
            tails[month] = MarketPoint(
                observed_at=row.observed_at, value=row.value, received_at=row.vintage_at
            )
    return tuple(tails[key] for key in sorted(tails))


def _wage_purchasing_power(
    read: ObservationReader, real: MarketSeries, *, as_of: date
) -> WagePurchasingPower | None:
    """Use the registered final monthly wage readings; do not deflate with headline CPI."""
    if not real.points:
        return None
    complete = add_months_clamped(as_of.replace(day=1), -1)
    first = add_months_clamped(complete, -23)

    def eligible(points: Sequence[MarketPoint]) -> dict[date, MarketPoint]:
        return {
            point.observed_at: point
            for point in points
            if point.observed_at.day == 1
            and point.observed_at <= complete
            and point.received_at.astimezone(JST).date() <= as_of
        }

    nominal = eligible(_monthly_tail(read("jp.nominal_wage_index", first, complete), first=first))
    actual_real = eligible(real.points)
    common = max(nominal.keys() & actual_real.keys(), default=None)
    if common is None:
        return None
    prior = add_months_clamped(common, -12)
    nominal_prior = nominal.get(prior)
    real_prior = eligible(_monthly_tail(read("jp.real_wage_index", prior, prior), first=prior)).get(
        prior
    )
    return WagePurchasingPower(
        period_month=common,
        nominal_latest=nominal[common],
        nominal_previous_year=nominal_prior,
        nominal_yoy_pct=_percent_change(
            nominal[common].value, nominal_prior.value if nominal_prior else None
        ),
        real_latest=actual_real[common],
        real_previous_year=real_prior,
        real_yoy_pct=_percent_change(
            actual_real[common].value, real_prior.value if real_prior else None
        ),
        recent_real_change=_recent_real_wage_change(real, end=common, as_of=as_of),
    )


def _native_market_points(
    connection: sqlite3.Connection,
    source: SourceDefinition,
    *,
    provider: str,
    code: str,
    frequency: str,
    unit: str,
    as_of: date,
    geography: str = "JP",
    lower_bound: date | None = None,
    expected_boj_unit: str | None = None,
) -> tuple[MarketPoint, ...]:
    """Read a named retained source using the same native interpreter as L2."""
    if (source.provider, source.provider_series_id, source.frequency) != (
        provider,
        code,
        frequency,
    ):
        raise ValueError("market observation source definition differs")
    # The latest quarter/month can be delayed; bound the read without filling gaps.
    first = add_months_clamped(as_of.replace(day=1), -23)
    if lower_bound is not None:
        first = max(first, lower_bound)
    if first > as_of:
        return ()
    definition = SeriesDefinition(
        series_id=source.source_id,
        name=source.source_id,
        category="strategy",
        geography=geography,
        frequency=frequency,
        unit=unit,
        provider=provider,
        reading_key=code,
        source_id=source.source_id,
        source_url=source.source_url,
    )
    return tuple(
        MarketPoint(observed_at=row.observed_at, value=row.value, received_at=row.vintage_at)
        for row in read_native_series(
            connection, definition, start=first, end=as_of, expected_boj_unit=expected_boj_unit
        )
        if row.vintage_at is not None
    )


def _period_pair(
    points: tuple[MarketPoint, ...], *, months: int = 12
) -> tuple[MarketPoint, MarketPoint | None] | None:
    if not points:
        return None
    latest = points[-1]
    prior_day = add_months_clamped(latest.observed_at, -months)
    return latest, next((point for point in points if point.observed_at == prior_day), None)


def _year_pair(
    connection: sqlite3.Connection,
    source: SourceDefinition,
    *,
    provider: str,
    code: str,
    frequency: str,
    unit: str,
    as_of: date,
    geography: str = "JP",
    lower_bound: date | None = None,
    expected_boj_unit: str | None = None,
) -> tuple[MarketPoint, MarketPoint | None] | None:
    return _period_pair(
        _native_market_points(
            connection,
            source,
            provider=provider,
            code=code,
            frequency=frequency,
            unit=unit,
            as_of=as_of,
            geography=geography,
            lower_bound=lower_bound,
            expected_boj_unit=expected_boj_unit,
        )
    )


def _credit_conditions(
    connection: sqlite3.Connection,
    sources: Mapping[str, SourceDefinition],
    *,
    as_of: date,
    new_loan_points: tuple[MarketPoint, ...],
) -> CreditConditions | None:
    by_series: dict[CreditConditionSeriesId, dict[date, MarketPoint]] = {}
    rows = []
    for series_id, provider, code, frequency, boj_unit in _CREDIT_SOURCES:
        rate = series_id in _STOCK_LOAN_SOURCES
        sloos = series_id == "fred-drtscilm"
        points = _native_market_points(
            connection,
            sources[series_id],
            provider=provider,
            code=code,
            frequency=frequency,
            unit="percent" if rate or sloos else "pt",
            as_of=as_of,
            geography="US" if sloos else "JP",
            expected_boj_unit=boj_unit,
        )
        points = tuple(
            point for point in points if point.received_at.astimezone(JST).date() <= as_of
        )
        by_series[series_id] = {point.observed_at: point for point in points}
        months: Literal[3, 12] = 3 if sloos else 12
        pair = _period_pair(points, months=months)
        latest, comparison = pair if pair is not None else (None, None)
        confirmed_at = None
        digest = None
        if sloos and latest is not None:
            # A current complete CSV confirmation preserves comparisons even when
            # retained values were last physically changed in different responses.
            confirmation = connection.execute(
                "SELECT checked_at,content_sha256 FROM economic_source_collection_confirmations "
                "WHERE source_id=?",
                (series_id,),
            ).fetchone()
            if confirmation is not None:
                validate_collection_confirmations(connection, source_ids=frozenset({series_id}))
                checked_at = datetime.fromisoformat(confirmation[0])
                if checked_at.astimezone(JST).date() <= as_of:
                    confirmed_at, digest = checked_at, confirmation[1]
            if (
                confirmed_at is None
                and comparison is not None
                and (comparison.received_at != latest.received_at)
            ):
                comparison = None
        rows.append(
            CreditConditionSeries(
                series_id=series_id,
                unit="annual_percent" if rate else "percentage_points",
                latest=latest,
                comparison=comparison,
                comparison_months=months,
                change_pp=_rate_change(latest, comparison) if latest is not None else None,
                collection_checked_at=confirmed_at,
                collection_sha256=digest,
            )
        )
    if not any(row.latest is not None for row in rows):
        return None
    new_long = {
        point.observed_at: point
        for point in new_loan_points
        if point.received_at.astimezone(JST).date() <= as_of
    }
    stock_long = by_series["boj-stock-long-loan-rate"]
    stock_short = by_series["boj-stock-short-loan-rate"]
    common_month = max(new_long.keys() & stock_long.keys(), default=None)
    common = None
    if common_month is not None:
        new, existing = new_long[common_month], stock_long[common_month]
        common = CommonLoanRates(
            unit="annual_percent",
            new_long_term=new,
            stock_long_term=existing,
            stock_short_term=stock_short.get(common_month),
            new_minus_stock_long_pp=new.value - existing.value,
        )
    return CreditConditions(series=tuple(rows), common_loan_rates=common)


def _us_real_personal_amount[T: UsRealPersonalAmountComparison](
    connection: sqlite3.Connection,
    source: SourceDefinition,
    *,
    as_of: date,
    code: str,
    comparison_type: type[T],
) -> T | None:
    # FRED retains only changed physical payloads. The complete-response
    # confirmation is the shared edition, not equality of receive times.
    confirmation = connection.execute(
        "SELECT checked_at,content_sha256 FROM economic_source_collection_confirmations "
        "WHERE source_id=?",
        (source.source_id,),
    ).fetchone()
    if confirmation is None:
        return None
    validate_collection_confirmations(connection, source_ids=frozenset({source.source_id}))
    pair = _year_pair(
        connection,
        source,
        provider="fred_csv",
        code=code,
        frequency="monthly",
        unit="real_billions_2017_usd_saar",
        as_of=as_of,
        geography="US",
    )
    if pair is None:
        return None
    current, previous = pair
    return comparison_type(
        unit="real_billions_2017_usd_saar",
        collection_checked_at=datetime.fromisoformat(confirmation[0]),
        collection_sha256=confirmation[1],
        latest=current,
        previous_year=previous,
        year_on_year_pct=_percent_change(current.value, previous.value if previous else None),
    )


def _us_bank_delinquency(
    connection: sqlite3.Connection, sources: Mapping[str, SourceDefinition], *, as_of: date
) -> UsBankDelinquencyObservation | None:
    """Read the two research-only FRED series without extending the L2 registry."""
    quarter = date(as_of.year, (as_of.month - 1) // 3 * 3 + 1, 1)
    # One extra completed quarter allows for the normal reporting lag. Keep only
    # the eight-quarter window ending at the newest actual observed quarter.
    start = add_months_clamped(quarter, -27)
    end = add_months_clamped(quarter, -3)
    retained: dict[UsBankDelinquencySeriesId, tuple[MarketPoint, ...]] = {}
    confirmations: dict[UsBankDelinquencySeriesId, tuple[datetime, str]] = {}
    for source_id, code in _US_BANK_DELINQUENCY_SERIES:
        source = sources[source_id]
        if (source.provider, source.provider_series_id, source.frequency) != (
            "fred_csv",
            code,
            "quarterly",
        ):
            raise ValueError("US bank delinquency source definition differs")
        # FRED retains unchanged points at their original receipt clocks. A
        # verified complete response, not equality of those clocks, proves the edition.
        confirmation = connection.execute(
            "SELECT checked_at,content_sha256 FROM economic_source_collection_confirmations "
            "WHERE source_id=?",
            (source_id,),
        ).fetchone()
        if confirmation is not None:
            validate_collection_confirmations(connection, source_ids=frozenset({source_id}))
            checked_at = datetime.fromisoformat(confirmation[0])
            if checked_at.astimezone(JST).date() <= as_of:
                confirmations[source_id] = (checked_at, confirmation[1])
        definition = SeriesDefinition(
            series_id=source_id,
            name=source_id,
            category="strategy",
            geography="US",
            frequency="quarterly",
            unit="percent",
            provider=source.provider,
            reading_key=code,
            source_id=source_id,
            source_url=source.source_url,
        )
        retained[source_id] = tuple(
            MarketPoint(observed_at=row.observed_at, value=row.value, received_at=row.vintage_at)
            for row in read_native_series(connection, definition, start=start, end=end)
            if row.vintage_at is not None and row.vintage_at.astimezone(JST).date() <= as_of
        )
    latest = max(
        (point.observed_at for points in retained.values() for point in points),
        default=None,
    )
    if latest is None:
        return None
    first = add_months_clamped(latest, -21)
    series = []
    for source_id, points in retained.items():
        window = tuple(point for point in points if point.observed_at >= first)
        edition_at, digest = confirmations.get(source_id, (None, None)) if window else (None, None)
        series.append(
            UsBankDelinquencySeries(
                series_id=source_id,
                points=window,
                year_on_year_pp=_delinquency_year_change(window, collection_checked_at=edition_at),
                collection_checked_at=edition_at,
                collection_sha256=digest,
            )
        )
    return UsBankDelinquencyObservation(unit="percent", series=tuple(series))


def _capital_order_point(
    connection: sqlite3.Connection,
    source_id: CapitalGoodsOrderSourceId,
    value: ObservationRecord,
    *,
    as_of: date,
) -> CapitalGoodsOrderPoint | None:
    # The existing registered interpreter chooses the value. Bind only the
    # three needed months to their precise adopted native payload and clock.
    day = value.observed_at
    rows = tuple(read_snapshot_rows(connection, day, day, source_id=source_id))
    if len(rows) != 1:
        raise ValueError("capital goods orders lost the adopted source row")
    source, observed, fetched, count, payload, checked = rows[0]
    received = datetime.fromisoformat(fetched)
    checked_at = datetime.fromisoformat(checked) if checked is not None else None
    if (
        source != source_id
        or observed != day.isoformat()
        or received != value.vintage_at
        or received.utcoffset() is None
        or (checked_at is not None and checked_at.utcoffset() is None)
        or count != 1
    ):
        raise ValueError("capital goods orders native receipt differs")
    if checked_at is not None and checked_at.astimezone(JST).date() > as_of:
        return None  # Do not reconstruct an earlier adopted edition.
    records = decode_records(payload)
    if len(records) != 1:
        raise ValueError("capital goods orders require one native record")
    record = records[0]
    expected = (
        {
            "@cat01": "160",
            "@cat02": "100",
            "@tab": "100",
            "@unit": "100万円",
            "@time": f"{day.year}00{day.month:02d}{day.month:02d}",
        }
        if source_id == "estat-machinery-orders-core"
        else {"observation_date": day.isoformat()}
    )
    if any(record.get(key) != cell for key, cell in expected.items()):
        raise ValueError("capital goods orders native source coordinate or unit differs")
    digest = sha256(payload).hexdigest()
    if checked is not None:
        confirmation = connection.execute(
            "SELECT content_sha256 FROM economic_source_record_confirmations "
            "WHERE source_id=? AND observed_at=? AND checked_at=? AND adopted_fetched_at=?",
            (source_id, observed, checked, fetched),
        ).fetchone()
        if confirmation is None or confirmation[0] != digest:
            raise ValueError("capital goods orders confirmation differs from adopted row")
    return CapitalGoodsOrderPoint(
        observed_at=day,
        value=value.value,
        received_at=received,
        checked_at=checked_at,
        adopted_payload_sha256=digest,
    )


def _capital_goods_orders(
    connection: sqlite3.Connection,
    definitions: Mapping[str, SeriesDefinition],
    sources: Mapping[str, SourceDefinition],
    *,
    as_of: date,
) -> tuple[CapitalGoodsOrderSeries, ...]:
    start = add_months_clamped(as_of.replace(day=1), -23)
    end = add_months_clamped(as_of.replace(day=1), -1)
    result = []

    def point_at(
        source_id: CapitalGoodsOrderSourceId,
        values: Mapping[date, ObservationRecord],
        day: date,
    ) -> CapitalGoodsOrderPoint | None:
        value = values.get(day)
        return _capital_order_point(connection, source_id, value, as_of=as_of) if value else None

    for series_id, source_id, provider, code, unit in _CAPITAL_GOODS_ORDER_SOURCES:
        series, source = definitions[series_id], sources[source_id]
        if (
            series.source_id,
            series.provider,
            series.reading_key,
            series.frequency,
            series.unit,
        ) != (source_id, provider, code, "monthly", unit) or (
            source.provider,
            source.provider_series_id,
            source.frequency,
        ) != (provider, code, "monthly"):
            raise ValueError("capital goods orders registered source definition differs")
        values = {
            point.observed_at: point
            for point in read_native_series(connection, series, start=start, end=end)
            if point.vintage_at is not None and point.vintage_at.astimezone(JST).date() <= as_of
        }

        latest = point_at(source_id, values, max(values)) if values else None
        previous_month = (
            point_at(source_id, values, add_months_clamped(latest.observed_at, -1))
            if latest
            else None
        )
        previous_year = (
            point_at(source_id, values, add_months_clamped(latest.observed_at, -12))
            if latest
            else None
        )
        result.append(
            CapitalGoodsOrderSeries(
                series_id=series_id,
                source_id=source_id,
                unit=unit,
                latest=latest,
                previous_month=previous_month,
                previous_year=previous_year,
                month_on_month_pct=(
                    _percent_change(latest.value, previous_month.value if previous_month else None)
                    if latest
                    else None
                ),
                year_on_year_pct=(
                    _percent_change(latest.value, previous_year.value if previous_year else None)
                    if latest
                    else None
                ),
            )
        )
    return tuple(result) if any(row.latest is not None for row in result) else ()


def read_market_observation(path: Path, *, as_of: date) -> MarketObservation:
    """Reduce the retained, verified economic copy in one read-only transaction.

    The registered reader supplies consumption, labor, rates, credit and currency. Household demand,
    Housing, property, loan rates, SME finance and US bank delinquency include research-only L1.
    Use existing native interpreters without adding to the L2 registry or daily generation.
    """
    if not path.is_file():
        raise FileNotFoundError(path)
    first = add_months_clamped(as_of.replace(day=1), -11)
    definitions = load_definitions()
    sources = load_sources()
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
            monthly = definition.frequency == "monthly"
            start = add_months_clamped(first, -3) if monthly else first
            rows = tuple(read(series_id, start, as_of))
            window = (
                add_months_clamped(rows[-1].observed_at.replace(day=1), -11)
                if monthly and rows
                else first
            )
            series.append(
                MarketSeries(
                    series_id=series_id, unit=unit, points=_monthly_tail(rows, first=window)
                )
            )

        real_wage = next(item for item in series if item.series_id == "jp.real_wage_index")
        wage_purchasing_power = _wage_purchasing_power(read, real_wage, as_of=as_of)
        activity = next(item for item in series if item.series_id == "jp.real_consumption")
        household_comparison = None
        if activity.points:
            household_source = sources[_HOUSEHOLD_SOURCE]
            if (
                household_source.provider,
                household_source.provider_series_id,
                household_source.frequency,
            ) != ("estat_dashboard", _HOUSEHOLD_CODE, "monthly") or source_url_selectors(
                household_source
            ) != {
                "Lang": "JP",
                "IndicatorCode": _HOUSEHOLD_CODE,
                "Cycle": "1",
                "IsSeasonalAdjustment": "2",
                "RegionCode": "00000",
            }:
                raise ValueError("household consumption source definition differs")
            end = activity.points[-1].observed_at
            household = MarketSeries(
                series_id=_HOUSEHOLD_SOURCE,
                unit="index",
                points=_estat_market_points(
                    connection,
                    _HOUSEHOLD_SOURCE,
                    add_months_clamped(end, -11),
                    end,
                    expected_unit="000",
                    label="household consumption",
                    expected_identity=_HOUSEHOLD_NATIVE_IDENTITY,
                ),
            )
            household_comparison = _consumption_comparison(activity, household, as_of=as_of)

        def housing_points(start: date, end: date) -> tuple[MarketPoint, ...]:
            return _estat_market_points(
                connection, _HOUSING_SOURCE, start, end, expected_unit="066", label="housing starts"
            )

        last_completed_month = add_months_clamped(as_of.replace(day=1), -1)
        housing_rows = housing_points(add_months_clamped(first, -2), last_completed_month)
        housing = None
        if housing_rows and housing_rows[-1].observed_at >= first:
            end = housing_rows[-1].observed_at
            latest = _housing_period(housing_rows, end=end)
            # Do not silently substitute an older complete window if a month in
            # the latest window is missing (nor fill a missing month with zero).
            if latest is not None:
                previous_end = add_months_clamped(end, -12)
                previous = _housing_period(
                    housing_points(add_months_clamped(previous_end, -2), previous_end),
                    end=previous_end,
                )
                housing = HousingStartsComparison(
                    unit="dwellings",
                    latest=latest,
                    previous_year=previous,
                    year_on_year_pct=_percent_change(
                        latest.total_dwellings, previous.total_dwellings if previous else None
                    ),
                )
        volume = read_latest_saved_volume_series(
            connection,
            source_id=_EXISTING_HOUSING_SOURCE,
            cutoff=datetime.combine(as_of, time.max, JST),
        )
        existing_housing = _existing_housing_comparison(volume) if volume is not None else None
        property_pair = _year_pair(
            connection,
            sources[_PROPERTY_SOURCE],
            provider="fred_csv",
            code="QJPN628BIS",
            frequency="quarterly",
            unit="index",
            as_of=as_of,
            lower_bound=_PROPERTY_BASIS_START,
        )
        residential_price = (
            ResidentialPriceComparison(
                unit="nominal_index_2010_100",
                latest=property_pair[0],
                previous_year=property_pair[1],
                year_on_year_pct=_percent_change(
                    property_pair[0].value, property_pair[1].value if property_pair[1] else None
                ),
            )
            if property_pair is not None
            else None
        )
        loan_points = _native_market_points(
            connection,
            sources[_LOAN_SOURCE],
            provider="boj_timeseries",
            code="IR04:DLLR2CIDBNL3",
            frequency="monthly",
            unit="percent",
            as_of=as_of,
            expected_boj_unit="Percent per annum",
        )
        loan_pair = _period_pair(loan_points)
        credit_conditions = _credit_conditions(
            connection, sources, as_of=as_of, new_loan_points=loan_points
        )
        new_long_term_loan_rate = (
            NewLongTermLoanRateComparison(
                unit="annual_percent",
                latest=loan_pair[0],
                previous_year=loan_pair[1],
                year_on_year_pp=_rate_change(*loan_pair),
            )
            if loan_pair is not None
            else None
        )
        real_consumption = _us_real_personal_amount(
            connection,
            sources["fred-pcec96"],
            as_of=as_of,
            code="PCEC96",
            comparison_type=UsRealConsumptionComparison,
        )
        real_disposable_income = _us_real_personal_amount(
            connection,
            sources["fred-dspic96"],
            as_of=as_of,
            code="DSPIC96",
            comparison_type=UsRealDisposableIncomeComparison,
        )
        renovation = _renovation_orders(connection, sources, as_of=as_of)
        us_delinquency = _us_bank_delinquency(connection, sources, as_of=as_of)
        capital_goods_orders = _capital_goods_orders(connection, by_id, sources, as_of=as_of)
    return MarketObservation(
        as_of=as_of,
        economic_sha256=sha256_file(path),
        series=tuple(series),
        household_consumption=household_comparison,
        housing_starts=housing,
        existing_housing_volume=existing_housing,
        residential_price=residential_price,
        new_long_term_loan_rate=new_long_term_loan_rate,
        us_real_consumption=real_consumption,
        us_real_disposable_income=real_disposable_income,
        renovation_orders=renovation,
        us_bank_delinquency=us_delinquency,
        credit_conditions=credit_conditions,
        capital_goods_orders=capital_goods_orders,
        wage_purchasing_power=wage_purchasing_power,
    )


def read_market_observation_input(path: Path) -> MarketObservation:
    return MarketObservation.model_validate(
        json.loads(path.read_bytes(), object_pairs_hook=unique_json_object)
    )


def select_market_observation(
    market: MarketObservation, key: str, observed: date
) -> tuple[dict[str, object], tuple[str, ...]]:
    """Select a point or an already computed comparison from one fixed read model.

    Coordinates are actual observation days (month/quarter starts where defined).
    Source identities for generic index points are their retained logical series;
    the explicit source owners below identify the other typed observations.
    """
    household = market.household_consumption
    series = market.series + ((household.household,) if household else ())
    for item in series:
        if item.series_id == key:
            for point in item.points:
                if point.observed_at == observed:
                    return (
                        item.model_dump(mode="json", exclude={"points"})
                        | {"point": point.model_dump(mode="json")},
                        (item.series_id,),
                    )

    if key == "household_consumption" and household is not None:
        change = household.recent_change
        if change is not None and change.period_end == observed:
            days = {add_months_clamped(observed, offset) for offset in range(-5, 1)}
            activity = next(
                item for item in market.series if item.series_id == "jp.real_consumption"
            )
            return (
                {
                    "recent_change": change.model_dump(mode="json"),
                    "series": [
                        item.model_dump(mode="json", exclude={"points"})
                        | {
                            "points": [
                                point.model_dump(mode="json")
                                for point in item.points
                                if point.observed_at in days
                            ]
                        }
                        for item in (activity, household.household)
                    ],
                },
                (activity.series_id, household.household.series_id),
            )

    starts = market.housing_starts
    if (
        key == "housing_starts"
        and starts is not None
        and starts.latest.months[-1].observed_at == observed
        and starts.year_on_year_pct is not None
    ):
        return starts.model_dump(mode="json"), (_HOUSING_SOURCE,)

    volume = market.existing_housing_volume
    if volume is not None and volume.latest_month == observed:
        for volume_row in volume.series:
            if (
                key == f"existing_housing_volume:{volume_row.series_id}"
                and volume_row.year_on_year_pct is not None
            ):
                return (
                    volume.model_dump(mode="json", exclude={"series"})
                    | {"series": volume_row.model_dump(mode="json")},
                    (volume.source_id,),
                )

    property_price = market.residential_price
    if (
        key == "residential_price"
        and property_price is not None
        and property_price.latest.observed_at == observed
        and property_price.year_on_year_pct is not None
    ):
        return property_price.model_dump(mode="json"), (_PROPERTY_SOURCE,)

    new_loan = market.new_long_term_loan_rate
    if (
        key == "new_long_term_loan_rate"
        and new_loan is not None
        and new_loan.latest.observed_at == observed
    ):
        return new_loan.model_dump(mode="json"), (_LOAN_SOURCE,)

    credit = market.credit_conditions
    common = credit.common_loan_rates if credit else None
    if (
        key == "common_loan_rates"
        and common is not None
        and common.new_long_term.observed_at == observed
    ):
        source_ids: tuple[str, ...] = (_LOAN_SOURCE, "boj-stock-long-loan-rate")
        if common.stock_short_term is not None:
            source_ids += ("boj-stock-short-loan-rate",)
        return common.model_dump(mode="json"), source_ids

    renovation = market.renovation_orders
    if renovation is not None and renovation.latest_quarter == observed:
        for renovation_row in renovation.series:
            if renovation_row.series_id == key and renovation_row.year_on_year_pct is not None:
                return renovation_row.model_dump(mode="json") | {"unit": renovation.unit}, (
                    renovation_row.series_id,
                )

    delinquency = market.us_bank_delinquency
    if delinquency is not None:
        for delinquency_row in delinquency.series:
            if delinquency_row.series_id != key:
                continue
            for point in delinquency_row.points:
                if point.observed_at != observed:
                    continue
                data = delinquency_row.model_dump(
                    mode="json", exclude={"points", "year_on_year_pp"}
                ) | {
                    "unit": delinquency.unit,
                    "point": point.model_dump(mode="json"),
                }
                # Only the retained current comparison belongs to its latest
                # observation. A selected old quarter has no invented YoY.
                if (
                    point == delinquency_row.points[-1]
                    and delinquency_row.year_on_year_pp is not None
                ):
                    prior = next(
                        item
                        for item in delinquency_row.points
                        if item.observed_at == add_months_clamped(observed, -12)
                    )
                    data |= {
                        "previous_year": prior.model_dump(mode="json"),
                        "year_on_year_pp": delinquency_row.year_on_year_pp,
                    }
                return data, (delinquency_row.series_id,)

    raise ValueError(f"world native market observation is unavailable: {key} {observed}")
