"""Read exact US daily-close evidence from fixed Alpaca sources."""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, timezone
from decimal import Context, Decimal, localcontext
from typing import Annotated, Literal, cast

from pydantic import (
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    ValidatorFunctionWrapHandler,
    WrapValidator,
)

from baibai_engine.data_collection.providers.alpaca import BarsCapture
from baibai_engine.data_collection.providers.alpaca_sip_native import (
    AlpacaSIPDayBar,
    SavedAlpacaSIPDay,
)
from baibai_engine.machine_analysis.observations.prices.alpaca_normalization import (
    normalize_alpaca_daily_bars,
)
from baibai_engine.primitives.numbers import finite_decimal
from baibai_engine.primitives.stocks import PrimaryUSVenue

type Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
type Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
_USD_INPUT_DIGITS = 16
# Align the largest admitted integer and fractional scales, with one carry digit.
_USD_VALIDATION_CONTEXT = Context(prec=2 * _USD_INPUT_DIGITS + 1)


def _exact_usd(value: object, validate: ValidatorFunctionWrapHandler) -> Decimal:
    amount = finite_decimal(value)
    if amount:
        # Pydantic's fallback Decimal.normalize() can round before counting.
        # Count without arithmetic and keep the original Decimal for serialization.
        _, digits, exponent = amount.as_tuple()
        assert isinstance(exponent, int)
        significant = len(digits)
        while digits[significant - 1] == 0:
            significant -= 1
            exponent += 1
        if max(significant + max(0, exponent), -exponent) > _USD_INPUT_DIGITS:
            raise ValueError(f"Decimal input should have no more than {_USD_INPUT_DIGITS} digits")
    with localcontext(_USD_VALIDATION_CONTEXT):
        return cast("Decimal", validate(amount))


type USD = Annotated[
    Decimal,
    BeforeValidator(finite_decimal),
    Field(ge=0, max_digits=_USD_INPUT_DIGITS),
    WrapValidator(_exact_usd),
]
type Price = Annotated[USD, Field(gt=0)]


def _exact_observation_clock(value: object) -> datetime:
    if isinstance(value, datetime):
        stamp = value
    elif (
        isinstance(value, str)
        and not value.endswith("-00:00")
        and re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
            r"(?:\.[0-9]{1,6}0*)?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])",
            value,
        )
    ):
        stamp = datetime.fromisoformat(value)
    else:
        raise ValueError("observation requires an exact, offset-aware time")
    offset = stamp.utcoffset()
    if offset is None:
        raise ValueError("observation requires an exact, offset-aware time")
    try:
        utc = stamp.astimezone(UTC)
    except OverflowError as exc:
        raise ValueError("observation time outside representable UTC range") from exc
    # Preserve the source's serialized offset. A fixed offset also compares the two
    # occurrences of a local DST hour as distinct instants.
    # Sub-minute offsets cannot round-trip in Pydantic JSON; keep that instant in UTC.
    return (
        utc
        if offset.seconds % 60 or offset.microseconds
        else stamp.replace(tzinfo=timezone(offset))
    )


type _ObservationClock = Annotated[AwareDatetime, BeforeValidator(_exact_observation_clock)]


