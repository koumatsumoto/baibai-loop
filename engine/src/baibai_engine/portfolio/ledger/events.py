"""Repository-only portfolio ledger and deterministic snapshot reconciliation."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from fractions import Fraction
from math import gcd, isclose, isfinite
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from baibai_engine.portfolio.policy import PORTFOLIO_POLICY, PolicyConfig
from baibai_engine.primitives.time import JST

_MODEL_CONFIG = ConfigDict(frozen=True, strict=True, extra="forbid")
_TICKER_PATTERN = r"^[0-9A-Z]{4}$"

type ValuationYen = int | Decimal


class PortfolioLedgerError(ValueError):
    """Raised when a ledger cannot be reconciled without inventing state."""


def _datetime(value: object) -> datetime:
    # Events reach the model both as YAML text and as an already-parsed instant from
    # the CLI, and both have to land on the same tz-aware value. Only the timezone
    # requirement below is a real constraint on the caller.
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError as error:
            raise ValueError("must be an ISO datetime") from error
    else:
        raise ValueError("must be an ISO datetime")
    if parsed.tzinfo is None:
        raise ValueError("must include a timezone")
    return parsed


def _tuple(value: object) -> object:
    return tuple(value) if isinstance(value, list) else value


def _price(value: object) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, int | float | str | Decimal):
        raise ValueError("must be a decimal unit price")
    if isinstance(value, str) and re.fullmatch(r"[0-9]+(?:\.[0-9]{1,4})?", value) is None:
        raise ValueError("string unit price must use fixed-point decimal notation")
    try:
        parsed = Decimal(str(value))
    except InvalidOperation as error:
        raise ValueError("must be a decimal unit price") from error
    if not parsed.is_finite() or parsed <= 0:
        raise ValueError("must be a positive finite unit price")
    exponent = parsed.as_tuple().exponent
    if not isinstance(exponent, int) or exponent < -4:
        raise ValueError("unit price supports at most four decimal places")
    return parsed


class _EventBase(BaseModel):
    model_config = _MODEL_CONFIG

    event_id: Annotated[str, Field(min_length=1)]
    occurred_at: datetime
    occurred_on: date | None = None

    @field_validator("occurred_at", mode="before")
    @classmethod
    def _parse_occurred_at(cls, value: object) -> datetime:
        return _datetime(value)

    @field_validator("occurred_on", mode="before")
    @classmethod
    def _parse_occurred_on(cls, value: object) -> date | None:
        if value is None or (isinstance(value, date) and not isinstance(value, datetime)):
            return value
        if isinstance(value, str):
            try:
                return date.fromisoformat(value)
            except ValueError as error:
                raise ValueError("occurred_on must be an ISO date") from error
        raise ValueError("occurred_on must be an ISO date")

    @model_validator(mode="after")
    def _validate_date_only_event(self) -> _EventBase:
        if (
            self.occurred_on is not None
            and self.occurred_at.astimezone(JST).date() != self.occurred_on
        ):
            raise ValueError("occurred_on must match the event replay date")
        return self


class OpeningBalanceEvent(_EventBase):
    type: Literal["opening_balance"]
    amount_yen: Annotated[int, Field(gt=0)]


class ContributionEvent(_EventBase):
    type: Literal["contribution"]
    amount_yen: Annotated[int, Field(gt=0)]


class WithdrawalEvent(_EventBase):
    type: Literal["withdrawal"]
    amount_yen: Annotated[int, Field(gt=0)]


def reservation_last_valid_day(expires_at: datetime) -> date:
    """The last JST date intersecting an exclusive reservation deadline."""
    return (expires_at.astimezone(JST) - timedelta(microseconds=1)).date()


class ReservationEvent(_EventBase):
    type: Literal["reservation"]
    side: Literal["buy", "sell"] = "buy"
    reservation_id: Annotated[str, Field(min_length=1)]
    order_id: Annotated[str, Field(min_length=1)]
    ticker: Annotated[str, Field(pattern=_TICKER_PATTERN)]
    sector: Annotated[str, Field(min_length=1)]
    common_factors: tuple[Annotated[str, Field(min_length=1)], ...] = ()
    decision_reference: Annotated[str, Field(min_length=1)] | None = None
    quantity: Annotated[int, Field(gt=0)]
    price_guard_yen: Annotated[Decimal, Field(gt=0, decimal_places=4)]
    expires_at: datetime | None = None
    expiry_label: str | None = None
    route_label: str | None = None

    @field_validator("common_factors", mode="before")
    @classmethod
    def _parse_common_factors(cls, value: object) -> object:
        return _tuple(value)

    @field_validator("expires_at", mode="before")
    @classmethod
    def _parse_expires_at(cls, value: object) -> datetime | None:
        return None if value is None else _datetime(value)

    @field_validator("price_guard_yen", mode="before")
    @classmethod
    def _parse_price_guard(cls, value: object) -> Decimal:
        return _price(value)

    @model_validator(mode="after")
    def _expiry_follows_reservation(self) -> ReservationEvent:
        if self.expires_at is not None:
            # A date-only replay key is not the actual order time.
            earliest_order_time = (
                datetime.combine(self.occurred_on, time.min, tzinfo=JST)
                if self.occurred_on is not None
                else self.occurred_at
            )
            if self.expires_at <= earliest_order_time:
                raise ValueError("expires_at must be later than the earliest possible order time")
        if len(set(self.common_factors)) != len(self.common_factors):
            raise ValueError("common_factors must not contain duplicates")
        if self.common_factors != tuple(sorted(self.common_factors)):
            raise ValueError("common_factors must be sorted")
        return self


class ReleaseEvent(_EventBase):
    type: Literal["release"]
    reservation_id: Annotated[str, Field(min_length=1)]
    reason: Literal["cancelled", "expired", "broker_rejected", "decision_changed"]
    decision_reference: Annotated[str, Field(min_length=1)] | None = None


class ExecutionEvent(_EventBase):
    type: Literal["execution"]
    execution_id: Annotated[str, Field(min_length=1)]
    reservation_id: Annotated[str, Field(min_length=1)] | None = None
    ticker: Annotated[str, Field(pattern=_TICKER_PATTERN)]
    side: Literal["buy", "sell"]
    quantity: Annotated[int, Field(gt=0)]
    price_yen: Annotated[Decimal, Field(gt=0, decimal_places=4)]
    decision_reference: Annotated[str, Field(min_length=1)] | None = None

    sector: Annotated[str, Field(min_length=1)] | None = None
    common_factors: tuple[Annotated[str, Field(min_length=1)], ...] = ()

    @field_validator("common_factors", mode="before")
    @classmethod
    def _parse_common_factors(cls, value: object) -> object:
        return _tuple(value)

    @field_validator("common_factors")
    @classmethod
    def _distinct_common_factors(cls, factors: tuple[str, ...]) -> tuple[str, ...]:
        # A factor is membership, not a weight. Older direct fills can repeat tags.
        return tuple(sorted(set(factors)))

    @field_validator("price_yen", mode="before")
    @classmethod
    def _parse_price(cls, value: object) -> Decimal:
        return _price(value)

    def overlaps_reported_occurrence(self, occurrence: date) -> bool:
        """Test possible duplicate identity without treating a replay key as a reported time."""
        if isinstance(occurrence, datetime):
            if occurrence.tzinfo is None:
                return False
            if self.occurred_on is None:
                return self.occurred_at.astimezone(UTC) == occurrence.astimezone(UTC)
            return self.occurred_on == occurrence.astimezone(JST).date()
        return (self.occurred_on or self.occurred_at.astimezone(JST).date()) == occurrence


def sell_charge_event_ids(sale_event_id: str) -> tuple[str, str]:
    """Identify the optional fee and tax recorded with a sell-execution draft."""
    suffix = sale_event_id.removeprefix("human-sell-")
    return f"human-sell-fee-{suffix}", f"human-sell-tax-{suffix}"


class IncomeEvent(_EventBase):
    type: Literal["income"]
    ticker: Annotated[str, Field(pattern=_TICKER_PATTERN)] | None = None
    income_kind: Literal["dividend", "other"]
    amount_yen: Annotated[int, Field(gt=0)]


class CostEvent(_EventBase):
    type: Literal["cost"]
    ticker: Annotated[str, Field(pattern=_TICKER_PATTERN)] | None = None
    cost_kind: Literal["commission", "exchange_fee", "other"]
    amount_yen: Annotated[int, Field(ge=0)]


class ConfirmedTaxEvent(_EventBase):
    type: Literal["tax_confirmed"]
    ticker: Annotated[str, Field(pattern=_TICKER_PATTERN)] | None = None
    tax_kind: Literal["dividend", "capital_gain", "other"]
    amount_yen: Annotated[int, Field(ge=0)]


class ShareConversionEvent(_EventBase):
    """A confirmed whole-position share-unit change, not a trade or cash flow."""

    type: Literal["share_conversion"]
    action_id: Annotated[str, Field(min_length=1)]
    ticker: Annotated[str, Field(pattern=_TICKER_PATTERN)]
    occurred_on: date
    confirmed_at: datetime
    numerator: Annotated[int, Field(gt=0)]
    denominator: Annotated[int, Field(gt=0)]
    quantity_before: Annotated[int, Field(gt=0)]
    quantity_after: Annotated[int, Field(gt=0)]
    source_ref: Annotated[str, Field(min_length=1)]

    @field_validator("confirmed_at", mode="before")
    @classmethod
    def _parse_confirmed_at(cls, value: object) -> datetime:
        return _datetime(value)

    @model_validator(mode="after")
    def _validate_conversion(self) -> ShareConversionEvent:
        local = self.occurred_at.astimezone(JST)
        if (local.hour, local.minute, local.second, local.microsecond) != (0, 0, 0, 0):
            raise ValueError("share conversion uses a day-start ordering key, not a clock claim")
        if self.confirmed_at < self.occurred_at:
            raise ValueError("share conversion must already be effective when confirmed")
        if self.numerator == self.denominator or gcd(self.numerator, self.denominator) != 1:
            raise ValueError("share conversion requires a reduced, non-unit ratio")
        if self.quantity_before * self.numerator != self.quantity_after * self.denominator:
            raise ValueError("confirmed share quantities do not match the conversion ratio")
        return self


type LedgerEvent = Annotated[
    OpeningBalanceEvent
    | ContributionEvent
    | WithdrawalEvent
    | ReservationEvent
    | ReleaseEvent
    | ExecutionEvent
    | IncomeEvent
    | CostEvent
    | ConfirmedTaxEvent
    | ShareConversionEvent,
    Field(discriminator="type"),
]


class MarketPrice(BaseModel):
    model_config = _MODEL_CONFIG

    ticker: Annotated[str, Field(pattern=_TICKER_PATTERN)]
    price_yen: Annotated[Decimal, Field(gt=0, decimal_places=4)]
    price_as_of: date
    source_kind: Literal["market_api", "official_exchange", "licensed_dataset", "test_fixture"]
    price_basis: Literal["current", "close", "unadjusted_close"]
    source_ref: Annotated[str, Field(min_length=1)]

    @field_validator("price_as_of", mode="before")
    @classmethod
    def _parse_price_date(cls, value: object) -> object:
        return date.fromisoformat(value) if isinstance(value, str) else value

    @field_validator("price_yen", mode="before")
    @classmethod
    def _parse_price(cls, value: object) -> Decimal:
        return _price(value)


class HumanOverride(BaseModel):
    model_config = _MODEL_CONFIG

    override_id: Annotated[str, Field(min_length=1)]
    scope: Literal["ticker", "sector", "common_factor", "dry_powder"]
    key: Annotated[str, Field(min_length=1)]
    reason: Annotated[str, Field(min_length=1)]
    decision_reference: Annotated[str, Field(min_length=1)]
    approved_at: datetime
    expires_at: datetime

    @field_validator("approved_at", "expires_at", mode="before")
    @classmethod
    def _parse_times(cls, value: object) -> datetime:
        return _datetime(value)

    @model_validator(mode="after")
    def _expiry_follows_approval(self) -> HumanOverride:
        if self.expires_at <= self.approved_at:
            raise ValueError("override expires_at must be after approved_at")
        if self.scope == "dry_powder" and self.key != "portfolio":
            raise ValueError("dry_powder override key must be portfolio")
        return self


class LedgerMetadata(BaseModel):
    """Shared stored header contract, independent of event replay and market quotes."""

    model_config = _MODEL_CONFIG

    schema_version: Literal[3, 4]
    portfolio_scope: Literal["repository_only"]
    as_of: datetime
    estimated_exit_tax_rate_bps: Annotated[int, Field(ge=0, le=10_000)] | None = None
    estimated_exit_tax_basis: Literal["ledger_fifo_gross_unrealized_gain"] | None = None
    overrides: tuple[HumanOverride, ...] = ()

    @field_validator("as_of", mode="before")
    @classmethod
    def _parse_as_of(cls, value: object) -> datetime:
        return _datetime(value)

    @field_validator("overrides", mode="before")
    @classmethod
    def _parse_sequences(cls, value: object) -> object:
        return _tuple(value)

    @model_validator(mode="after")
    def _validate_metadata(self) -> LedgerMetadata:
        override_ids = [override.override_id for override in self.overrides]
        if len(set(override_ids)) != len(override_ids):
            raise ValueError("override_id must be unique")
        if any(override.approved_at > self.as_of for override in self.overrides):
            raise ValueError("override approval cannot occur after as_of")
        if (self.estimated_exit_tax_rate_bps is None) != (self.estimated_exit_tax_basis is None):
            raise ValueError("exit tax rate and basis must be specified together")
        return self


class PortfolioLedgerDocument(LedgerMetadata):
    """Versioned persistence contract for repository-only portfolio capital."""

    events: tuple[LedgerEvent, ...]

    @field_validator("events", mode="before")
    @classmethod
    def _parse_rows(cls, value: object) -> object:
        return _tuple(value)

    @model_validator(mode="after")
    def _validate_document_order(self) -> PortfolioLedgerDocument:
        if not self.events or not isinstance(self.events[0], OpeningBalanceEvent):
            raise ValueError("the first event must be opening_balance")
        opening_count = sum(isinstance(event, OpeningBalanceEvent) for event in self.events)
        if opening_count != 1:
            raise ValueError("the ledger must contain exactly one opening_balance")
        conversions = tuple(
            event for event in self.events if isinstance(event, ShareConversionEvent)
        )
        if conversions and self.schema_version != 4:
            raise ValueError("share conversions require ledger schema_version=4")
        if any(event.confirmed_at > self.as_of for event in conversions):
            raise ValueError("share conversion confirmation cannot be after as_of")
        event_ids = [event.event_id for event in self.events]
        if len(set(event_ids)) != len(event_ids):
            raise ValueError("event_id must be unique")
        if any(
            current.occurred_at > following.occurred_at
            for current, following in zip(self.events, self.events[1:], strict=False)
        ):
            raise ValueError("events must be ordered by occurred_at")
        if any(event.occurred_at > self.as_of for event in self.events):
            raise ValueError("events cannot occur after as_of")
        return self


def ledger_event_append_payload(
    document: PortfolioLedgerDocument,
    additions: Sequence[dict[str, object]],
    *,
    occurred_at: datetime,
) -> dict[str, object]:
    """Build the ordinary append draft's wire payload, before validation and replay."""
    payload = document.model_dump(mode="json")
    # Compare serialized offsets, and preserve the saved order and new append order on ties.
    payload["events"] = sorted(
        [*payload["events"], *additions],
        key=lambda event: datetime.fromisoformat(str(event["occurred_at"])),
    )
    payload["as_of"] = max(document.as_of, occurred_at).isoformat()
    return payload


