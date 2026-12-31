"""明示した資産仮説を、同世代で実際に観測された他社のPBRと照合する。"""

from __future__ import annotations

import sqlite3
from bisect import bisect_left
from collections import Counter, defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date
from math import isclose, isfinite
from typing import Any, Literal

from pydantic import JsonValue

from baibai_engine.machine_analysis.generation.query import (
    stream_generation_subjects_from_connection,
)


def _object(value: JsonValue | None) -> dict[str, JsonValue]:
    return value if isinstance(value, dict) else {}


def _positive(value: JsonValue | None) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value if isfinite(value) and value > 0 else None


def _day(value: JsonValue | None) -> date | None:
    if isinstance(value, str):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    return None


@dataclass(frozen=True, slots=True)
class _BookPrice:
    value: float
    price_date: str
    measurement_date: date
    disclosed_at: date
    method: str
    statement_basis: str
    standard: str | None

    @property
    def basis(self) -> tuple[object, ...] | None:
        return (
            (self.measurement_date, self.method, self.statement_basis, self.standard)
            if self.standard is not None
            else None
        )


type _NonpositiveBook = Literal["negative", "zero"]


def _observed(
    payload: dict[str, JsonValue], closing_date: str, as_of: date
) -> _BookPrice | _NonpositiveBook | None:
    financial, quote = _object(payload.get("financial")), _object(payload.get("earnings_price"))
    book = _object(financial.get("book_equity"))
    at, measured, disclosed = (
        _day(closing_date),
        _day(book.get("measurement_date")),
        _day(book.get("disclosed_at")),
    )
    pbr, capital, quoted_cap, shares, price = (
        _positive(financial.get("pbr")),
        _positive(financial.get("market_cap")),
        _positive(quote.get("market_cap_yen")),
        _positive(quote.get("shares_ex_treasury")),
        _positive(quote.get("price_yen")),
    )
    equity = book.get("amount_yen")
    method, basis, standard = (
        book.get("method"),
        book.get("statement_basis"),
        book.get("accounting_standard"),
    )
    # 赤字はPBRの欠測ではない。一方、異なる株価日や株数をつないで安さを補作しない。
    if (
        quote.get("price_date") != closing_date
        or payload.get("expected_price_date") != closing_date
        or at is None
        or at > as_of
        or measured is None
        or disclosed is None
        or not measured <= disclosed <= as_of
        or not isinstance(method, str)
        or not method
        or not isinstance(basis, str)
        or basis not in {"consolidated", "nonconsolidated"}
        or isinstance(equity, bool)
        or not isinstance(equity, (int, float))
        or not isfinite(equity)
        or capital is None
        or quoted_cap is None
        or price is None
        or shares is None
        or not isclose(capital, quoted_cap, rel_tol=1e-12)
        or not isclose(quoted_cap, price * shares, rel_tol=1e-12)
    ):
        return None
    # 株価・株数・推計簿価が判明しても、非正の簿価では倍率を比較できない。
    if equity <= 0:
        if financial.get("pbr") is not None or not isinstance(standard, str) or not standard:
            return None
        return "negative" if equity < 0 else "zero"
    if pbr is None or not isclose(pbr, capital / equity, rel_tol=1e-12):
        return None
    return _BookPrice(
        pbr,
        closing_date,
        measured,
        disclosed,
        method,
        basis,
        standard if isinstance(standard, str) and standard else None,
    )


type _PeerKey = tuple[str | None, str, tuple[object, ...] | None]


def _excluding_own(values: list[float], own: float) -> dict[str, Any]:
    count = len(values) - 1
    if count == 0:
        return {"count": 0, "median_pbr": None}
    # One equal value is enough; only the positions of the remaining middle values matter.
    excluded = bisect_left(values, own)
    left = (count - 1) // 2
    right = count // 2
    low = values[left + (left >= excluded)]
    high = values[right + (right >= excluded)]
    return {"count": count, "median_pbr": low if left == right else (low + high) / 2}


@dataclass(frozen=True, slots=True)
class BookPriceComparison:
    maximum: float
    sectors: Mapping[str, str | None]
    prices: Mapping[str, _BookPrice]
    nonpositive_books: Mapping[str, _NonpositiveBook] = field(default_factory=dict)
    _sector_counts: Counter[str | None] = field(init=False, repr=False, compare=False)
    _peers: dict[_PeerKey, list[float]] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        peers: dict[_PeerKey, list[float]] = defaultdict(list)
        for ticker, sector in self.sectors.items():
            if (price := self.prices.get(ticker)) is None:
                continue
            scopes = (None, sector) if sector else (None,)
            basis = price.basis
            for scope in scopes:
                peers[(scope, price.price_date, None)].append(price.value)
                if basis is not None:
                    peers[(scope, price.price_date, basis)].append(price.value)
        for values in peers.values():
            values.sort()
        object.__setattr__(self, "_peers", peers)
        object.__setattr__(self, "_sector_counts", Counter(self.sectors.values()))

    def detail(self, ticker: str) -> dict[str, Any]:
        own = self.prices[ticker]
        basis = own.basis
        sector = self.sectors[ticker]

        def comparison(scope: str | None) -> dict[str, Any]:
            dated = self._peers[(scope, own.price_date, None)]
            return {
                "other_companies": (
                    len(self.sectors) if scope is None else self._sector_counts[scope]
                )
                - 1,
                "same_price_date": _excluding_own(dated, own.value),
                "same_book_basis": (
                    _excluding_own(self._peers[(scope, own.price_date, basis)], own.value)
                    if basis is not None
                    else None
                ),
            }

        return {
            "reported_pbr": own.value,
            "price_date": own.price_date,
            "book_measurement_date": own.measurement_date.isoformat(),
            "book_disclosed_at": own.disclosed_at.isoformat(),
            "book_method": own.method,
            "statement_basis": own.statement_basis,
            "accounting_standard": own.standard,
            "market": comparison(None),
            "sector": comparison(sector) if sector else None,
        }


def read_book_prices(
    connection: sqlite3.Connection,
    *,
    maximum: float,
    generation_id: str,
    as_of: date,
    listings: dict[str, tuple[str | None, str | None, str | None]],
) -> BookPriceComparison:
    sectors = {t: item[0] for t, item in listings.items()}
    prices: dict[str, _BookPrice] = {}
    nonpositive_books: dict[str, _NonpositiveBook] = {}
    with stream_generation_subjects_from_connection(
        connection, generation_id, subjects=tuple(listings), model_ids=("company_financials",)
    ) as saved:
        if saved is None or saved[0].as_of != as_of:
            raise ValueError("the fixed generation for the reported book comparison is unavailable")
        for ticker, (model,) in saved[1]:
            # 財務自身が正準の期待日を持つ。別のモデルの未生成は不一致ではない。
            price_date = model.payload.get("expected_price_date")
            _, market_day, expected_market_day = listings[ticker]
            if not isinstance(price_date, str) or any(
                day is not None and day != price_date for day in (market_day, expected_market_day)
            ):
                continue
            observed = _observed(model.payload, price_date, as_of)
            if isinstance(observed, _BookPrice):
                prices[ticker] = observed
            elif observed is not None:
                nonpositive_books[ticker] = observed
    return BookPriceComparison(maximum, sectors, prices, nonpositive_books)
