"""Admit a bounded, fixed US SIP series to the existing technical model, offline."""

from __future__ import annotations

import json
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from hashlib import sha256
from math import isfinite
from zoneinfo import ZoneInfo

from baibai_engine.data_collection.providers.alpaca import BarsCapture
from baibai_engine.data_collection.providers.alpaca_calendar import AlpacaCalendarReading
from baibai_engine.machine_analysis.generation.contracts import GeneratedModel
from baibai_engine.machine_analysis.models.market_context.us_industry import (
    US_INDUSTRY_BENCHMARKS,
    USIndustryMarketObservation,
    calculate_us_industry_market_observation,
)
from baibai_engine.machine_analysis.models.technical_analysis.calculations import (
    TECHNICAL_CALCULATION_REVISION,
)
from baibai_engine.machine_analysis.models.technical_analysis.generation import (
    generate_technical_observations,
)
from baibai_engine.machine_analysis.models.technical_analysis.price_path import (
    PRICE_PATH_REVISION,
    observe_price_path,
)
from baibai_engine.machine_analysis.observations.prices.price_models import PriceBar
from baibai_engine.machine_analysis.observations.prices.price_observation import (
    PriceCalendar,
    PriceDayState,
)
from baibai_engine.machine_analysis.observations.prices.us_sip_coverage import (
    AlpacaSIPDailyBatch,
    inspect_alpaca_sip_daily_batch,
)
from baibai_engine.machine_analysis.observations.stocks.listing_master_file import (
    ALPACA_ASSETS_SOURCE,
    decode_current_listing_master,
)
from baibai_engine.machine_analysis.screening.policies.technical_discovery import (
    TechnicalDiscovery,
    evaluate_us_technical_strategy,
)
from baibai_engine.machine_analysis.screening.us_financial_projection import (
    USFinancialPublicationInput,
)
from baibai_engine.primitives.json import canonical_json
from baibai_jobs.integration.us_daily_plan import (
    TECHNICAL_CLOSED_REQUEST_PREFIX,
    TECHNICAL_STARTER_SESSIONS,
    TECHNICAL_TRIAL_REQUEST_PREFIX,
    USPriceTarget,
    USTechnicalSampleKey,
    plan_us_technical_scope,
    starter_history_first,
)

US_TECHNICAL_CALCULATION_REVISION = f"{TECHNICAL_CALCULATION_REVISION}-us-split-trade-count-v1"

_READ_SEMANTICS = "fixed_vendor_split_at_receipt_not_original_vintage"
_NY = ZoneInfo("America/New_York")


@dataclass(frozen=True, slots=True)
class USDiscoveryRow:
    target: USPriceTarget
    technical: TechnicalDiscovery
    missing_current: bool


@dataclass(slots=True)
class _SplitSeries:
    bars: list[PriceBar]
    historical_no_trade_days: set[date]


@dataclass(frozen=True, slots=True)
class _IndustryCloses:
    previous_session: date
    received_at: datetime
    closes: dict[str, dict[date, float]]


@dataclass(frozen=True, slots=True)
class USTechnicalInput:
    listing_session: date
    price_session: date
    closed_at: datetime
    cutoff_at: datetime
    listing_sha256: str
    listing_source: str
    listing_received_at: datetime
    models: tuple[GeneratedModel, ...]
    rows: tuple[USDiscoveryRow, ...]
    _industry_closes: _IndustryCloses | None = None
    previous_roster_session: date | None = None

    @property
    def missing_current(self) -> tuple[USPriceTarget, ...]:
        return tuple(row.target for row in self.rows if row.missing_current)

    def require_publication_scope(self) -> None:
        """Keep the admitted roster and the completed SIP session as distinct dates."""
        previous = self.previous_roster_session
        if (
            self.listing_source != ALPACA_ASSETS_SOURCE
            or self.listing_session > self.price_session
            or (previous is None and self.listing_session != self.price_session)
            or (previous is not None and previous >= self.price_session)
            or self.listing_received_at.utcoffset() is None
            or self.listing_received_at.astimezone(_NY).date() != self.listing_session
            or self.listing_received_at >= self.closed_at
        ):
            raise ValueError("US discovery candidates require the exact pre-close Alpaca scope")

    def candidate_targets(self) -> tuple[USPriceTarget, ...]:
        """Technical matches only; published research membership may also use financials."""
        self.require_publication_scope()
        return tuple(row.target for row in self.rows if row.technical.state == "matched")

    def industry_observation(self, *, split_sha256: str) -> USIndustryMarketObservation | None:
        """Bind already admitted split closes to the exact verified wire digest."""
        industry = self._industry_closes
        if industry is None:
            return None
        return calculate_us_industry_market_observation(
            previous_session=industry.previous_session,
            latest_session=self.price_session,
            us_session_close_at=self.closed_at,
            received_at=industry.received_at,
            split_sha256=split_sha256,
            closes=industry.closes,
            cutoff_at=self.cutoff_at,
        )