@dataclass(frozen=True, slots=True)
class HoldingSnapshot:
    ticker: str
    sector: str
    common_factors: tuple[str, ...]
    quantity: int
    deployed_cost_yen: int
    market_price_yen: Decimal | None
    market_price_as_of: date | None
    market_price_source_kind: str | None
    market_price_basis: str | None
    market_price_source_ref: str | None
    market_value_yen: ValuationYen | None
    quantity_unresolved: bool


@dataclass(frozen=True, slots=True)
class ReservationSnapshot:
    reservation_id: str
    order_id: str
    side: Literal["buy", "sell"]
    ticker: str
    sector: str
    common_factors: tuple[str, ...]
    decision_reference: str | None
    remaining_quantity: int
    price_guard_yen: Decimal
    reserved_yen: int
    expires_at: datetime | None
    expiry_label: str | None
    route_label: str | None


@dataclass(frozen=True, slots=True)
class PortfolioWarning:
    code: str
    scope: str
    key: str
    exposure_yen: ValuationYen
    actual_pct: float
    warning_pct: float
    overridden: bool
    override_id: str | None = None
    override_reason: str | None = None
    override_expires_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class PortfolioSnapshot:
    # Replay/valuation cutoff and last recorded ledger instant are different facts.
    as_of: datetime
    ledger_as_of: datetime
    portfolio_scope: Literal["repository_only"]
    available_cash_yen: int
    reserved_cash_yen: int
    deployed_cost_yen: int
    holdings_market_value_yen: ValuationYen | None
    confirmed_income_yen: int
    confirmed_cost_yen: int
    confirmed_tax_yen: int
    confirmed_cost_tax_yen: int
    realized_gross_pnl_yen: int | None
    book_capital_yen: int
    total_capital_yen: ValuationYen | None
    estimated_exit_tax_rate_bps: int | None
    estimated_exit_tax_basis: str | None
    estimated_exit_tax_yen: int | None
    holdings: tuple[HoldingSnapshot, ...]
    active_reservations: tuple[ReservationSnapshot, ...]
    warnings: tuple[PortfolioWarning, ...]


