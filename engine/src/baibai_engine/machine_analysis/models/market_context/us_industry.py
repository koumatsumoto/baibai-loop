"""Descriptive US semiconductor ETF context, not a JP forecast or score."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from math import isfinite, log
from zoneinfo import ZoneInfo

from pydantic import TypeAdapter, ValidationError

US_INDUSTRY_CALCULATION_REVISION = "us-sip-etf-context-v1"
US_INDUSTRY_BENCHMARKS = ("SPY", "SOXX")
_NY = ZoneInfo("America/New_York")
_SHA256 = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True, slots=True, kw_only=True)
class USIndustryMarketObservation:
    """Latest matched split-close move relative to the broad SPY ETF.

    The digest identifies the admitted split packet; the receipt is when its
    selected bar evidence actually arrived. Neither establishes JP pre-open availability.
    """

    previous_session: date
    latest_session: date
    us_session_close_at: datetime
    received_at: datetime
    split_sha256: str
    spy_log_return_pct: float
    soxx_log_return_pct: float
    soxx_minus_spy_log_pp: float

    def to_dict(self) -> dict[str, object]:
        return {
            "previous_session": self.previous_session.isoformat(),
            "latest_session": self.latest_session.isoformat(),
            "us_session_close_at": self.us_session_close_at.isoformat(),
            "received_at": self.received_at.isoformat(),
            "split_sha256": self.split_sha256,
            "price_source": "alpaca_sip_daily_split",
            "price_basis": "split_adjusted_close_not_total_return",
            "return_basis": "log_close_to_close",
            "spy_log_return_pct": self.spy_log_return_pct,
            "soxx_log_return_pct": self.soxx_log_return_pct,
            "soxx_minus_spy_log_pp": self.soxx_minus_spy_log_pp,
            "jp_preopen_proven": False,
        }


_SAVED_OBSERVATION = TypeAdapter(USIndustryMarketObservation)


def read_saved_us_industry_market_observation(
    payload: object, *, cutoff_at: datetime
) -> USIndustryMarketObservation | None:
    """Restore the admitted observation itself, without replaying vendor prices."""
    if not isinstance(payload, dict) or cutoff_at.utcoffset() is None:
        return None
    try:
        observation = _SAVED_OBSERVATION.validate_python(payload)
    except ValidationError:
        return None
    close, receipt = observation.us_session_close_at, observation.received_at
    if (
        observation.to_dict() != payload
        or payload.get("jp_preopen_proven") is not False
        or any(
            type(payload.get(key)) not in (int, float)
            for key in ("spy_log_return_pct", "soxx_log_return_pct", "soxx_minus_spy_log_pp")
        )
        or observation.previous_session >= observation.latest_session
        or _SHA256.fullmatch(observation.split_sha256) is None
        or close.utcoffset() is None
        or receipt.utcoffset() is None
        or close.astimezone(_NY).date() != observation.latest_session
        or not close <= receipt <= cutoff_at
        or not all(
            isfinite(value)
            for value in (
                observation.spy_log_return_pct,
                observation.soxx_log_return_pct,
                observation.soxx_minus_spy_log_pp,
            )
        )
        or observation.soxx_minus_spy_log_pp
        != observation.soxx_log_return_pct - observation.spy_log_return_pct
    ):
        return None
    return observation


def calculate_us_industry_market_observation(
    *,
    previous_session: date,
    latest_session: date,
    us_session_close_at: datetime,
    received_at: datetime,
    split_sha256: str,
    closes: Mapping[str, Mapping[date, float]],
    cutoff_at: datetime,
) -> USIndustryMarketObservation | None:
    """Use two already-admitted consecutive NY sessions and four exact SIP split closes.

    The caller verifies session adjacency and source scope. Never infer adjacency
    from civil days or skip missing endpoints. Differences are in log percentage points.
    """
    if (
        type(previous_session) is not date
        or type(latest_session) is not date
        or previous_session >= latest_session
        or us_session_close_at.utcoffset() is None
        or received_at.utcoffset() is None
        or cutoff_at.utcoffset() is None
        or _SHA256.fullmatch(split_sha256) is None
    ):
        return None
    closed = us_session_close_at.astimezone(_NY)
    received = received_at.astimezone(UTC)
    if closed.date() != latest_session or not closed <= received <= cutoff_at.astimezone(UTC):
        return None

    returns: list[float] = []
    for symbol in US_INDUSTRY_BENCHMARKS:
        prices = closes.get(symbol, {})
        previous, latest = prices.get(previous_session), prices.get(latest_session)
        if (
            previous is None
            or latest is None
            or not all(isfinite(price) and price > 0 for price in (previous, latest))
        ):
            return None
        returns.append((log(latest) - log(previous)) * 100)
    spy_return, soxx_return = returns
    return USIndustryMarketObservation(
        previous_session=previous_session,
        latest_session=latest_session,
        us_session_close_at=closed,
        received_at=received,
        split_sha256=split_sha256,
        spy_log_return_pct=spy_return,
        soxx_log_return_pct=soxx_return,
        soxx_minus_spy_log_pp=soxx_return - spy_return,
    )
