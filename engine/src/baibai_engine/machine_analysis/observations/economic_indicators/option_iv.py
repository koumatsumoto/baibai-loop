"""Compute IV level, put skew and term difference from a Nikkei 225 option chain.

These pure functions consume provider rows without fetching or storing data.
The outputs are volatility points, not monetary insurance premiums or a direct
measurement of investor fear. They support interpretation, not trading signals.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from math import isfinite

# Fewer than seven days to expiry can distort the reading; keep day seven itself.
MIN_DAYS_TO_EXPIRY = 7
TARGET_DAYS = 30
# Use relative strikes so the skew and basis band follow the index level.
SKEW_PUT_MONEYNESS = 0.95
BASIS_BAND = 0.10
# Operational tolerances, not proof of a pricing error. With only two strikes
# a single bad pair can decide the gap. See docs/reference/model-observations.md#option-iv.
MAX_BASIS_GAP = 12.0
MIN_BASIS_PAIRS = 3
# A calculation cutoff, not a provider sentinel: retain 1.0 in the source.
MIN_USABLE_VOLATILITY = 1.0
PUT = "1"
CALL = "2"
# Emergency margin days can include two snapshots on different pricing bases.
# Only the settlement copy can contribute to these readings.
SETTLEMENT_SNAPSHOT = "002"


@dataclass(frozen=True, slots=True, kw_only=True)
class OptionQuote:
    """One contract's fields, already parsed out of the provider payload."""

    put_call: str
    strike: float
    expiry: date
    implied_volatility: float
    underlying: float


@dataclass(frozen=True, slots=True, kw_only=True)
class OptionIvReadings:
    """One day's readings, in volatility points. None where the chain cannot say."""

    iv_30d: float | None = None
    iv_skew: float | None = None
    iv_term: float | None = None


@dataclass(frozen=True, slots=True)
class _ExpiryReading:
    days: int
    level: float
    skew: float | None
    basis_ok: bool


def option_iv_readings(quotes: Sequence[OptionQuote], asof: date) -> OptionIvReadings:
    """Use the nearest two priced expiries. Only level and skew target 30 days."""
    by_expiry = usable_expiries(quotes, asof)
    priced = (
        reading
        for expiry in sorted(by_expiry)
        if (reading := _read_expiry(by_expiry[expiry], (expiry - asof).days)) is not None
    )
    near = next(priced, None)
    if near is None:
        return OptionIvReadings()
    far = next(priced, None)
    level, skew = _constant_maturity(near, far)
    return OptionIvReadings(
        iv_30d=level,
        iv_skew=skew,
        iv_term=(
            far.level - near.level if far is not None and near.basis_ok and far.basis_ok else None
        ),
    )


def _read_expiry(quotes: Sequence[OptionQuote], days: int) -> _ExpiryReading | None:
    pairs = _paired_iv(quotes)
    if not pairs:
        return None
    # Use one spot for ATM, basis and skew. A single slipped decimal must not
    # relocate the entire smile, so use the median across all eligible quotes.
    spot = _median([q.underlying for q in quotes])
    strike = min(pairs, key=lambda k: (abs(k - spot), k))
    put, call = pairs[strike]
    gap = _basis_gap(pairs, spot)
    basis_ok = gap is not None and abs(gap) <= MAX_BASIS_GAP
    # Symmetric basis errors cancel in the level, not necessarily one-sided errors.
    # A missing downside put invalidates skew alone, not the term difference.
    return _ExpiryReading(
        days=days,
        level=(put + call) / 2,
        skew=_skew(quotes, spot) if basis_ok else None,
        basis_ok=basis_ok,
    )


def _paired_iv(quotes: Sequence[OptionQuote]) -> dict[float, tuple[float, float]]:
    puts = {q.strike: q.implied_volatility for q in quotes if q.put_call == PUT}
    calls = {q.strike: q.implied_volatility for q in quotes if q.put_call == CALL}
    return {strike: (put, calls[strike]) for strike, put in puts.items() if strike in calls}


def basis_gap(quotes: Sequence[OptionQuote]) -> float | None:
    """Median near-money put minus call IV, in volatility points."""
    return _basis_gap(_paired_iv(quotes), _median([q.underlying for q in quotes]))


def _basis_gap(pairs: dict[float, tuple[float, float]], spot: float) -> float | None:
    low, high = spot * (1 - BASIS_BAND), spot * (1 + BASIS_BAND)
    gaps = [put - call for strike, (put, call) in pairs.items() if low <= strike <= high]
    return _median(gaps) if len(gaps) >= MIN_BASIS_PAIRS else None