@dataclass(slots=True)
class _Reservation:
    reservation_id: str
    order_id: str
    side: Literal["buy", "sell"]
    ticker: str
    sector: str
    common_factors: tuple[str, ...]
    decision_reference: str | None
    remaining_quantity: int
    price_guard_yen: Decimal
    expires_at: datetime | None
    expiry_label: str | None
    route_label: str | None


@dataclass(slots=True)
class _Lot:
    quantity: Fraction
    cost_yen: int
    allocation_quantity: Fraction
    allocation_cost_yen: int
    purchase: ExecutionEvent
    consumed_quantity: Fraction = Fraction(0)
    converted: bool = False


@dataclass(frozen=True, slots=True)
class ConsumedPurchaseLot:
    purchase: ExecutionEvent
    quantity: Fraction  # In the sale units, not the original purchase units.
    cost_yen: int
    converted: bool


@dataclass(frozen=True, slots=True)
class ExecutionHistoryEntry:
    event: ExecutionEvent
    gross_pnl_yen: int | None = None
    purchase_lots: tuple[ConsumedPurchaseLot, ...] = ()


@dataclass(slots=True)
class ReplayedPortfolioState:
    """Price-independent ledger state at one instant.

    The same FIFO replay supplies positions and, when requested, actual executions.
    """

    as_of: datetime
    available_cash_yen: int
    reserved_cash_yen: int
    confirmed_income_yen: int
    confirmed_cost_yen: int
    confirmed_tax_yen: int
    realized_gross_pnl_yen: int
    active_reservations: dict[str, _Reservation]
    lots: dict[str, list[_Lot]]
    metadata: dict[str, tuple[str, tuple[str, ...]]]
    executions: tuple[ExecutionHistoryEntry, ...] = ()


