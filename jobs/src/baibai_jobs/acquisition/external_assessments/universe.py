"""Pick today's external-assessment targets from the current JP listing view."""

from __future__ import annotations

from collections.abc import Sequence

from baibai_engine.machine_analysis.observations.stocks.listing_master import ListingMasterRow
from baibai_engine.machine_analysis.observations.stocks.master_snapshot import (
    project_primary_security,
)
from baibai_engine.machine_analysis.observations.stocks.universe import ELIGIBLE_MARKETS


def current_listing_universe(rows: Sequence[ListingMasterRow]) -> tuple[str, ...]:
    tickers = []
    for row in rows:
        japan = row.japan
        if row.key[0] != "XTKS" or row.listing_state != "listed" or japan is None:
            continue
        security = project_primary_security(
            row.key[1],
            name=row.security_name,
            market_segment=japan.market_segment,
            sector_33=japan.sector_33,
            product_category=japan.product_category,
        )
        if (
            security
            and security.is_common_stock
            and security.market_segment.upper() in ELIGIBLE_MARKETS
        ):
            tickers.append(security.ticker)
    return tuple(sorted(tickers))