def _constant_maturity(
    near: _ExpiryReading, far: _ExpiryReading | None
) -> tuple[float | None, float | None]:
    """A 30-day observation stands alone. Interpolate only across a bracket."""
    if near.days == TARGET_DAYS:
        return near.level, near.skew
    if far is None:
        return None, None
    if far.days == TARGET_DAYS:
        return far.level, far.skew
    if not near.days < TARGET_DAYS < far.days:
        return None, None

    # Levels interpolate annualized variance, not total variance.
    weight = (far.days - TARGET_DAYS) / (far.days - near.days)
    variance = weight * near.level**2 + (1 - weight) * far.level**2
    level = float(variance**0.5)
    if near.skew is None or far.skew is None:
        return level, None

    # Skew uses inverse square-root maturity rather than calendar distance.
    near_root, far_root = near.days**-0.5, far.days**-0.5
    skew_weight = (TARGET_DAYS**-0.5 - far_root) / (near_root - far_root)
    return level, float(skew_weight * near.skew + (1 - skew_weight) * far.skew)


def _median(values: Sequence[float]) -> float:
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / 2


def usable_expiries(quotes: Sequence[OptionQuote], asof: date) -> dict[date, list[OptionQuote]]:
    grouped: dict[date, list[OptionQuote]] = {}
    for quote in quotes:
        if (quote.expiry - asof).days < MIN_DAYS_TO_EXPIRY:
            continue
        if quote.implied_volatility <= MIN_USABLE_VOLATILITY:
            continue
        # Nonpositive pricing coordinates cannot define a usable moneyness.
        # A zero strike can still be the nearest if other strikes are far away.
        if quote.underlying <= 0 or quote.strike <= 0:
            continue
        grouped.setdefault(quote.expiry, []).append(quote)
    return grouped


def _skew(quotes: Sequence[OptionQuote], underlying: float) -> float | None:
    # Both legs are puts; a missing call at the wing must not remove a valid put.
    wing = _nearest(quotes, PUT, underlying * SKEW_PUT_MONEYNESS)
    money = _nearest(quotes, PUT, underlying)
    # Sparse chains can map both targets to one contract. That is missing
    # downside evidence, distinct from two observed IVs that happen to agree.
    if wing is None or money is None or wing.strike >= money.strike:
        return None
    return wing.implied_volatility - money.implied_volatility


def _nearest(quotes: Sequence[OptionQuote], put_call: str, target: float) -> OptionQuote | None:
    return min(
        (quote for quote in quotes if quote.put_call == put_call),
        key=lambda quote: (abs(quote.strike - target), quote.strike),
        default=None,
    )


def settlement_rows(
    records: Sequence[Mapping[str, object]],
) -> list[Mapping[str, object]]:
    """Require a positive settlement marker; an unmarked quote may be another snapshot."""
    return [
        record
        for record in records
        if str(record.get("EmMrgnTrgDiv") or "").strip() == SETTLEMENT_SNAPSHOT
    ]


def quotes_from_records(records: Sequence[Mapping[str, object]]) -> list[OptionQuote]:
    """Parse provider rows, dropping any the readings cannot use.

    Dropping rather than failing: a chain always carries contracts with no quote,
    and a day is still readable without them.
    """
    quotes: list[OptionQuote] = []
    seen: set[tuple[date, float, str]] = set()
    for record in settlement_rows(records):
        expiry = as_date(record.get("SQD"))
        strike = _as_float(record.get("Strike"))
        volatility = _as_float(record.get("IV"))
        underlying = _as_float(record.get("UnderPx"))
        put_call = str(record.get("PCDiv") or "").strip()
        if expiry is None or strike is None or volatility is None or underlying is None:
            continue
        if put_call not in {PUT, CALL}:
            continue
        key = (expiry, strike, put_call)
        if key in seen:
            raise ValueError(
                f"duplicate settlement option contract: {expiry}, {strike:g}, {put_call}"
            )
        seen.add(key)
        quotes.append(
            OptionQuote(
                put_call=put_call,
                strike=strike,
                expiry=expiry,
                implied_volatility=volatility,
                underlying=underlying,
            )
        )
    return quotes


def _as_float(value: object) -> float | None:
    if type(value) is float:
        return value if isfinite(value) else None
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        return None
    try:
        parsed = float(value)
    except (OverflowError, ValueError):
        return None
    return parsed if isfinite(parsed) else None


def as_date(value: object) -> date | None:
    """Read the native JSON date string without DataFrame timestamp coercion."""
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None