class _AlpacaSipDailyPrice(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    origin: Literal["alpaca_sip_daily_close"]
    symbol: Text
    session_et: date
    price_usd: Price
    observed_at: _ObservationClock
    native_response_sha256: Digest


class _AlpacaSipDailyClose(_AlpacaSipDailyPrice):
    basis: Literal["vendor_daily_aggregate_unadjusted"]
    source_json_pointer: Text


class _RetainedAlpacaSipDailyClose(_AlpacaSipDailyPrice):
    basis: Literal["retained_l1_daily_aggregate_unadjusted"]
    venue: PrimaryUSVenue
    instrument_id: Text


class SIPDailyCloseZeroVolume(ValueError):
    """The matching post-close bar was observed, but supplied no trading volume."""


class SIPRetainedCloseUnavailable(ValueError):
    """A fixed retained day did not show a usable close for the selected listing."""

    def __init__(
        self,
        reason: Literal[
            "not_saved", "zero_volume", "not_returned", "capture_unverified", "outside_scope"
        ],
    ) -> None:
        self.reason = reason
        super().__init__(reason)


def sip_daily_close_fields(
    capture: BarsCapture,
    *,
    ticker: str,
    session_et: date,
    session_close_at: datetime,
    cutoff_at: datetime,
) -> dict[str, object]:
    """Project the fixed current-session SIP daily close, never a listing-exchange price."""
    query = capture.query
    if (
        query.feed != "sip"
        or query.adjustment != "raw"
        or query.symbol_asof != "-"
        or ticker not in query.symbols
        or not capture.complete
        or any(page.response.received_at > cutoff_at for page in capture.pages)
    ):
        raise ValueError(
            "daily close requires complete literal raw SIP capture available at cutoff"
        )
    for row in normalize_alpaca_daily_bars(capture):
        if row.requested_symbol == ticker and row.trade_date == session_et:
            source = row.sources[0]
            if source.received_at < session_close_at:
                break
            if row.volume == 0:
                raise SIPDailyCloseZeroVolume("raw SIP close requires nonzero observed volume")
            return _AlpacaSipDailyClose(
                origin="alpaca_sip_daily_close",
                basis="vendor_daily_aggregate_unadjusted",
                symbol=ticker,
                session_et=session_et,
                price_usd=row.close,
                observed_at=source.received_at,
                native_response_sha256=source.body_sha256,
                source_json_pointer=source.json_pointer,
            ).model_dump(mode="json")
    raise ValueError("daily close requires the target bar received after the session close")


def retained_sip_daily_close(
    proof: SavedAlpacaSIPDay,
    *,
    instrument_id: str,
    venue: PrimaryUSVenue,
    ticker: str,
    cutoff: datetime,
) -> _RetainedAlpacaSipDailyClose:
    """Project one exact saved listing's nonzero post-close observation available at cutoff."""
    return retained_sip_daily_observation(
        proof, instrument_id=instrument_id, venue=venue, ticker=ticker, cutoff=cutoff
    )[0]


def retained_sip_daily_observation(
    proof: SavedAlpacaSIPDay,
    *,
    instrument_id: str,
    venue: PrimaryUSVenue,
    ticker: str,
    cutoff: datetime,
) -> tuple[_RetainedAlpacaSipDailyClose, AlpacaSIPDayBar]:
    """Return the unchanged close proof and its very same retained aggregate."""
    day = proof.day
    if cutoff < day.closed_at:
        raise ValueError("retained SIP session had not closed by the research cutoff")
    for bar in (*day.bars, *day.zero_volume):
        if bar.instrument_id != instrument_id:
            continue
        if (bar.mic, bar.symbol) != (venue, ticker):
            raise ValueError("retained SIP price differs from the selected listing")
        if not day.closed_at <= bar.received_at <= cutoff:
            raise ValueError("retained SIP close was not received by the research cutoff")
        if bar.volume == 0:
            raise SIPRetainedCloseUnavailable("zero_volume")
        return (
            _RetainedAlpacaSipDailyClose(
                origin="alpaca_sip_daily_close",
                basis="retained_l1_daily_aggregate_unadjusted",
                symbol=bar.symbol,
                session_et=day.session,
                price_usd=bar.close,
                observed_at=bar.received_at,
                native_response_sha256=bar.receipt_sha256,
                venue=venue,
                instrument_id=bar.instrument_id,
            ),
            bar,
        )
    if instrument_id in {f"us:alpaca:{item}" for item in day.missing}:
        raise SIPRetainedCloseUnavailable("not_returned")
    if instrument_id in {f"us:alpaca:{item}" for item in day.unverified}:
        raise SIPRetainedCloseUnavailable("capture_unverified")
    raise SIPRetainedCloseUnavailable("outside_scope")