@dataclass(frozen=True, slots=True)
class ReadyUSSplit:
    """An admitted current split input bound to its received evidence and exact raw day."""

    technical: USTechnicalInput
    sha256: str
    raw_sha256: str
    financial: USFinancialPublicationInput | None = None
    us_industry: USIndustryMarketObservation | None = None


@dataclass(frozen=True, slots=True)
class USTechnicalTrial:
    listing_session: date
    price_session: date
    model: GeneratedModel


def _fixed_panel(
    captures: Iterable[BarsCapture],
    *,
    days: tuple[date, ...],
    first: Mapping[str, int],
    not_before: datetime,
    cutoff: datetime,
    trial: bool,
    closed_session_pin: bool,
    collect_industry: bool,
) -> tuple[dict[str, _SplitSeries], _IndustryCloses | None] | None:
    by_day = {day: index for index, day in enumerate(days)}
    series = {symbol: _SplitSeries([], set()) for symbol in first}
    seen: set[str] = set()
    industry_days = days[-2:]
    industry_prices: dict[str, dict[date, float]] = (
        {symbol: {} for symbol in US_INDUSTRY_BENCHMARKS}
        if collect_industry
        and len(industry_days) == 2
        and all(symbol in first for symbol in US_INDUSTRY_BENCHMARKS)
        else {}
    )
    industry_received: datetime | None = None
    for capture in captures:
        query = capture.query
        lo = by_day.get(query.start)
        if (
            capture.request_id.startswith(TECHNICAL_TRIAL_REQUEST_PREFIX) != trial
            or capture.request_id.startswith(TECHNICAL_CLOSED_REQUEST_PREFIX) != closed_session_pin
            or query.feed != "sip"
            or query.adjustment != "split"
            or query.symbol_asof != "-"
            or lo is None
            or query.end != days[-1]
            or any(first.get(symbol) != lo or symbol in seen for symbol in query.symbols)
            or any(not not_before <= page.response.received_at <= cutoff for page in capture.pages)
        ):
            return None
        batch = AlpacaSIPDailyBatch(query, days[lo:])
        coverage = inspect_alpaca_sip_daily_batch(batch, capture)
        if coverage.failure is not None:
            return None
        seen.update(query.symbols)
        for row in coverage.observations:
            price = float(row.close)
            if not isfinite(price) or price <= 0:
                return None
            entry = series[row.returned_symbol]
            entry.bars.append(PriceBar(row.trade_date, price, None))
            # Preserve the adjusted mark for indicators, not traded-return endpoints.
            if row.trade_date < days[-1] and row.volume == 0 and row.trade_count == 0:
                entry.historical_no_trade_days.add(row.trade_date)
            if (
                row.returned_symbol in industry_prices
                and row.trade_date in industry_days
                and row.volume > 0
            ):
                industry_prices[row.returned_symbol][row.trade_date] = price
                received = max(source.received_at for source in row.sources)
                industry_received = (
                    received if industry_received is None else max(industry_received, received)
                )
    # Failed/unattempted requests cannot establish absence. Complete requests can:
    # retain only the subjects with a current close, never promote older prices.
    if seen != first.keys():
        return None
    selected = {
        symbol: entry
        for symbol, entry in series.items()
        if entry.bars and entry.bars[-1].traded_at == days[-1]
    }
    if not selected:
        return None
    industry = (
        _IndustryCloses(industry_days[0], industry_received, industry_prices)
        if industry_received is not None
        and all(len(prices) == len(industry_days) for prices in industry_prices.values())
        else None
    )
    return selected, industry


def _admit_models(
    *,
    listing_bytes: bytes,
    captured_listing_sha256: str,
    calendars: Iterable[AlpacaCalendarReading],
    captures: Iterable[BarsCapture],
    cutoff: datetime,
    last_admitted_session: date | None = None,
    sample: USTechnicalSampleKey | None = None,
    closed_session_pin: bool = False,
    previous_session: date | None = None,
    expected_price_session: date | None = None,
    starter: bool = False,
    collect_industry: bool = False,
) -> USTechnicalInput | USTechnicalTrial | None:
    if cutoff.utcoffset() is None:
        raise ValueError("US technical cutoff requires a timezone")
    if sha256(listing_bytes).hexdigest() != captured_listing_sha256:
        return None
    current = decode_current_listing_master(listing_bytes).get("US")
    scope = plan_us_technical_scope(
        current,
        calendars,
        cutoff=cutoff,
        sample=sample,
        closed_session_pin=closed_session_pin,
        previous_session=previous_session,
        expected_price_session=expected_price_session,
    )
    if scope is None or current is None:
        return None
    session = scope.calendar.as_of
    if last_admitted_session is not None and session <= last_admitted_session:
        return None
    first = starter_history_first(scope) if starter else scope.first
    panel = _fixed_panel(
        captures,
        days=scope.calendar.trading_dates,
        first=first,
        not_before=scope.not_before,
        cutoff=cutoff,
        trial=sample is not None,
        closed_session_pin=closed_session_pin,
        collect_industry=collect_industry,
    )
    if panel is None:
        return None
    series, industry = panel
    models = {
        target: _technical_model(
            target.listing_key,
            target.instrument_id,
            entry.bars,
            scope.calendar,
            first[target.listing_key[1]],
            starter=starter,
            identity_first=scope.first[target.listing_key[1]],
            historical_no_trade_days=entry.historical_no_trade_days,
        )
        for target in scope.targets
        if (entry := series.get(target.listing_key[1])) is not None
    }
    if sample is not None:
        (model,) = models.values()
        return USTechnicalTrial(scope.listing_session, session, model)
    return USTechnicalInput(
        listing_session=scope.listing_session,
        price_session=session,
        closed_at=scope.closed_at,
        cutoff_at=cutoff,
        listing_sha256=captured_listing_sha256,
        listing_source=current.source,
        listing_received_at=current.received_at,
        models=tuple(models.values()),
        rows=tuple(
            USDiscoveryRow(
                target,
                evaluate_us_technical_strategy(
                    target.instrument_id, model=models.get(target), price_session=session
                ),
                missing_current=target not in models,
            )
            for target in scope.targets
        ),
        _industry_closes=industry,
        previous_roster_session=previous_session,
    )