def matches_share_conversion(
    conversions: tuple[ShareConversionEvent, ...],
    *,
    ticker: str,
    day: date,
    factor: float | None,
    kind: str | None,
) -> bool:
    """Only the same received split/consolidation is resolved by a confirmed fact."""
    if not conversions or factor is None:
        return False
    try:
        factor = float(factor)
    except (TypeError, ValueError):
        return False
    if not isfinite(factor) or factor <= 0:
        return False
    return any(
        event.ticker == ticker
        and event.occurred_on == day
        and kind == ("1" if event.numerator > event.denominator else "2")
        and isclose(factor, event.denominator / event.numerator, rel_tol=1e-9, abs_tol=0.0)
        for event in conversions
    )


def ordered_replay_events(events: tuple[LedgerEvent, ...]) -> tuple[LedgerEvent, ...]:
    """A confirmed unit day precedes that day's fills; old same-instant order is stable."""
    return tuple(
        sorted(
            events,
            key=lambda event: (
                event.occurred_at,
                0 if isinstance(event, ShareConversionEvent) else 1,
            ),
        )
    )


@dataclass(frozen=True, slots=True)
class HoldingEpisode:
    first_buy: ExecutionEvent
    last_trade: ExecutionEvent
    closed: bool


def holding_episodes(events: tuple[LedgerEvent, ...]) -> tuple[HoldingEpisode, ...]:
    """Share changes alter balances, never the original buy reference."""
    balances: dict[str, int] = {}
    buys: dict[str, ExecutionEvent] = {}
    trades: dict[str, ExecutionEvent] = {}
    result: list[HoldingEpisode] = []
    for event in ordered_replay_events(events):
        if isinstance(event, ShareConversionEvent):
            if balances.get(event.ticker, 0) != event.quantity_before:
                raise PortfolioLedgerError("share conversion pre-action quantity differs")
            balances[event.ticker] = event.quantity_after
        elif isinstance(event, ExecutionEvent):
            balance = balances.get(event.ticker, 0)
            if event.side == "buy":
                if balance == 0:
                    buys[event.ticker] = event
                balances[event.ticker] = balance + event.quantity
            else:
                balances[event.ticker] = balance - event.quantity
                if balances[event.ticker] == 0:
                    result.append(HoldingEpisode(buys.pop(event.ticker), event, True))
            trades[event.ticker] = event
    result.extend(HoldingEpisode(buy, trades[ticker], False) for ticker, buy in buys.items())
    return tuple(result)


def share_conversions(events: tuple[LedgerEvent, ...]) -> tuple[ShareConversionEvent, ...]:
    return tuple(event for event in events if isinstance(event, ShareConversionEvent))


