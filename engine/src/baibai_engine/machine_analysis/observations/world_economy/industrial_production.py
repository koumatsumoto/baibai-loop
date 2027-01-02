"""Same-edition year-on-year production volume changes from exact OECD levels."""

from __future__ import annotations

from baibai_engine.data_collection.providers.world_industrial_production_document import (
    EDITION,
    document_levels,
)
from baibai_engine.data_collection.receipts.native_sources.documents import SourceDocument
from baibai_engine.machine_analysis.observations.world_economy.contracts import (
    WorldObservation,
    WorldReceipt,
)


def parse_industrial_production_document(
    document: SourceDocument,
) -> tuple[WorldObservation, ...]:
    start, rows = document_levels(document)
    receipt = WorldReceipt.from_document(document, edition=EDITION)
    levels = {(row.source_area, row.activity, row.period_start): row for row in rows}
    first_comparable = start.replace(year=start.year + 1)
    observations = []
    for row in rows:
        # The first 12 months are the actual denominator window, not unreported
        # yearly changes. A missing pair in the subsequent year stays missing.
        if row.period_start < first_comparable:
            continue
        prior = levels.get(
            (
                row.source_area,
                row.activity,
                row.period_start.replace(year=row.period_start.year - 1),
            )
        )
        activity = "Industry (except construction)" if row.activity == "BTE" else "Manufacturing"
        geo = "Euro area (20 countries), EA20" if row.source_area == "EA20" else row.source_area
        definition = (
            f"OECD {activity}, {geo}; production volume index 2015=100, "
            "calendar and seasonally adjusted; calculated year-on-year from the same "
            f"received edition; current level {row.level} (status {row.status})"
        )
        value = None
        if prior is None:
            definition += "; prior-year month unreturned"
        else:
            definition += f"; prior-year level {prior.level} (status {prior.status})"
            if row.level is not None and prior.level is not None:
                value = float(100 * (row.level / prior.level - 1))
        observations.append(
            WorldObservation(
                area_id=row.area_id,
                metric=(
                    "industrial_production_yoy"
                    if row.activity == "BTE"
                    else "manufacturing_production_yoy"
                ),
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
    return tuple(sorted(observations, key=lambda row: (row.area_id, row.metric, row.period_start)))
