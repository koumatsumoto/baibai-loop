"""JPY crosses from the already-retained ECB native reference row, not live FX quotes."""

from __future__ import annotations

import math
import sqlite3
from datetime import date, datetime
from hashlib import sha256
from typing import Annotated, Final, Literal, Self

from pydantic import AwareDatetime, Field, model_validator

from baibai_engine.data_collection.catalog import require_source
from baibai_engine.data_collection.receipts.native_sources.records import (
    decode_records,
    read_snapshot_rows,
)
from baibai_engine.machine_analysis.observations.world_economy.contracts import (
    AreaId,
    Digest,
    _Record,
)
from baibai_engine.primitives.dates import add_months_clamped

FX_HISTORY_MONTHS: Final = 60
SOURCE_ID: Final = "ecb-fx"
SOURCE_URL: Final = "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-hist.zip"

# Shared currencies appear once. JPY is the reference, not another measured pair.
# A missing native currency column is not a rate for an unsupported jurisdiction.
CURRENCY_AREAS = {
    "AED": ("AE",),
    "AUD": ("AU",),
    "BRL": ("BR",),
    "CAD": ("CA",),
    "CHF": ("CH",),
    "CNY": ("CN",),
    "EUR": ("DE", "EA", "FR", "IE", "IT", "NL"),
    "GBP": ("GB",),
    "HKD": ("HK",),
    "IDR": ("ID",),
    "INR": ("IN",),
    "KRW": ("KR",),
    "MXN": ("MX",),
    "MYR": ("MY",),
    "PHP": ("PH",),
    "SAR": ("SA",),
    "SGD": ("SG",),
    "THB": ("TH",),
    "TWD": ("TW",),
    "USD": ("US",),
    "VND": ("VN",),
    "ZAR": ("ZA",),
}

PositiveRate = Annotated[float, Field(gt=0)]


class WorldFxQuote(_Record):
    currency: Annotated[str, Field(pattern=r"^[A-Z]{3}$")]
    area_ids: tuple[AreaId, ...]
    currency_per_eur: PositiveRate | None
    jpy_per_currency: PositiveRate | None


class WorldFxFrame(_Record):
    """A complete dated reference row; receipt SHA is of retained native gzip JSON."""

    source_id: Literal["ecb-fx"]
    source_url: Literal["https://www.ecb.europa.eu/stats/eurofxref/eurofxref-hist.zip"]
    observed_at: date
    received_at: AwareDatetime
    checked_at: AwareDatetime | None
    adopted_payload_sha256: Digest
    jpy_per_eur: PositiveRate | None
    quotes: tuple[WorldFxQuote, ...]

    @model_validator(mode="after")
    def exact_row(self) -> Self:
        if self.checked_at is not None and self.checked_at < self.received_at:
            raise ValueError("reference confirmation precedes native receipt")
        if tuple((quote.currency, quote.area_ids) for quote in self.quotes) != tuple(
            CURRENCY_AREAS.items()
        ):
            raise ValueError("reference quotes require the defined currency scope")
        for quote in self.quotes:
            if quote.currency == "EUR" and quote.currency_per_eur != 1:
                raise ValueError("ECB reference base must be one euro")
            expected = (
                self.jpy_per_eur / quote.currency_per_eur
                if self.jpy_per_eur is not None and quote.currency_per_eur is not None
                else None
            )
            if quote.jpy_per_currency != expected:
                raise ValueError("JPY cross differs from its same-row reference operands")
        return self


def _rate(raw: object) -> float | None:
    if raw is None or raw in ("", "N/A"):
        return None
    if not isinstance(raw, str):
        raise ValueError("ECB reference rate must retain its native text cell")
    try:
        value = float(raw)
    except ValueError as error:
        raise ValueError("ECB reference rate cell is invalid") from error
    if value <= 0 or not math.isfinite(value):
        raise ValueError("ECB reference rate cell must be positive and finite")
    return value


def read_fx_frames(
    connection: sqlite3.Connection, *, as_of: date, known_at: datetime
) -> tuple[WorldFxFrame, ...]:
    """Read current adopted rows by receipt cutoff, not past-vintage reconstruction."""
    if known_at.utcoffset() is None:
        raise ValueError("ECB reference requires an aware receipt cutoff")
    source = require_source(SOURCE_ID)
    if (source.provider, source.frequency, source.source_url) != ("ecb_fx", "daily", SOURCE_URL):
        raise ValueError("ECB reference source identity differs")
    # The latest actual month may be the previous month (e.g. a holiday). Keep
    # its 60 preceding months, without filling unobserved dates or currencies.
    first = add_months_clamped(as_of.replace(day=1), -(FX_HISTORY_MONTHS + 1))
    monthly: dict[date, tuple[str, str, int, bytes, str | None]] = {}
    for source_id, observed, fetched, count, payload, checked in read_snapshot_rows(
        connection, first, as_of, source_id=SOURCE_ID
    ):
        received_at = datetime.fromisoformat(fetched)
        checked_at = datetime.fromisoformat(checked) if checked is not None else None
        if (
            source_id != SOURCE_ID
            or received_at.utcoffset() is None
            or (checked_at is not None and checked_at.utcoffset() is None)
        ):
            raise ValueError("ECB reference row identity or native receipt clock differs")
        if received_at > known_at or (checked_at is not None and checked_at > known_at):
            continue
        if not count:  # Empty calendar days are not reference-rate observations.
            continue
        month = date.fromisoformat(observed).replace(day=1)
        monthly[month] = (observed, fetched, count, payload, checked)
    if not monthly:
        return ()
    earliest = add_months_clamped(max(monthly), -FX_HISTORY_MONTHS)
    frames = []
    for month in sorted(monthly):
        if month < earliest:
            continue
        observed, fetched, count, payload, checked = monthly[month]
        digest = sha256(payload).hexdigest()
        if checked is not None:
            # One exact adopted confirmation, not a full-source-history recheck.
            confirmation = connection.execute(
                "SELECT content_sha256 FROM economic_source_record_confirmations "
                "WHERE source_id=? AND observed_at=? AND checked_at=? AND adopted_fetched_at=?",
                (SOURCE_ID, observed, checked, fetched),
            ).fetchone()
            if confirmation is None or confirmation[0] != digest:
                raise ValueError("ECB reference confirmation differs from its adopted row")
        records = decode_records(payload)
        if count != 1 or len(records) != 1 or records[0].get("Date") != observed:
            raise ValueError("ECB reference requires one native row for its exact date")
        row = records[0]
        yen = _rate(row.get("JPY"))
        quotes = []
        for currency, areas in CURRENCY_AREAS.items():
            foreign = 1.0 if currency == "EUR" else _rate(row.get(currency))
            quotes.append(
                WorldFxQuote(
                    currency=currency,
                    area_ids=areas,
                    currency_per_eur=foreign,
                    jpy_per_currency=yen / foreign
                    if yen is not None and foreign is not None
                    else None,
                )
            )
        frames.append(
            WorldFxFrame(
                source_id=SOURCE_ID,
                source_url=SOURCE_URL,
                observed_at=date.fromisoformat(observed),
                received_at=datetime.fromisoformat(fetched),
                checked_at=datetime.fromisoformat(checked) if checked is not None else None,
                adopted_payload_sha256=digest,
                jpy_per_eur=yen,
                quotes=tuple(quotes),
            )
        )
    return tuple(frames)