def replay_events_through(
    events: tuple[LedgerEvent, ...],
    as_of: datetime,
    *,
    policy: PolicyConfig = PORTFOLIO_POLICY,
    include_executions: bool = False,
) -> ReplayedPortfolioState:
    """Replay ordered events through ``as_of`` without reading any price.

    Callers must preserve the ledger input sequence: events sharing an instant
    are intentionally not re-sorted by identifier.  This is the same execution
    state machine used by the current ledger snapshot; original buy references
    are carried through the same execution replay.

    What this enforces are the ledger's own arithmetic invariants — identifiers,
    board lots, price guards, FIFO, cash sufficiency, reserved-cash reconciliation.
    Whether a lapsed reservation still awaiting its release is acceptable depends
    on what the caller is describing, not on the events, so that question lives
    with the caller.
    """

    available_cash = reserved_cash = confirmed_income = confirmed_cost = confirmed_tax = 0
    realized_gross_pnl = 0
    execution_history: list[ExecutionHistoryEntry] = []
    active: dict[str, _Reservation] = {}
    seen_reservations: set[str] = set()
    seen_order_ids: set[str] = set()
    seen_executions: set[str] = set()
    lots: dict[str, list[_Lot]] = defaultdict(list)
    metadata: dict[str, tuple[str, tuple[str, ...]]] = {}
    board_lot = policy["order_constraints"]["board_lot"]

    def retire_classification_if_closed(ticker: str) -> None:
        if not lots[ticker] and not any(order.ticker == ticker for order in active.values()):
            metadata.pop(ticker, None)

    seen_actions: set[str] = set()
    seen_action_days: set[tuple[str, date]] = set()
    converted_holdings: set[str] = set()
    for event in ordered_replay_events(events):
        if event.occurred_at > as_of:
            continue
        match event:
            case OpeningBalanceEvent():
                available_cash += event.amount_yen
            case ContributionEvent():
                available_cash += event.amount_yen
            case WithdrawalEvent():
                _require_cash(available_cash, event.amount_yen, event.event_id)
                available_cash -= event.amount_yen
            case ShareConversionEvent():
                identity = (event.ticker, event.occurred_on)
                if event.action_id in seen_actions or identity in seen_action_days:
                    raise PortfolioLedgerError("share conversion already recorded for action/day")
                if any(item.ticker == event.ticker for item in active.values()):
                    raise PortfolioLedgerError(
                        "share conversion has an unresolved order across its basis date"
                    )
                if sum(lot.quantity for lot in lots[event.ticker]) != event.quantity_before:
                    raise PortfolioLedgerError("share conversion pre-action quantity differs")
                ratio = Fraction(event.numerator, event.denominator)
                for lot in lots[event.ticker]:
                    lot.quantity *= ratio
                    lot.allocation_quantity *= ratio
                    lot.consumed_quantity *= ratio
                    lot.converted = True
                seen_actions.add(event.action_id)
                seen_action_days.add(identity)
                converted_holdings.add(event.ticker)
            case ReservationEvent():
                if event.reservation_id in seen_reservations:
                    raise PortfolioLedgerError(
                        f"reservation_id already used: {event.reservation_id}"
                    )
                if event.order_id in seen_order_ids:
                    raise PortfolioLedgerError(f"order_id already reserved: {event.order_id}")
                if event.quantity % board_lot:
                    raise PortfolioLedgerError(
                        f"reservation quantity must be a multiple of board_lot {board_lot}"
                    )
                _yen_notional(
                    board_lot, event.price_guard_yen, field="reservation board-lot notional"
                )
                notional = _yen_notional(
                    event.quantity, event.price_guard_yen, field="reservation notional"
                )
                if event.side == "buy":
                    _require_cash(available_cash, notional, event.event_id)
                else:
                    held = sum(lot.quantity for lot in lots[event.ticker])
                    pending = sum(
                        item.remaining_quantity
                        for item in active.values()
                        if item.side == "sell" and item.ticker == event.ticker
                    )
                    if event.quantity > held - pending:
                        raise PortfolioLedgerError("sell order exceeds uncommitted holding")
                _check_metadata(metadata, event.ticker, event.sector, event.common_factors)
                seen_reservations.add(event.reservation_id)
                seen_order_ids.add(event.order_id)
                active[event.reservation_id] = _Reservation(
                    reservation_id=event.reservation_id,
                    order_id=event.order_id,
                    side=event.side,
                    ticker=event.ticker,
                    sector=event.sector,
                    common_factors=event.common_factors,
                    decision_reference=event.decision_reference,
                    remaining_quantity=event.quantity,
                    price_guard_yen=event.price_guard_yen,
                    expires_at=event.expires_at,
                    expiry_label=event.expiry_label,
                    route_label=event.route_label,
                )
                if event.side == "buy":
                    available_cash -= notional
                    reserved_cash += notional
            case ReleaseEvent():
                reservation = active.get(event.reservation_id)
                if reservation is None:
                    raise PortfolioLedgerError(
                        f"release references no active reservation: {event.reservation_id}"
                    )
                if event.reason == "expired" and reservation.expires_at is not None:
                    before_expiry = (
                        event.occurred_on < reservation.expires_at.astimezone(JST).date()
                        if event.occurred_on is not None
                        else event.occurred_at < reservation.expires_at
                    )
                    if before_expiry:
                        raise PortfolioLedgerError(
                            f"expired release predates expires_at: {event.reservation_id}"
                        )
                if reservation.side == "buy":
                    released = _yen_notional(
                        reservation.remaining_quantity,
                        reservation.price_guard_yen,
                        field="released reservation notional",
                    )
                    available_cash += released
                    reserved_cash -= released
                del active[event.reservation_id]
                retire_classification_if_closed(reservation.ticker)
            case ExecutionEvent(side="buy"):
                if event.execution_id in seen_executions:
                    raise PortfolioLedgerError(f"execution_id already used: {event.execution_id}")
                if event.quantity % board_lot:
                    raise PortfolioLedgerError(
                        f"execution quantity must be a multiple of board_lot {board_lot}"
                    )
                paid = _yen_notional(
                    event.quantity, event.price_yen, field="buy execution notional"
                )
                if event.reservation_id is None:
                    _require_cash(available_cash, paid, event.event_id)
                    if event.sector is None:
                        raise PortfolioLedgerError("unreserved buy execution requires sector")
                    _check_metadata(metadata, event.ticker, event.sector, event.common_factors)
                    available_cash -= paid
                else:
                    reservation = active.get(event.reservation_id)
                    if reservation is None or reservation.side != "buy":
                        raise PortfolioLedgerError("buy execution requires an active buy order")
                    if event.ticker != reservation.ticker:
                        raise PortfolioLedgerError("execution ticker must match reservation ticker")
                    # Old saved executions may not record a reference. Missing
                    # provenance is not an explicit contradiction of the order.
                    if (
                        event.decision_reference is not None
                        and reservation.decision_reference is not None
                        and event.decision_reference != reservation.decision_reference
                    ):
                        raise PortfolioLedgerError(
                            "buy execution decision reference must match order"
                        )
                    if event.quantity > reservation.remaining_quantity:
                        raise PortfolioLedgerError("execution quantity exceeds reserved quantity")
                    if event.price_yen > reservation.price_guard_yen:
                        raise PortfolioLedgerError(
                            "execution price exceeds reservation price guard"
                        )
                    guarded = _yen_notional(
                        event.quantity, reservation.price_guard_yen, field="filled guarded notional"
                    )
                    reserved_cash -= guarded
                    available_cash += guarded - paid
                    reservation.remaining_quantity -= event.quantity
                    if reservation.remaining_quantity == 0:
                        del active[event.reservation_id]
                seen_executions.add(event.execution_id)
                lots[event.ticker].append(
                    _Lot(
                        Fraction(event.quantity),
                        paid,
                        Fraction(event.quantity),
                        paid,
                        purchase=event,
                    )
                )
                if include_executions:
                    execution_history.append(ExecutionHistoryEntry(event))
            case ExecutionEvent(side="sell"):
                if event.execution_id in seen_executions:
                    raise PortfolioLedgerError(f"execution_id already used: {event.execution_id}")
                if event.reservation_id is not None:
                    reservation = active.get(event.reservation_id)
                    if reservation is None or reservation.side != "sell":
                        raise PortfolioLedgerError("sell execution requires an active sell order")
                    if event.ticker != reservation.ticker:
                        raise PortfolioLedgerError("sell execution ticker must match order")
                    if event.decision_reference != reservation.decision_reference:
                        raise PortfolioLedgerError(
                            "sell execution decision reference must match order"
                        )
                    if event.quantity > reservation.remaining_quantity:
                        raise PortfolioLedgerError("sell execution exceeds ordered quantity")
                    if event.price_yen < reservation.price_guard_yen:
                        raise PortfolioLedgerError("sell execution below limit price")
                # A confirmed conversion applies to the continuous holding,
                # not to which original FIFO lot remains after earlier sales.
                converted_episode = event.ticker in converted_holdings
                if event.quantity % board_lot and not converted_episode:
                    raise PortfolioLedgerError(
                        f"execution quantity must be a multiple of board_lot {board_lot}"
                    )
                if event.reservation_id is None:
                    pending = sum(
                        item.remaining_quantity
                        for item in active.values()
                        if item.side == "sell" and item.ticker == event.ticker
                    )
                    held = sum(lot.quantity for lot in lots[event.ticker])
                    if pending and event.quantity > held - pending:
                        raise PortfolioLedgerError("sell execution exceeds uncommitted holding")
                purchase_lots: list[ConsumedPurchaseLot] | None = [] if include_executions else None
                consumed_cost = _consume_fifo(
                    lots[event.ticker],
                    event.quantity,
                    event.ticker,
                    allow_fractional_cost=converted_episode,
                    purchase_lots=purchase_lots,
                )
                if event.reservation_id is not None:
                    assert reservation is not None
                    reservation.remaining_quantity -= event.quantity
                    if reservation.remaining_quantity == 0:
                        del active[event.reservation_id]
                seen_executions.add(event.execution_id)
                proceeds = _yen_notional(
                    event.quantity, event.price_yen, field="sell execution notional"
                )
                available_cash += proceeds
                gross = proceeds - consumed_cost
                realized_gross_pnl += gross
                if purchase_lots is not None:
                    execution_history.append(
                        ExecutionHistoryEntry(event, gross, tuple(purchase_lots))
                    )
                if not lots[event.ticker]:
                    converted_holdings.discard(event.ticker)
                retire_classification_if_closed(event.ticker)
            case IncomeEvent():
                available_cash += event.amount_yen
                confirmed_income += event.amount_yen
            case CostEvent():
                _require_cash(available_cash, event.amount_yen, event.event_id)
                available_cash -= event.amount_yen
                confirmed_cost += event.amount_yen
            case ConfirmedTaxEvent():
                _require_cash(available_cash, event.amount_yen, event.event_id)
                available_cash -= event.amount_yen
                confirmed_tax += event.amount_yen

    if reserved_cash != sum(
        _yen_notional(
            item.remaining_quantity, item.price_guard_yen, field="active reservation notional"
        )
        for item in active.values()
        if item.side == "buy"
    ):
        raise PortfolioLedgerError("reserved cash does not reconcile to active reservations")
    return ReplayedPortfolioState(
        as_of=as_of,
        available_cash_yen=available_cash,
        reserved_cash_yen=reserved_cash,
        confirmed_income_yen=confirmed_income,
        confirmed_cost_yen=confirmed_cost,
        confirmed_tax_yen=confirmed_tax,
        realized_gross_pnl_yen=realized_gross_pnl,
        active_reservations=active,
        lots=lots,
        metadata=metadata,
        executions=tuple(execution_history),
    )