def admit_us_technical_input(
    *,
    listing_bytes: bytes,
    captured_listing_sha256: str,
    calendars: Iterable[AlpacaCalendarReading],
    captures: Iterable[BarsCapture],
    cutoff: datetime,
    last_admitted_session: date | None = None,
    closed_session_pin: bool = False,
) -> USTechnicalInput | None:
    """Use fixed full-scope split captures, not a trial or the one-day raw L3 packet."""
    result = _admit_models(
        listing_bytes=listing_bytes,
        captured_listing_sha256=captured_listing_sha256,
        calendars=calendars,
        captures=captures,
        cutoff=cutoff,
        last_admitted_session=last_admitted_session,
        closed_session_pin=closed_session_pin,
    )
    assert result is None or isinstance(result, USTechnicalInput)
    return result


def admit_us_technical_trial(
    *,
    listing_bytes: bytes,
    captured_listing_sha256: str,
    calendars: Iterable[AlpacaCalendarReading],
    captures: Iterable[BarsCapture],
    cutoff: datetime,
    sample: USTechnicalSampleKey,
) -> USTechnicalTrial | None:
    """Make a diagnostic model without admitting a sample to the full-input path."""
    result = _admit_models(
        listing_bytes=listing_bytes,
        captured_listing_sha256=captured_listing_sha256,
        calendars=calendars,
        captures=captures,
        cutoff=cutoff,
        sample=sample,
    )
    assert result is None or isinstance(result, USTechnicalTrial)
    return result


def _technical_model(
    key: tuple[str, str],
    instrument_id: str,
    bars: Sequence[PriceBar],
    calendar: PriceCalendar,
    first: int,
    *,
    starter: bool = False,
    identity_first: int | None = None,
    historical_no_trade_days: Collection[date] = (),
) -> GeneratedModel:
    day_states: dict[date, PriceDayState] = {
        bar.traded_at: "no_trade" if bar.traded_at in historical_no_trade_days else "priced"
        for bar in bars
    }
    path = observe_price_path(bars, calendar=calendar, day_states=day_states).payload
    path["calculation_revision"] = f"{PRICE_PATH_REVISION}-us-split-trade-count-v1"
    path["row_state_basis"] = "alpaca_sip_split_daily_ohlcv_and_historical_trade_count"
    path["no_trade_reason"] = (
        "provider_zero_historical_trade_count" if historical_no_trade_days else None
    )
    # The vendor's adjustment vintage is not the target NY session.
    path["adjustment_as_of"] = None
    path["read_semantics"] = _READ_SEMANTICS
    payload = generate_technical_observations(
        bars, as_of=calendar.as_of, trading_dates=calendar.trading_dates, price_path=path
    )
    return GeneratedModel(
        model_id="technical_analysis",
        subject=instrument_id,
        calculation_revision=US_TECHNICAL_CALCULATION_REVISION,
        payload=json.loads(
            canonical_json(
                {
                    **payload,
                    "calculation_revision": US_TECHNICAL_CALCULATION_REVISION,
                    "market": "US",
                    "primary_mic": key[0],
                    "ticker": key[1],
                    "price_source": "alpaca_sip_daily_split",
                    "price_unit": "USD_per_share",
                    "rsi_seed_scope": "retained_ny_sessions",
                    "read_semantics": _READ_SEMANTICS,
                    "history_scope_start": calendar.trading_dates[first],
                    "earlier_current_key_history": (
                        "unverified"
                        if first and (identity_first is None or first == identity_first)
                        else "outside_window"
                    ),
                    **(
                        {"max_split_history_sessions": TECHNICAL_STARTER_SESSIONS}
                        if starter
                        else {}
                    ),
                }
            )
        ),
    )
