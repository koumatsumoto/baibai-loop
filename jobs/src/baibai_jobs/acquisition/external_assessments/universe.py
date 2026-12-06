"""Pick today's external-assessment targets from the current JP listing view."""

from __future__ import annotations

import re
from collections.abc import Sequence

from baibai_engine.machine_analysis.observations.stocks.listing_master import ListingMasterRow
from baibai_engine.machine_analysis.observations.stocks.master_snapshot import (
    MIN_COMMON_STOCK_MASTER_ROWS,
    project_primary_security,
)
from baibai_engine.machine_analysis.observations.stocks.universe import ELIGIBLE_MARKETS


def current_listing_universe(rows: Sequence[ListingMasterRow]) -> tuple[str, ...]:
    tickers = []
    for row in rows:
        if row.key[0] != "XTKS" or row.listing_state != "listed":
            continue
        if (japan := row.japan) is None:
            raise ValueError("current JP listing row lacks its verified classification")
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
    if any(re.fullmatch(r"[0-9][0-9A-Z]{3}", ticker) is None for ticker in tickers):
        raise ValueError("invalid TSE common-stock ticker")
    if len(tickers) < MIN_COMMON_STOCK_MASTER_ROWS or len(set(tickers)) != len(tickers):
        raise ValueError(
            "external assessment universe requires a complete distinct common-stock population"
        )
    return tuple(sorted(tickers))
