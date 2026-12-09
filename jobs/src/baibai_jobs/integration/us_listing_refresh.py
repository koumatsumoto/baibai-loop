"""Prepare an explicit Nasdaq directory pair for the private broker comparison."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from hashlib import sha256
from zoneinfo import ZoneInfo

from baibai_engine.data_collection.providers.nasdaq_symbols import (
    DirectoryFile,
    read_us_symbol_directory,
)
from baibai_engine.machine_analysis.observations.stocks.listing_master_file import (
    NASDAQ_DIRECTORY_SOURCE,
    NasdaqDirectoryVersion,
)
from baibai_engine.machine_analysis.observations.stocks.us_listing_input import (
    normalize_us_listings,
)
from baibai_jobs.integration.listing_master_current import (
    ListingMarketUpdate,
    prepare_listing_market_update,
)


@dataclass(frozen=True, slots=True)
class USListingDirectoryReceipt:
    """An authorized receipt; acquisition independently establishes session and completeness.

    Neither the native footer nor the arrival date alone establishes that the source data
    covers the intended session. The owner supplying this input checks that first.
    """

    file: DirectoryFile
    source_session: date
    received_at: datetime
    complete: bool
    body: bytes = field(repr=False)


@dataclass(frozen=True, slots=True)
class USListingInputs:
    receipts: tuple[USListingDirectoryReceipt, ...]


def prepare_us_listing_update(
    inputs: USListingInputs, *, target: date
) -> tuple[datetime, ListingMarketUpdate]:
    """Apply the exchange owner to a pair already verified for the target NY session."""
    new_york = ZoneInfo("America/New_York")
    if any(
        receipt.complete is not True
        or receipt.source_session != target
        or receipt.received_at.utcoffset() is None
        or receipt.received_at.astimezone(new_york).date() != target
        for receipt in inputs.receipts
    ):
        raise ValueError("US listing directories require complete receipts for the current NY day")
    directories = tuple(
        read_us_symbol_directory(receipt.body, file=receipt.file) for receipt in inputs.receipts
    )
    observations = normalize_us_listings(directories, complete=True)
    versions = tuple(
        NasdaqDirectoryVersion(
            directory.file, directory.creation_stamp, sha256(receipt.body).hexdigest()
        )
        for directory, receipt in zip(directories, inputs.receipts, strict=True)
    )
    # This rules out a cache from a different day; it does not establish session scope.
    if any(version.native_minute.date() != target for version in versions):
        raise ValueError("US listing directory native creation date does not match the session")
    received_at = max(r.received_at.astimezone(UTC) for r in inputs.receipts)
    return received_at, prepare_listing_market_update(
        market="US",
        session=target,
        source=NASDAQ_DIRECTORY_SOURCE,
        received_at=received_at,
        observations=observations,
        complete=True,
        nasdaq_directories=versions,
    )
