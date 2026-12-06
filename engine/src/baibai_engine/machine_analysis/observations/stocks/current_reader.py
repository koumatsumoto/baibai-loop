"""取扱銘柄一覧の日本株区分を、価格・立会と独立に読み取る。"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime
from logging import getLogger
from typing import Protocol

from pydantic import ValidationError

from baibai_engine.machine_analysis.observations.jquants_decode import JQuantsProviderError
from baibai_engine.machine_analysis.observations.stocks.contracts import MasterSnapshot
from baibai_engine.machine_analysis.observations.stocks.listing_master import ListingSlice
from baibai_engine.machine_analysis.observations.stocks.master_snapshot import (
    project_primary_security,
)
from baibai_engine.primitives.stocks import normalize_ticker
from baibai_engine.primitives.time import JST

_logger = getLogger(__name__)


class CurrentListingSection(Protocol):
    @property
    def slice(self) -> ListingSlice: ...

    @property
    def received_at(self) -> datetime: ...


def read_current_jp_master(
    current: CurrentListingSection | None,
    *,
    as_of: date,
    evaluation_time: datetime,
    tickers: Sequence[str] | None = None,
) -> MasterSnapshot | None:
    """Project one already verified listing section, keeping its source date.

    as_of supplies the age warning, not an eligibility or price-day join.
    An announced future list or an unreceived correction is not current.
    """
    if evaluation_time.utcoffset() is None:
        raise ValueError("current JP master requires an aware evaluation time")
    if current is None or current.slice.market != "JP":
        return None
    if current.received_at.utcoffset() is None:
        raise ValueError("current JP master requires an aware receipt time")
    master_session = current.slice.session
    if (
        master_session > evaluation_time.astimezone(JST).date()
        or current.received_at > evaluation_time
    ):
        return None

    codes = None if tickers is None else {f"{normalize_ticker(ticker)}0" for ticker in tickers}
    securities = {}
    for row in current.slice.rows:
        mic, code = row.key
        if mic != "XTKS" or row.listing_state != "listed":
            continue
        if len(code) != 5 or not (code.isascii() and code.isalnum()) or code != code.upper():
            raise JQuantsProviderError("current JP master requires an exact five-character Code")
        if codes is not None and code not in codes:
            continue
        jp = row.japan
        if jp is None or not jp.product_category.strip():
            raise JQuantsProviderError("current JP master requires JP attributes")
        try:
            security = project_primary_security(
                code,
                name=row.security_name,
                market_segment=jp.market_segment,
                sector_33=jp.sector_33,
                product_category=jp.product_category,
            )
        except ValidationError as error:
            raise JQuantsProviderError("invalid current JP master security fields") from error
        if security is not None:
            securities[security.ticker] = security
    if master_session < as_of:
        _logger.warning(
            "WARNING: older JP listing master used: master_session=%s reference_date=%s",
            master_session,
            as_of,
        )
    return MasterSnapshot(master_session, dict(sorted(securities.items())))
