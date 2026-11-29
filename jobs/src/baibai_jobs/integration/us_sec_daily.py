"""The existing daily acquires SEC identity separately from the saved-financial replay."""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol

from baibai_engine.machine_analysis.observations.financials.us_sec_inputs import (
    us_sec_listing_sha256,
)
from baibai_engine.machine_analysis.observations.stocks.listing_master_file import (
    CurrentListingMarket,
)
from baibai_engine.machine_analysis.screening.us_financial_projection import (
    USFinancialPublicationInput,
)


@dataclass(frozen=True, slots=True)
class USSecDailyTarget:
    """The frozen US section; JP-only changes to the shared file do not affect it."""

    listing: CurrentListingMarket
    price_close_at: datetime

    @property
    def listing_sha256(self) -> str:
        return us_sec_listing_sha256(self.listing)


type USSecIdentityStatus = Literal["updated", "unchanged", "partial", "unavailable"]


class CaptureUSSecIdentity(Protocol):
    """Persist identity receipts for this exact pin before the deadline; no filing work."""

    def __call__(self, target: USSecDailyTarget, *, deadline: datetime) -> USSecIdentityStatus: ...


class ReadUSSecFinancial(Protocol):
    """Read only fixed originals eligible by cutoff; never acquire or replace them here.

    The returned reference must identify the eligible receipt set, not an alias
    for today's head. If the previously published reference already matches, the
    reader can return None before opening issuer original bodies.
    """

    def __call__(
        self, target: USSecDailyTarget, *, cutoff: datetime, previous_reference: str | None
    ) -> USFinancialPublicationInput | None: ...
