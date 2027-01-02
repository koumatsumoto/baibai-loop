"""企業調査の依頼と情報締切の契約。保存先や時計は読まない。"""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import date, datetime
from typing import Annotated, Literal, Self

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

from baibai_engine.primitives.stocks import normalize_ticker


def _ticker(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("ticker must be a string")
    return normalize_ticker(value)


type Ticker = Annotated[str, BeforeValidator(_ticker), Field(pattern=r"^[0-9A-Z]{4}$")]
type Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
type ResearchScope = Literal["discover_new", "specified_stocks", "review_positions"]


# SICC permits letters only in the second/fourth slot of Japanese stock codes.
# https://www.jpx.co.jp/sicc/code-pr/
_JAPANESE_STOCK_CODE = re.compile(r"(?:[0-9][0-9ACDFGHJKLMNPRSTUWXY]){2}")


def validate_japanese_research_codes(tickers: Sequence[str]) -> None:
    """Check code form, not listing, product classification or buy eligibility."""
    for ticker in tickers:
        if _JAPANESE_STOCK_CODE.fullmatch(ticker) is None:
            raise ValueError(f"not a Japanese stock code: {ticker!r}")


def validate_input_known_at(known_at: datetime, *, now: datetime) -> None:
    if known_at.utcoffset() is None:
        raise ValueError("input cutoff must have a timezone")
    if now.utcoffset() is None:
        raise ValueError("execution time must have a timezone")
    if known_at > now:
        raise ValueError("input_known_at is after execution time")


def validate_generation_cutoff(
    generation_as_of: date, evaluation_time: datetime, *, as_of: date, known_at: datetime
) -> None:
    if generation_as_of > as_of or evaluation_time > known_at:
        raise ValueError("chosen generation is after the research cutoff")


class _Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ResearchRequest(_Contract):
    text: Text
    scope: ResearchScope
    requested_tickers: tuple[Ticker, ...] = ()
    trigger: Literal["user_request"] = "user_request"

    @model_validator(mode="after")
    def scope_tickers(self) -> Self:
        if len(set(self.requested_tickers)) != len(self.requested_tickers):
            raise ValueError("requested tickers must be unique")
        if self.scope == "discover_new" and self.requested_tickers:
            raise ValueError("discover_new does not accept requested tickers")
        if self.scope == "specified_stocks" and not self.requested_tickers:
            raise ValueError("specified_stocks requires requested tickers")
        return self
