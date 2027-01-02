"""Orient reported BPM6 financial transactions without treating positions as flows."""

from __future__ import annotations

from collections import defaultdict
from datetime import date
from decimal import Decimal
from typing import Literal

from baibai_engine.data_collection.providers.oecd_bop_document import (
    ACTUAL_STATUS,
    FLOW_ID,
    ReportedBopRow,
    quarter_index,
    read_bop_document,
)
from baibai_engine.data_collection.receipts.native_sources.documents import SourceDocument
from baibai_engine.machine_analysis.observations.world_economy.contracts import (
    WorldCapitalFlow,
    WorldReceipt,
    quarter_end,
)

_AREA = {
    "JPN": "JP",
    "USA": "US",
    "CHN": "CN",
    "IND": "IN",
    "IDN": "ID",
    "EA": "EA",
    "GBR": "GB",
    "KOR": "KR",
    "AUS": "AU",
    "CAN": "CA",
}
_CATEGORY: dict[str, Literal["direct", "portfolio", "other"]] = {
    "FA_D_F": "direct",
    "FA_P_F": "portfolio",
    "FA_O_F": "other",
}


def _amount(row: ReportedBopRow | None) -> Decimal | None:
    if row is None or row.value is None or row.status not in ACTUAL_STATUS:
        return None
    return row.value.scaleb(row.multiplier)


def _reporting_step(row: ReportedBopRow) -> Decimal:
    assert row.value is not None
    exponent = row.value.as_tuple().exponent
    assert isinstance(exponent, int)
    # The CSV may carry fewer fractional digits than DECIMALS declares. Preserve
    # the literal figures rather than requiring exact equality at unseen precision.
    return max(Decimal(1).scaleb(-row.decimals), Decimal(1).scaleb(exponent)).scaleb(row.multiplier)


def parse_capital_document(document: SourceDocument) -> tuple[WorldCapitalFlow, ...]:
    rows = read_bop_document(document)
    receipt = WorldReceipt.from_document(document, edition=FLOW_ID)
    groups: dict[tuple[str, str, str], dict[str, ReportedBopRow]] = defaultdict(dict)
    for row in rows:
        groups[(row.area, row.quarter, row.measure)][row.entry] = row
    result = []
    for (area, period, measure), entries in sorted(groups.items()):
        assets, liabilities, net = (_amount(entries.get(key)) for key in ("A", "L", "N"))
        if assets is None and liabilities is None and net is None:
            continue
        reconciliation: Literal["inconsistent_reported_net"] | None = None
        discrepancy_note = ""
        if assets is not None and liabilities is not None and net is not None:
            tolerance = sum(_reporting_step(entries[key]) for key in ("A", "L", "N")) / 2
            discrepancy = assets - liabilities - net
            if abs(discrepancy) > tolerance:
                # The original reports all three amounts, but they do not reconcile.
                # Never hide that conflict with a looser tolerance or a substituted net.
                reconciliation = "inconsistent_reported_net"
                discrepancy_note = (
                    f" Reported A−L−N={discrepancy:f} USD exceeds allowance "
                    f"{tolerance:f} USD. No comparable net inflow; original amounts retained."
                )
        asset_amount = float(assets) if assets is not None else None
        liability_amount = float(liabilities) if liabilities is not None else None
        reported_net = float(net) if net is not None else None
        inflow = None
        if reconciliation is None:
            inflow = (
                liability_amount - asset_amount
                if asset_amount is not None and liability_amount is not None
                else -reported_net
                if reported_net is not None
                else None
            )
        year, quarter = divmod(quarter_index(period), 4)
        start = date(year, quarter * 3 + 1, 1)
        statuses = ", ".join(
            f"{key}={entries[key].status}" for key in ("A", "L", "N") if key in entries
        )
        definition = (
            "OECD BPM6 financial-account transactions, rest of world, not seasonally adjusted; "
            "reported USD exchange-rate converted, millions (UNIT_MULT=6), scaled to USD. "
            "A=net acquisition of assets, L=net incurrence of liabilities, N=A−L; "
            "inflow=L−A (when both reported) or −N. Published component/net rounding may differ. "
            f"Source area={area}; observation status {statuses}.{discrepancy_note}"
        )
        result.append(
            WorldCapitalFlow(
                area_id=_AREA[area],
                period_start=start,
                period_end=quarter_end(start),
                category=_CATEGORY[measure],
                currency="USD",
                assets=asset_amount,
                liabilities=liability_amount,
                net_inflow=inflow,
                net_reconciliation=reconciliation,
                reported_net=reported_net,
                reported_net_basis="assets_minus_liabilities" if reported_net is not None else None,
                definition=definition,
                receipt=receipt,
            )
        )
    return tuple(result)