def reservation_snapshots(state: ReplayedPortfolioState) -> tuple[ReservationSnapshot, ...]:
    """Expose active reservation facts from price-free event replay."""

    return tuple(
        ReservationSnapshot(
            reservation_id=item.reservation_id,
            order_id=item.order_id,
            side=item.side,
            ticker=item.ticker,
            sector=item.sector,
            common_factors=item.common_factors,
            decision_reference=item.decision_reference,
            remaining_quantity=item.remaining_quantity,
            price_guard_yen=item.price_guard_yen,
            reserved_yen=(
                _yen_notional(
                    item.remaining_quantity,
                    item.price_guard_yen,
                    field="reservation snapshot notional",
                )
                if item.side == "buy"
                else 0
            ),
            expires_at=item.expires_at,
            expiry_label=item.expiry_label,
            route_label=item.route_label,
        )
        for item in sorted(state.active_reservations.values(), key=lambda item: item.reservation_id)
    )


def summarize_portfolio(
    document: PortfolioLedgerDocument,
    state: ReplayedPortfolioState,
    prices: Mapping[str, MarketPrice],
    *,
    policy: PolicyConfig = PORTFOLIO_POLICY,
    unresolved_sale_ids: frozenset[str] = frozenset(),
    unresolved_holding_tickers: frozenset[str] = frozenset(),
) -> PortfolioSnapshot:
    """Summarize replay using observed sale-basis evidence, not the last recorded instant."""
    holdings = _holding_snapshots(state.lots, state.metadata, prices, unresolved_holding_tickers)
    deployed_cost = sum(item.deployed_cost_yen for item in holdings)
    market_value = (
        None
        if any(item.market_value_yen is None for item in holdings)
        else sum(item.market_value_yen for item in holdings if item.market_value_yen is not None)
    )
    reservations = reservation_snapshots(state)
    available_cash = state.available_cash_yen
    reserved_cash = state.reserved_cash_yen
    book_capital = available_cash + reserved_cash + deployed_cost
    total_capital = None if market_value is None else available_cash + reserved_cash + market_value
    estimated_tax = estimated_exit_tax_yen(
        holdings,
        rate_bps=document.estimated_exit_tax_rate_bps,
        basis=document.estimated_exit_tax_basis,
    )
    warnings = (
        _portfolio_warnings(
            document,
            as_of=state.as_of,
            holdings=holdings,
            reservations=reservations,
            available_cash=available_cash,
            total_capital=total_capital,
            policy=policy,
        )
        if total_capital is not None and total_capital > 0
        else ()
    )
    return PortfolioSnapshot(
        as_of=state.as_of,
        ledger_as_of=document.as_of,
        portfolio_scope=document.portfolio_scope,
        available_cash_yen=available_cash,
        reserved_cash_yen=reserved_cash,
        deployed_cost_yen=deployed_cost,
        holdings_market_value_yen=market_value,
        confirmed_income_yen=state.confirmed_income_yen,
        confirmed_cost_yen=state.confirmed_cost_yen,
        confirmed_tax_yen=state.confirmed_tax_yen,
        confirmed_cost_tax_yen=state.confirmed_cost_yen + state.confirmed_tax_yen,
        realized_gross_pnl_yen=None if unresolved_sale_ids else state.realized_gross_pnl_yen,
        book_capital_yen=book_capital,
        total_capital_yen=total_capital,
        estimated_exit_tax_rate_bps=document.estimated_exit_tax_rate_bps,
        estimated_exit_tax_basis=document.estimated_exit_tax_basis,
        estimated_exit_tax_yen=estimated_tax,
        holdings=holdings,
        active_reservations=reservations,
        warnings=warnings,
    )


