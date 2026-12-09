"""The existing daily acquires SEC identity separately from the saved-financial replay."""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime
from typing import Literal, Protocol
from zoneinfo import ZoneInfo

from baibai_engine.data_collection.providers.sec_edgar import SecPeriodicSubmissionMetadata
from baibai_engine.data_collection.providers.sec_edgar_native import (
    SecCurrentIdentity,
    SecIntakeCurrent,
)
from baibai_engine.machine_analysis.observations.financials.us_sec_inputs import (
    us_sec_listing_sha256,
)
from baibai_engine.machine_analysis.observations.stocks.listing_master_file import (
    ALPACA_ASSETS_SOURCE,
    CurrentListingMarket,
)
from baibai_engine.machine_analysis.screening.us_financial_projection import (
    USFinancialPublicationInput,
)


def latest_periodic_accession(rows: Iterable[SecPeriodicSubmissionMetadata]) -> str | None:
    """Choose one most recent native reporting period, not the most recent late amendment."""
    received = tuple(rows)
    latest_end = max((row.report_end for row in received), default=None)
    usable = [row for row in received if row.report_end == latest_end and row.form != "10-K/A"]
    latest_acceptance = max((row.accepted_at for row in usable), default=None)
    latest = [row.accession for row in usable if row.accepted_at == latest_acceptance]
    return latest[0] if len(latest) == 1 else None


@dataclass(frozen=True, slots=True)
class USSecIdentityTarget:
    """The actual Alpaca roster being identified, independent of when prices settle."""

    listing: CurrentListingMarket

    @property
    def listing_sha256(self) -> str:
        return us_sec_listing_sha256(self.listing)


@dataclass(frozen=True, slots=True)
class USSecDailyTarget(USSecIdentityTarget):
    """The current research roster and the actual, independent NY price close."""

    price_close_at: datetime
    research_listing: tuple[str, str] | None = None

    @property
    def price_session(self) -> date:
        if self.price_close_at.utcoffset() is None:
            raise ValueError("SEC settlement requires a timezone-aware price close")
        return self.price_close_at.astimezone(ZoneInfo("America/New_York")).date()

    def current_identity(
        self, checkpoint: SecIntakeCurrent, *, cutoff: datetime
    ) -> SecCurrentIdentity | None:
        """Read only the current issuer originals known by this evaluation."""
        proof = checkpoint.identity
        if (
            cutoff.utcoffset() is None
            or self.listing.source != ALPACA_ASSETS_SOURCE
            or self.listing.received_at > cutoff
            or proof is None
            or proof.directory.received_at > cutoff
        ):
            return None
        submissions = {
            cik: receipt
            for cik, receipt in proof.submissions.items()
            if receipt.received_at <= cutoff
        }
        return (
            proof
            if len(submissions) == len(proof.submissions)
            else proof.model_copy(update={"submissions": submissions})
        )


type USSecIdentityStatus = Literal["updated", "unchanged", "partial", "unavailable"]


class CaptureUSSecIdentity(Protocol):
    """Persist identity receipts for this exact pin before the deadline; no filing work."""

    def __call__(
        self, target: USSecIdentityTarget, *, deadline: datetime
    ) -> USSecIdentityStatus: ...


class ReadUSSecFinancial(Protocol):
    """Read only fixed originals eligible by cutoff; never acquire or replace them here.

    The returned reference must identify the eligible receipt set, not an alias
    for today's head. If the previously published reference already matches, the
    reader can return None before opening issuer original bodies.
    """

    def __call__(
        self, target: USSecDailyTarget, *, cutoff: datetime, previous_reference: str | None
    ) -> USFinancialPublicationInput | None: ...
