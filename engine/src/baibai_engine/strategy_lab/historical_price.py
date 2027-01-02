"""One fixed historical research-cohort price observation, not a trading backtest.

The private input is a reduced projection of previously verified unfiltered daily
receipts and one actually published historical selection. The evaluator neither
selects today's stocks nor recreates the archived discovery policy.
"""

import json
from collections import Counter
from datetime import date, datetime, time
from decimal import Decimal
from fractions import Fraction
from hashlib import sha256
from pathlib import Path
from typing import Annotated, Final, Literal, Self

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    PlainSerializer,
    StrictBool,
    model_validator,
)

from baibai_engine.opportunities.model import Nonnegative, Positive, Text
from baibai_engine.primitives.json import canonical_json, unique_json_object
from baibai_engine.primitives.time import JST
from baibai_engine.strategy_lab.comparison import (
    ReturnFraction,
    StrategyCost,
    display_return,
    net_price_return,
)

Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Ticker = Annotated[str, Field(pattern=r"^[A-Z0-9]{4}$")]
Count = Annotated[int, Field(strict=True, ge=0)]
PositiveCount = Annotated[int, Field(strict=True, gt=0)]
PriceChange = Annotated[
    Decimal,
    Field(gt=-1, allow_inf_nan=False),
    PlainSerializer(lambda value: format(value, "f"), when_used="json"),
]

type HistoricalResearchLane = Literal[
    "growth_research",
    "alternative_financial_research",
    "input_review",
    "no_current_hypothesis",
]
type UnresolvedPriceReason = Literal[
    "reported_no_trade",
    "missing_primary_row",
    "invalid_or_nontraded_ohlcv",
    "action_or_unproved_share_unit",
    "conflicting_or_invalid_primary_identity",
]
_LANES: Final[tuple[HistoricalResearchLane, ...]] = (
    "growth_research",
    "alternative_financial_research",
    "input_review",
    "no_current_hypothesis",
)
_BASIS: Final = "raw_first_open_to_raw_last_close_no_share_or_rights_change"


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)


def _digest(value: object) -> str:
    return sha256(canonical_json(value).encode()).hexdigest()


class HistoricalPriceSource(_Record):
    """Public observation scope; publication and first verified availability differ."""

    market: Literal["JP"]
    method: Literal["opportunity-discovery-v3"]
    as_of: date
    selection_published_at: AwareDatetime
    first_verified_readback_at: AwareDatetime
    first_session: date
    last_session: date
    session_count: PositiveCount
    population_count: PositiveCount
    outcome_received_through: AwareDatetime

    @model_validator(mode="after")
    def _chronology(self) -> Self:
        first_open = datetime.combine(self.first_session, time(9), tzinfo=JST)
        last_close = datetime.combine(self.last_session, time(15, 30), tzinfo=JST)
        if (
            self.as_of > self.selection_published_at.astimezone(JST).date()
            or not self.selection_published_at <= self.first_verified_readback_at < first_open
            or self.first_session > self.last_session
            or self.outcome_received_through < last_close
        ):
            raise ValueError("historical price observation needs a forward, observed interval")
        return self


class HistoricalPriceSession(_Record):
    """Exact adopted source receipt; not a second copy of raw price pages."""

    session: date
    request_id: Text
    pack_sha256: Digest
    receipt_fingerprint_sha256: Digest
    received_at: AwareDatetime

    @model_validator(mode="after")
    def _after_close(self) -> Self:
        close = datetime.combine(self.session, time(15, 30), tzinfo=JST)
        if self.received_at < close:
            raise ValueError("historical outcome session must have an after-close receipt")
        return self


class HistoricalPriceLineage(_Record):
    """Private fixed selection, roster, calendar and native source identities."""

    old_generation_id: Text
    old_selection_id: Text
    old_header_sha256: Digest
    old_selection_sha256: Digest
    old_readback_receipt_sha256: Digest
    old_evaluation_time: AwareDatetime
    old_universe_sha256: Digest
    current_generation_id: Text
    current_header_sha256: Digest
    current_selection_sha256: Digest
    current_universe_sha256: Digest
    # Actual publication of the fixed post-outcome selection used for roster comparison.
    outcome_fixed_at: AwareDatetime
    calendar_input_sha256: Digest
    price_head_sha256: Digest
    sessions: tuple[HistoricalPriceSession, ...]