def snapshot_to_payload(snapshot: PortfolioSnapshot) -> dict[str, object]:
    """Convert a snapshot to deterministic YAML/JSON-ready primitives."""

    return {
        "as_of": snapshot.as_of.isoformat(),
        "ledger_as_of": snapshot.ledger_as_of.isoformat(),
        "portfolio_scope": snapshot.portfolio_scope,
        "available_cash_yen": snapshot.available_cash_yen,
        "reserved_cash_yen": snapshot.reserved_cash_yen,
        "deployed_cost_yen": snapshot.deployed_cost_yen,
        "holdings_market_value_yen": round_valuation_yen(snapshot.holdings_market_value_yen),
        "confirmed_income_yen": snapshot.confirmed_income_yen,
        "confirmed_cost_yen": snapshot.confirmed_cost_yen,
        "confirmed_tax_yen": snapshot.confirmed_tax_yen,
        "confirmed_cost_tax_yen": snapshot.confirmed_cost_tax_yen,
        "realized_gross_pnl_yen": snapshot.realized_gross_pnl_yen,
        "book_capital_yen": snapshot.book_capital_yen,
        "total_capital_yen": round_valuation_yen(snapshot.total_capital_yen),
        "estimated_exit_tax_rate_bps": snapshot.estimated_exit_tax_rate_bps,
        "estimated_exit_tax_basis": snapshot.estimated_exit_tax_basis,
        "estimated_exit_tax_yen": snapshot.estimated_exit_tax_yen,
        "holdings": [
            {
                "ticker": holding.ticker,
                "sector": holding.sector,
                "common_factors": list(holding.common_factors),
                "quantity": holding.quantity,
                **({"quantity_unresolved": True} if holding.quantity_unresolved else {}),
                "deployed_cost_yen": holding.deployed_cost_yen,
                "market_price_yen": None
                if holding.market_price_yen is None
                else _price_payload(holding.market_price_yen),
                "market_price_as_of": None
                if holding.market_price_as_of is None
                else holding.market_price_as_of.isoformat(),
                "market_price_source_kind": holding.market_price_source_kind,
                "market_price_basis": holding.market_price_basis,
                "market_price_source_ref": holding.market_price_source_ref,
                "market_value_yen": round_valuation_yen(holding.market_value_yen),
            }
            for holding in snapshot.holdings
        ],
        "active_reservations": [
            {
                "reservation_id": reservation.reservation_id,
                "order_id": reservation.order_id,
                "side": reservation.side,
                "ticker": reservation.ticker,
                "sector": reservation.sector,
                "common_factors": list(reservation.common_factors),
                "remaining_quantity": reservation.remaining_quantity,
                "price_guard_yen": _price_payload(reservation.price_guard_yen),
                "reserved_yen": reservation.reserved_yen,
                "expires_at": (
                    reservation.expires_at.isoformat()
                    if reservation.expires_at is not None
                    else None
                ),
                "expiry_label": reservation.expiry_label,
                "route_label": reservation.route_label,
            }
            for reservation in snapshot.active_reservations
        ],
        "warnings": [
            {
                "code": warning.code,
                "scope": warning.scope,
                "key": warning.key,
                "actual_pct": warning.actual_pct,
                "warning_pct": warning.warning_pct,
                "overridden": warning.overridden,
                "override_id": warning.override_id,
                "override_reason": warning.override_reason,
                "override_expires_at": (
                    warning.override_expires_at.isoformat()
                    if warning.override_expires_at is not None
                    else None
                ),
            }
            for warning in snapshot.warnings
        ],
    }


def _require_cash(available: int, required: int, event_id: str) -> None:
    if required > available:
        raise PortfolioLedgerError(
            f"insufficient available cash at {event_id}: required {required}, available {available}"
        )


def _yen_notional(quantity: int, price: Decimal, *, field: str) -> int:
    notional = price * quantity
    if notional != notional.to_integral_value():
        raise PortfolioLedgerError(f"{field} must reconcile to whole yen")
    return int(notional)


def round_valuation_yen(value: ValuationYen | None) -> int | None:
    """Keep the whole-yen output contract; do not round inputs, flows or marks before summing."""
    return (
        int(value.to_integral_value(rounding=ROUND_HALF_UP))
        if isinstance(value, Decimal)
        else value
    )


def _reference_mark(quantity: int, price: Decimal) -> ValuationYen:
    amount = quantity * price
    # Preserve the previous exact representation of whole-yen values (including in L3 inputs).
    return int(amount) if amount == amount.to_integral_value() else amount


def _price_payload(price: Decimal) -> int | float:
    if price == price.to_integral_value():
        return int(price)
    return float(price)


def _check_metadata(
    metadata: dict[str, tuple[str, tuple[str, ...]]],
    ticker: str,
    sector: str,
    common_factors: tuple[str, ...],
) -> None:
    observed = (sector, common_factors)
    existing = metadata.setdefault(ticker, observed)
    if existing != observed:
        raise PortfolioLedgerError(f"inconsistent sector/common_factors for ticker {ticker}")


