"""Fixed synthetic wire captured before retiring the Nasdaq/Rakuten writer."""

from pathlib import Path
from typing import Literal


def legacy_us_listing_bytes(name: Literal["mixed", "daily"]) -> bytes:
    return (
        Path(__file__).parents[1] / "fixtures" / "legacy-us-listings" / f"{name}.json"
    ).read_bytes()
