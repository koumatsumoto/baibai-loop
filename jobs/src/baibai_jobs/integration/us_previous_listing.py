"""Keep only the US roster immediately preceding the current master."""

from baibai_engine.machine_analysis.observations.stocks.alpaca_listing_input import (
    matches_alpaca_listing_receipt,
)
from baibai_engine.machine_analysis.observations.stocks.listing_master_file import (
    LISTING_MASTER_MAX_BYTES,
    CurrentListingMarket,
    decode_current_listing_master,
    encode_current_listing_master,
)
from baibai_engine.storage.objects.json import put_private
from baibai_engine.storage.objects.r2 import CheckedObjectMetadataReader, RemoteObject
from baibai_jobs.integration.listing_master_current import ListingMasterStore

US_PREVIOUS_LISTING_KEY = "market/listing-master/us-previous.json"


def _read(
    store: CheckedObjectMetadataReader,
) -> tuple[bytes, CurrentListingMarket, RemoteObject] | None:
    found = store.get_checked_object(US_PREVIOUS_LISTING_KEY, max_bytes=LISTING_MASTER_MAX_BYTES)
    if found is None:
        return None
    payload, metadata = found
    markets = decode_current_listing_master(payload)
    listing = markets.get("US")
    if (
        listing is None
        or markets.keys() != {"US"}
        or not matches_alpaca_listing_receipt(listing, session=listing.slice.session)
    ):
        raise ValueError("previous US listing slot requires a genuine Alpaca roster")
    return payload, listing, metadata


def read_previous_us_listing(
    store: CheckedObjectMetadataReader,
) -> tuple[bytes, CurrentListingMarket] | None:
    """Return the retained bytes without changing the original receipt date."""
    found = _read(store)
    return None if found is None else (found[0], found[1])


def save_previous_us_listing(store: ListingMasterStore, listing: CurrentListingMarket) -> None:
    """Retain the outgoing genuine roster before replacing the current US partition."""
    session = listing.slice.session
    if not matches_alpaca_listing_receipt(listing, session=session):
        raise ValueError("previous US listing slot requires a genuine Alpaca roster")
    saved = _read(store)
    etag = None
    if saved is not None:
        _, prior, metadata = saved
        if prior == listing:
            return
        if prior.slice.session >= session:
            raise ValueError("previous US listing slot already holds a newer or different roster")
        etag = metadata.etag
    put_private(
        store,
        US_PREVIOUS_LISTING_KEY,
        encode_current_listing_master({"US": listing}),
        previous_etag=etag,
        max_bytes=LISTING_MASTER_MAX_BYTES,
        single_attempt=True,
    )