def _consume_fifo(
    lots: list[_Lot],
    quantity: int,
    ticker: str,
    *,
    allow_fractional_cost: bool,
    purchase_lots: list[ConsumedPurchaseLot] | None,
) -> int:
    available = sum(lot.quantity for lot in lots)
    if quantity > available:
        raise PortfolioLedgerError(
            f"sell quantity exceeds repository holding for {ticker}: {quantity} > {available}"
        )
    remaining = Fraction(quantity)
    consumed_cost = 0
    while remaining:
        lot = lots[0]
        consumed = min(lot.quantity, remaining)
        if (
            not allow_fractional_cost
            and (lot.allocation_cost_yen * consumed / lot.allocation_quantity).denominator != 1
        ):
            raise PortfolioLedgerError("sell FIFO cost must resolve to whole yen")
        lot.consumed_quantity += consumed
        # Cumulative whole-yen FIFO allocation preserves the original total and
        # is independent of splitting one reported sale into partial fills.
        allocated = int(lot.allocation_cost_yen * lot.consumed_quantity // lot.allocation_quantity)
        cost = allocated - (lot.allocation_cost_yen - lot.cost_yen)
        lot.cost_yen -= cost
        consumed_cost += cost
        if purchase_lots is not None:
            purchase_lots.append(ConsumedPurchaseLot(lot.purchase, consumed, cost, lot.converted))
        lot.quantity -= consumed
        remaining -= consumed
        if lot.quantity == 0:
            lots.pop(0)
    return consumed_cost


def _holding_snapshots(
    lots: Mapping[str, list[_Lot]],
    metadata: Mapping[str, tuple[str, tuple[str, ...]]],
    prices: Mapping[str, MarketPrice],
    unresolved_holding_tickers: frozenset[str],
) -> tuple[HoldingSnapshot, ...]:
    holdings: list[HoldingSnapshot] = []
    for ticker, ticker_lots in sorted(lots.items()):
        exact_quantity = sum((lot.quantity for lot in ticker_lots), Fraction(0))
        if exact_quantity.denominator != 1:
            raise PortfolioLedgerError("fractional position settlement is not supported")
        quantity = int(exact_quantity)
        if quantity == 0:
            continue
        sector, factors = metadata[ticker]
        deployed = sum(lot.cost_yen for lot in ticker_lots)
        quantity_unresolved = ticker in unresolved_holding_tickers
        market_price = None if quantity_unresolved else prices.get(ticker)
        holdings.append(
            HoldingSnapshot(
                ticker=ticker,
                sector=sector,
                common_factors=factors,
                quantity=quantity,
                deployed_cost_yen=deployed,
                market_price_yen=None if market_price is None else market_price.price_yen,
                market_price_as_of=None if market_price is None else market_price.price_as_of,
                market_price_source_kind=None if market_price is None else market_price.source_kind,
                market_price_basis=None if market_price is None else market_price.price_basis,
                market_price_source_ref=None if market_price is None else market_price.source_ref,
                market_value_yen=None
                if market_price is None
                else _reference_mark(quantity, market_price.price_yen),
                quantity_unresolved=quantity_unresolved,
            )
        )
    return tuple(holdings)


def estimated_exit_tax_yen(
    holdings: tuple[HoldingSnapshot, ...], *, rate_bps: int | None, basis: str | None
) -> int | None:
    """Return the configured FIFO gross-unrealized-gain tax estimate.

    The ledger aggregate uses this deliberately small
    estimate. It is not an account-tax engine: confirmed tax, fees, loss
    offsets, and account type remain separate ledger facts.
    """
    if rate_bps is None or basis is None:
        return None
    if basis != "ledger_fifo_gross_unrealized_gain":
        raise ValueError(f"unsupported estimated exit tax basis: {basis}")
    if any(holding.market_value_yen is None for holding in holdings):
        return None
    unrealized_gain = sum(
        max(0, holding.market_value_yen - holding.deployed_cost_yen)
        for holding in holdings
        if holding.market_value_yen is not None
    )
    return int(unrealized_gain * rate_bps // 10_000)


def active_human_overrides(
    overrides: tuple[HumanOverride, ...],
    *,
    as_of: datetime,
    policy: PolicyConfig = PORTFOLIO_POLICY,
) -> dict[tuple[str, str], HumanOverride]:
    """Validate price-independent override constraints and resolve them at one instant."""
    max_override_days = policy["cash_management"]["override_max_days"]
    active_overrides: dict[tuple[str, str], HumanOverride] = {}
    for override in overrides:
        duration_days = (override.expires_at - override.approved_at).total_seconds() / 86_400
        if duration_days > max_override_days:
            raise PortfolioLedgerError(
                f"override {override.override_id} exceeds {max_override_days:g} days"
            )
        if override.approved_at <= as_of < override.expires_at:
            key = (override.scope, override.key)
            if key in active_overrides:
                raise PortfolioLedgerError(f"multiple active overrides for {key}")
            active_overrides[key] = override

    return active_overrides


def _portfolio_warnings(
    document: PortfolioLedgerDocument,
    *,
    as_of: datetime,
    holdings: tuple[HoldingSnapshot, ...],
    reservations: tuple[ReservationSnapshot, ...],
    available_cash: int,
    total_capital: ValuationYen,
    policy: PolicyConfig,
) -> tuple[PortfolioWarning, ...]:
    cash_policy = policy["cash_management"]
    risk_policy = policy["risk_budget"]
    active_overrides = active_human_overrides(document.overrides, as_of=as_of, policy=policy)

    ticker_exposure: dict[str, ValuationYen] = defaultdict(int)
    sector_exposure: dict[str, ValuationYen] = defaultdict(int)
    factor_exposure: dict[str, ValuationYen] = defaultdict(int)
    for holding in holdings:
        assert holding.market_value_yen is not None
        ticker_exposure[holding.ticker] += holding.market_value_yen
        sector_exposure[holding.sector] += holding.market_value_yen
        for factor in holding.common_factors:
            factor_exposure[factor] += holding.market_value_yen
    for reservation in reservations:
        ticker_exposure[reservation.ticker] += reservation.reserved_yen
        sector_exposure[reservation.sector] += reservation.reserved_yen
        for factor in reservation.common_factors:
            factor_exposure[factor] += reservation.reserved_yen

    warnings: list[PortfolioWarning] = []
    warning_specs = (
        ("ticker", ticker_exposure, risk_policy["max_ticker_concentration_pct"]),
        ("sector", sector_exposure, risk_policy["max_sector_concentration_pct"]),
        ("common_factor", factor_exposure, risk_policy["max_common_factor_concentration_pct"]),
    )
    for scope, exposures, threshold in warning_specs:
        warning_pct = float(threshold)
        for scope_key, exposure in sorted(exposures.items()):
            raw_actual_pct = float(exposure * 100 / total_capital)
            actual_pct = round(raw_actual_pct, 2)
            if raw_actual_pct > warning_pct:
                warnings.append(
                    _warning(
                        code=f"portfolio.{scope}-concentration",
                        scope=scope,
                        key=scope_key,
                        exposure_yen=exposure,
                        actual_pct=actual_pct,
                        warning_pct=warning_pct,
                        overrides=active_overrides,
                    )
                )

    raw_dry_powder_pct = float(available_cash * 100 / total_capital)
    dry_powder_pct = round(raw_dry_powder_pct, 2)
    dry_powder_warning = float(cash_policy["dry_powder_warning_pct"])
    if raw_dry_powder_pct < dry_powder_warning:
        warnings.append(
            _warning(
                code="portfolio.dry-powder",
                scope="dry_powder",
                key="portfolio",
                exposure_yen=available_cash,
                actual_pct=dry_powder_pct,
                warning_pct=dry_powder_warning,
                overrides=active_overrides,
            )
        )
    return tuple(warnings)


def _warning(
    *,
    code: str,
    scope: str,
    key: str,
    exposure_yen: ValuationYen,
    actual_pct: float,
    warning_pct: float,
    overrides: Mapping[tuple[str, str], HumanOverride],
) -> PortfolioWarning:
    override = overrides.get((scope, key))
    return PortfolioWarning(
        code=code,
        scope=scope,
        key=key,
        exposure_yen=exposure_yen,
        actual_pct=actual_pct,
        warning_pct=warning_pct,
        overridden=override is not None,
        override_id=override.override_id if override else None,
        override_reason=override.reason if override else None,
        override_expires_at=override.expires_at if override else None,
    )
