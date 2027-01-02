"""Same-edition year-on-year retail volume change, not household expenditure."""

from __future__ import annotations

from baibai_engine.data_collection.providers.world_retail_volume_document import (
    EDITION,
    document_levels,
)
from baibai_engine.data_collection.receipts.native_sources.documents import SourceDocument
from baibai_engine.machine_analysis.observations.world_economy.contracts import (
    WorldObservation,
    WorldReceipt,
)


def parse_retail_volume_document(document: SourceDocument) -> tuple[WorldObservation, ...]:
    start, rows = document_levels(document)
    receipt = WorldReceipt.from_document(document, edition=EDITION)
    levels = {(row.source_area, row.period_start): row for row in rows}
    observations = []
    for row in rows:
        if row.period_start < start.replace(year=start.year + 1):
            continue
        prior = levels.get(
            (row.source_area, row.period_start.replace(year=row.period_start.year - 1))
        )
        geo = "Euro area (20 countries), EA20" if row.source_area == "EA20" else row.source_area
        definition = (
            f"OECD retail trade, except of motor vehicles and motorcycles (G47), {geo}; "
            "retail trade volume index 2015=100, calendar and seasonally adjusted; "
            "calculated year-on-year from the same received edition, not total "
            "household consumption or company turnover; "
            f"current level {row.level} (status {row.status})"
        )
        value = None
        if prior is None:
            definition += "; prior-year month unreturned"
        else:
            definition += f"; prior-year level {prior.level} (status {prior.status})"
            if (
                "E" not in (row.status, prior.status)
                and row.level is not None
                and prior.level is not None
            ):
                value = float(100 * (row.level / prior.level - 1))
        if row.status == "E" or (prior is not None and prior.status == "E"):
            definition += "; sender-estimated level excluded from observed change"
        if row.status == "P" or (prior is not None and prior.status == "P"):
            definition += "; includes a provisional reported level"
        observations.append(
            WorldObservation(
                area_id=row.area_id,
                metric="retail_trade_volume_yoy",
                period_start=row.period_start,
                period_end=row.period_end,
                frequency="monthly",
                unit="percent",
                value=value,
                status="observed" if value is not None else "missing",
                definition=definition,
                receipt=receipt,
            )
        )
    return tuple(sorted(observations, key=lambda row: (row.area_id, row.period_start)))
