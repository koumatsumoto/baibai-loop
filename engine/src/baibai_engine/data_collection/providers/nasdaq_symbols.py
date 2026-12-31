"""Native venue definitions and retained Nasdaq listing evidence."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, time
from typing import Literal

from baibai_engine.primitives.stocks import PrimaryUSVenue

type DirectoryFile = Literal["nasdaqlisted.txt", "otherlisted.txt"]

# The old directory covered these primary listings, excluding TXSE.
NASDAQ_DIRECTORY_VENUES: frozenset[PrimaryUSVenue] = frozenset(
    {"XNAS", "XNYS", "XASE", "ARCX", "BATS"}
)
US_PRIMARY_VENUES: frozenset[PrimaryUSVenue] = NASDAQ_DIRECTORY_VENUES | {"TXSE"}

_CREATION_MINUTE = r"[0-9]{10}:[0-9]{2}"
_DEPOSITARY_DESCRIPTION = re.compile(
    r"\b(?:deposit(?:ary|ory) (?:shares?|receipts?)|(?:un)?sponsored AD[RS]s?)\b", re.I
)


@dataclass(frozen=True, slots=True)
class USListing:
    venue: PrimaryUSVenue
    ticker: str
    security_name: str
    fund_flag: bool

    @property
    def declared_depositary(self) -> bool:
        # The directory name may explicitly identify a non-ordinary share.
        # Absence of this description does not prove the product is an ordinary share.
        return _DEPOSITARY_DESCRIPTION.search(self.security_name) is not None


def directory_creation_minute(stamp: str) -> datetime:
    """Read the provider wall minute, with no inferred timezone or session scope."""
    if re.fullmatch(_CREATION_MINUTE, stamp) is None:
        raise ValueError("invalid Nasdaq Trader file creation record")
    try:
        day = date(int(stamp[4:8]), int(stamp[:2]), int(stamp[2:4]))
        minute = time(int(stamp[8:10]), int(stamp[11:13]))
    except ValueError as error:
        raise ValueError("invalid Nasdaq Trader file creation record") from error
    return datetime.combine(day, minute)