class HistoricalPriceException(_Record):
    session: date
    reasons: Annotated[tuple[UnresolvedPriceReason, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def _canonical_reasons(self) -> Self:
        if tuple(sorted(set(self.reasons))) != self.reasons:
            raise ValueError("historical observation reasons must be unique and canonical")
        return self


class HistoricalPriceRow(_Record):
    """One original member with complete no-event observation or dated omissions."""

    ticker: Ticker
    lane: HistoricalResearchLane
    current_roster_absent: StrictBool
    first_open: Positive | None
    last_close: Positive | None
    unresolved: tuple[HistoricalPriceException, ...]

    @model_validator(mode="after")
    def _observation(self) -> Self:
        if (self.first_open is None) != (self.last_close is None):
            raise ValueError("historical observation price endpoints are all-or-none")
        if (self.first_open is None) != bool(self.unresolved):
            raise ValueError("unresolved members must have reasons, not observed endpoints")
        dates = tuple(item.session for item in self.unresolved)
        if tuple(sorted(set(dates))) != dates:
            raise ValueError("historical observation exceptions must be uniquely dated")
        return self


class HistoricalPriceInput(_Record):
    """Reduced private replay input; all historical members remain represented."""

    source: HistoricalPriceSource
    lineage: HistoricalPriceLineage
    rows: tuple[HistoricalPriceRow, ...]
    current_only_tickers: tuple[Ticker, ...]

    @model_validator(mode="after")
    def _fixed_scope(self) -> Self:
        source, lineage = self.source, self.lineage
        tickers = tuple(row.ticker for row in self.rows)
        if (
            len(tickers) != source.population_count
            or tuple(sorted(set(tickers))) != tickers
            or _digest(tickers) != lineage.old_universe_sha256
        ):
            raise ValueError("historical observation differs from its fixed original universe")
        if (
            tuple(sorted(set(self.current_only_tickers))) != self.current_only_tickers
            or set(tickers) & set(self.current_only_tickers)
            or _digest(
                tuple(
                    sorted(
                        (
                            *(row.ticker for row in self.rows if not row.current_roster_absent),
                            *self.current_only_tickers,
                        )
                    )
                )
            )
            != lineage.current_universe_sha256
        ):
            raise ValueError("historical observation differs from its roster comparison")
        sessions = tuple(item.session for item in lineage.sessions)
        if (
            len(sessions) != source.session_count
            or tuple(sorted(set(sessions))) != sessions
            or sessions[0] != source.first_session
            or sessions[-1] != source.last_session
            or len({item.request_id for item in lineage.sessions}) != len(sessions)
            or max(item.received_at for item in lineage.sessions) != source.outcome_received_through
            or source.outcome_received_through > lineage.outcome_fixed_at
            or lineage.old_evaluation_time > source.selection_published_at
            or lineage.old_selection_id != f"selection-{lineage.old_generation_id}-{source.method}"
        ):
            raise ValueError("historical observation differs from its fixed source chronology")
        session_set = set(sessions)
        if any(item.session not in session_set for row in self.rows for item in row.unresolved):
            raise ValueError("historical observation exception is outside its sessions")
        return self


class HistoricalPriceGroup(_Record):
    lane: HistoricalResearchLane
    population: Count
    observed: Count
    unresolved: Count
    p25: PriceChange | None
    median: PriceChange | None
    p75: PriceChange | None

    @model_validator(mode="after")
    def _interval(self) -> Self:
        if self.population != self.observed + self.unresolved:
            raise ValueError("historical group does not account for every original member")
        interval = self.p25, self.median, self.p75
        if self.observed == 0:
            if any(value is not None for value in interval):
                raise ValueError("an unobserved group has no price distribution")
        elif (
            self.p25 is None
            or self.median is None
            or self.p75 is None
            or not self.p25 <= self.median <= self.p75
        ):
            raise ValueError("observed group requires ordered empirical quantiles")
        return self


class HistoricalPriceReasons(_Record):
    """Overlapping counts of original subjects, never a sum of outcomes."""

    reported_no_trade: Count
    missing_primary_row: Count
    invalid_or_nontraded_ohlcv: Count
    action_or_unproved_share_unit: Count
    conflicting_or_invalid_primary_identity: Count


class HistoricalPriceCoverage(_Record):
    population: PositiveCount
    observed: Count
    unresolved: Count
    old_only_current: Count
    current_only_excluded: Count
    unresolved_reasons: HistoricalPriceReasons

    @model_validator(mode="after")
    def _coverage(self) -> Self:
        reasons = tuple(self.unresolved_reasons.model_dump().values())
        if (
            self.population != self.observed + self.unresolved
            or self.old_only_current > self.population
            or any(count > self.unresolved for count in reasons)
            or sum(reasons) < self.unresolved
        ):
            raise ValueError("invalid historical observation coverage")
        return self


class HistoricalPriceObservation(_Record):
    """Only aggregate factual price observations, without individual prices or IDs."""

    source: HistoricalPriceSource
    basis: Literal["raw_first_open_to_raw_last_close_no_share_or_rights_change"]
    dividends_excluded: Literal[True]
    groups: tuple[HistoricalPriceGroup, ...]
    coverage: HistoricalPriceCoverage
    input_sha256: Digest

    @model_validator(mode="after")
    def _population(self) -> Self:
        if (
            tuple(group.lane for group in self.groups) != _LANES
            or self.source.population_count != self.coverage.population
            or sum(group.population for group in self.groups) != self.coverage.population
            or sum(group.observed for group in self.groups) != self.coverage.observed
            or sum(group.unresolved for group in self.groups) != self.coverage.unresolved
        ):
            raise ValueError("historical observation groups differ from the original population")
        return self


class HistoricalPriceCashAssumptions(_Record):
    """Illustrative yen cash and proportional costs, not observed account returns."""

    cash_annual_return: Nonnegative
    cost: StrategyCost


class HistoricalPriceCashGroup(_Record):
    lane: HistoricalResearchLane
    median_cash_excess: ReturnFraction | None
    cash_meets_observed: Count
    possible_cash_meets_population_max: Count


def _historical_cash_terms(
    assumptions: HistoricalPriceCashAssumptions, period_days: int
) -> tuple[Fraction, Fraction]:
    cash = Fraction(assumptions.cash_annual_return) * period_days / 365
    minimum_price_return = (1 + cash) * (1 + Fraction(assumptions.cost.buy_fraction)) / (
        1 - Fraction(assumptions.cost.sell_fraction)
    ) - 1
    return cash, minimum_price_return


class HistoricalPriceCashComparison(_Record):
    """A separate sensitivity of the same observed prices, without assumed fills."""

    input_sha256: Digest
    assumptions: HistoricalPriceCashAssumptions
    period_days: Count
    cash_period_return: ReturnFraction
    minimum_price_return: ReturnFraction
    groups: tuple[HistoricalPriceCashGroup, ...]

    @model_validator(mode="after")
    def _terms(self) -> Self:
        cash, minimum = _historical_cash_terms(self.assumptions, self.period_days)
        if (
            self.cash_period_return != display_return(cash)
            or self.minimum_price_return != display_return(minimum)
            or tuple(group.lane for group in self.groups) != _LANES
        ):
            raise ValueError("historical cash benchmark differs from its fixed terms")
        return self

    def matches_observation(self, observation: HistoricalPriceObservation) -> bool:
        return (
            self.input_sha256 == observation.input_sha256
            and self.period_days
            == (observation.source.last_session - observation.source.first_session).days
            and all(
                group.lane == raw.lane
                and group.cash_meets_observed <= raw.observed
                and (group.median_cash_excess is None) == (raw.observed == 0)
                and group.possible_cash_meets_population_max
                == group.cash_meets_observed + raw.unresolved
                for group, raw in zip(self.groups, observation.groups, strict=True)
            )
        )


def _nearest_rank(count: int, numerator: int, denominator: int) -> int:
    return (count * numerator + denominator - 1) // denominator


def _value_at_rank(values: list[Fraction], rank: int) -> Decimal | None:
    return display_return(values[rank - 1]) if 1 <= rank <= len(values) else None


def _empirical_quantile(values: list[Fraction], quartile: int) -> Decimal | None:
    # Nearest empirical rank ceil(n * p), with exact ordering before display.
    return _value_at_rank(values, _nearest_rank(len(values), quartile, 4))


def _observed_changes(rows: tuple[HistoricalPriceRow, ...], cost: StrategyCost) -> list[Fraction]:
    return sorted(
        net_price_return(row.first_open, row.last_close, cost)
        for row in rows
        if row.first_open is not None and row.last_close is not None
    )


def observe_historical_prices(fixed: HistoricalPriceInput) -> HistoricalPriceObservation:
    """Measure a previously fixed cohort; no strategy adoption or order return."""

    reasons: Counter[UnresolvedPriceReason] = Counter()
    groups = []
    cost = StrategyCost(buy_fraction=Decimal(0), sell_fraction=Decimal(0))
    for lane in _LANES:
        members = tuple(row for row in fixed.rows if row.lane == lane)
        changes = _observed_changes(members, cost)
        for row in members:
            reasons.update({reason for item in row.unresolved for reason in item.reasons})
        groups.append(
            HistoricalPriceGroup(
                lane=lane,
                population=len(members),
                observed=len(changes),
                unresolved=len(members) - len(changes),
                p25=_empirical_quantile(changes, 1),
                median=_empirical_quantile(changes, 2),
                p75=_empirical_quantile(changes, 3),
            )
        )
    observed = sum(group.observed for group in groups)
    return HistoricalPriceObservation(
        source=fixed.source,
        basis=_BASIS,
        dividends_excluded=True,
        groups=tuple(groups),
        coverage=HistoricalPriceCoverage(
            population=len(fixed.rows),
            observed=observed,
            unresolved=len(fixed.rows) - observed,
            old_only_current=sum(row.current_roster_absent for row in fixed.rows),
            current_only_excluded=len(fixed.current_only_tickers),
            unresolved_reasons=HistoricalPriceReasons(
                reported_no_trade=reasons["reported_no_trade"],
                missing_primary_row=reasons["missing_primary_row"],
                invalid_or_nontraded_ohlcv=reasons["invalid_or_nontraded_ohlcv"],
                action_or_unproved_share_unit=reasons["action_or_unproved_share_unit"],
                conflicting_or_invalid_primary_identity=reasons[
                    "conflicting_or_invalid_primary_identity"
                ],
            ),
        ),
        input_sha256=_digest(fixed.model_dump(mode="json")),
    )


def compare_historical_price_cash(
    fixed: HistoricalPriceInput, assumptions: HistoricalPriceCashAssumptions
) -> HistoricalPriceCashComparison:
    """Compare the already fixed historical cohort against illustrative yen cash."""
    period_days = (fixed.source.last_session - fixed.source.first_session).days
    cash, minimum = _historical_cash_terms(assumptions, period_days)
    groups = []
    for lane in _LANES:
        members = tuple(row for row in fixed.rows if row.lane == lane)
        changes = _observed_changes(members, assumptions.cost)
        meets = sum(value >= cash for value in changes)
        groups.append(
            HistoricalPriceCashGroup(
                lane=lane,
                median_cash_excess=_empirical_quantile([value - cash for value in changes], 2),
                cash_meets_observed=meets,
                possible_cash_meets_population_max=meets + len(members) - len(changes),
            )
        )
    cash_display, minimum_display = display_return(cash), display_return(minimum)
    assert cash_display is not None
    assert minimum_display is not None
    return HistoricalPriceCashComparison(
        input_sha256=_digest(fixed.model_dump(mode="json")),
        assumptions=assumptions,
        period_days=period_days,
        cash_period_return=cash_display,
        minimum_price_return=minimum_display,
        groups=tuple(groups),
    )


def _cost_summary(rows: tuple[HistoricalPriceRow, ...], cost: StrategyCost) -> dict[str, object]:
    changes = _observed_changes(rows, cost)
    observed, population = len(changes), len(rows)
    missing = population - observed
    positive = sum(value > 0 for value in changes)

    def interval(numerator: int, denominator: int) -> dict[str, str | None]:
        def at(rank: int) -> str | None:
            value = _value_at_rank(changes, rank)
            return format(value, "f") if value is not None else None

        # Place all unobserved members below or above the observed order. A
        # rank that lands entirely among missing members has no observed bound.
        full_rank = _nearest_rank(population, numerator, denominator)
        return {
            "observed": at(_nearest_rank(observed, numerator, denominator)),
            "population_lower": at(full_rank - missing),
            "population_upper": at(full_rank),
        }

    return {
        "population": population,
        "observed": observed,
        "unresolved": missing,
        "positive_observed": positive,
        "zero_observed": sum(value == 0 for value in changes),
        "possible_positive_population_count": [positive, positive + missing],
        "p10": interval(1, 10),
        "median": interval(1, 2),
    }


def historical_price_cost_sensitivity(
    fixed: HistoricalPriceInput, cost: StrategyCost
) -> dict[str, object]:
    """Describe fee and downside sensitivity on the same historical population.

    Complements are unmatched, not a causal control or a portfolio. Keep all
    original members and never assign a price outcome to the unobserved.
    """
    return {
        "scope": "descriptive_unmatched_cohort_cost_sensitivity_not_trading_performance",
        "source": fixed.source.model_dump(mode="json"),
        "input_sha256": _digest(fixed.model_dump(mode="json")),
        "cost": cost.model_dump(mode="json"),
        "all_lanes": _cost_summary(fixed.rows, cost),
        "groups": [
            {
                "lane": lane,
                "members": _cost_summary(
                    tuple(row for row in fixed.rows if row.lane == lane), cost
                ),
                "other_lanes": _cost_summary(
                    tuple(row for row in fixed.rows if row.lane != lane), cost
                ),
            }
            for lane in _LANES
        ],
    }


def read_historical_price_input(path: Path) -> HistoricalPriceInput:
    return HistoricalPriceInput.model_validate(
        json.loads(path.read_bytes(), object_pairs_hook=unique_json_object)
    )
