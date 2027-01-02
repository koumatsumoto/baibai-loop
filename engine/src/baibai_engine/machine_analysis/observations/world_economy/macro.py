"""Read retained world macro originals without contacting a provider."""

from __future__ import annotations

from datetime import date, timedelta

from baibai_engine.data_collection.providers.world_industrial_production_document import (
    SOURCE_ID as INDUSTRIAL_PRODUCTION,
)
from baibai_engine.data_collection.providers.world_macro_document import (
    FIRST_DAY,
    OECD_GROWTH_IDS,
    REQUEST_KEY,
    SOURCES,
    completed_quarter,
    read_macro_rows,
    request_history_start,
)
from baibai_engine.data_collection.providers.world_national_gdp_document import SG_GDP
from baibai_engine.data_collection.providers.world_retail_volume_document import (
    SOURCE_ID as RETAIL_VOLUME,
)
from baibai_engine.data_collection.receipts.native_sources.documents import (
    SourceDocument,
    SourceDocumentMetadata,
)
from baibai_engine.machine_analysis.observations.world_economy.contracts import (
    Metric,
    WorldObservation,
    WorldReceipt,
    previous_quarter,
)
from baibai_engine.machine_analysis.observations.world_economy.industrial_production import (
    parse_industrial_production_document,
)
from baibai_engine.machine_analysis.observations.world_economy.retail_volume import (
    parse_retail_volume_document,
)
from baibai_engine.primitives.time import JST

_MEASURES: dict[str, Metric] = {
    "G1": "real_gdp_qoq",
    "GY": "real_gdp_yoy",
    "P6_G1": "real_exports_qoq",
    "P6_GY": "real_exports_yoy",
    "P7_G1": "real_imports_qoq",
    "P7_GY": "real_imports_yoy",
    "P3_G1": "real_household_consumption_qoq",
    "P3_GY": "real_household_consumption_yoy",
    "771": "headline_cpi_yoy",
    "policy": "policy_rate",
}


def retained_macro_request(document: SourceDocumentMetadata) -> tuple[date, date]:
    """Check a retained source request without decoding any observation body."""
    source = SOURCES.get(document.source_id)
    cutoff = document.metadata.get("completed_through")
    if source is None or document.request_key != REQUEST_KEY or not isinstance(cutoff, str):
        raise ValueError("world macro receipt is not an accepted source edition")
    completed = date.fromisoformat(cutoff)
    try:
        history_start = request_history_start(
            document.source_id,
            completed + timedelta(days=1) if document.source_id in OECD_GROWTH_IDS else completed,
            document.source_url,
        )
    except ValueError as exc:
        raise ValueError("world macro receipt identity differs from its source") from exc
    if (
        document.content_type != source.content_type
        or document.metadata.get("edition") != source.edition
    ):
        raise ValueError("world macro receipt identity differs from its source")
    if document.source_id in OECD_GROWTH_IDS and (
        cutoff != completed.isoformat()
        or completed_quarter(completed + timedelta(days=1)) != completed
        or document.fetched_at.utcoffset() is None
        or completed >= document.fetched_at.astimezone(JST).date()
    ):
        raise ValueError("retained OECD request differs from its completed receipt scope")
    return completed, history_start


def parse_macro_document(document: SourceDocument) -> tuple[WorldObservation, ...]:
    if document.source_id == INDUSTRIAL_PRODUCTION:
        return parse_industrial_production_document(document)
    if document.source_id == RETAIL_VOLUME:
        return parse_retail_volume_document(document)
    completed, history_start = retained_macro_request(document)
    source = SOURCES[document.source_id]
    receipt = WorldReceipt.from_document(document, edition=source.edition)
    native_rows = read_macro_rows(
        document.source_id,
        document.payload,
        completed_through=completed,
        history_start=history_start,
        received_at=document.fetched_at,
    )
    if document.source_id in OECD_GROWTH_IDS and (
        document.metadata.get("last_period")
        != max(row.period_end for row in native_rows).isoformat()
    ):
        raise ValueError("retained OECD receipt differs from observed raw periods")
    observations = [
        WorldObservation(
            area_id=row.area_id,
            metric=_MEASURES[row.measure],
            period_start=row.period_start,
            period_end=row.period_end,
            frequency=source.frequency,
            unit="percent",
            value=row.value,
            status="observed" if row.value is not None else "missing",
            definition=row.native_definition + "; source observation status " + row.native_status,
            receipt=receipt,
        )
        for row in native_rows
        if row.measure != "level" and row.period_start >= history_start
    ]
    # Where the official SA level is published but its yearly growth is not,
    # use the exact same retained edition at t and t-4, never rounded QoQ rates.
    levels = {(row.area_id, row.period_start): row for row in native_rows if row.measure == "level"}
    reported_yoy = {(row.area_id, row.period_start) for row in native_rows if row.measure == "GY"}
    for (area, period), level_row in levels.items():
        if period < FIRST_DAY or (area, period) in reported_yoy:
            continue
        prior = levels.get((area, period.replace(year=period.year - 1)))
        if level_row.value is None or prior is None or prior.value is None:
            continue
        observations.append(
            WorldObservation(
                area_id=area,
                metric="real_gdp_yoy",
                period_start=period,
                period_end=level_row.period_end,
                frequency="quarterly",
                unit="percent",
                value=100 * (level_row.value / prior.value - 1),
                status="observed",
                definition=level_row.native_definition
                + "; calculated year-on-year change from same-edition "
                "seasonally adjusted level (t/t-4)",
                receipt=receipt,
            )
        )
    # The Singapore authority reports the same-edition seasonally adjusted real
    # levels; derive its nonannual quarter-on-quarter rate from consecutive
    # levels. Do not replace any other source's missing reported G1.
    if document.source_id == SG_GDP:
        for (area, period), level_row in levels.items():
            prior = levels.get((area, previous_quarter(period)))
            if (
                period < FIRST_DAY
                or level_row.value is None
                or prior is None
                or prior.value is None
            ):
                continue
            observations.append(
                WorldObservation(
                    area_id=area,
                    metric="real_gdp_qoq",
                    period_start=period,
                    period_end=level_row.period_end,
                    frequency="quarterly",
                    unit="percent",
                    value=100 * (level_row.value / prior.value - 1),
                    status="observed",
                    definition=level_row.native_definition
                    + "; calculated nonannual quarter-on-quarter growth "
                    "from consecutive same-edition SA levels",
                    receipt=receipt,
                )
            )
    qos = {
        (row.area_id, row.period_start): row for row in observations if row.metric == "real_gdp_qoq"
    }
    for (area, period), quarter_row in qos.items():
        prior_q = qos.get((area, previous_quarter(period)))
        if quarter_row.value is None or prior_q is None or prior_q.value is None:
            continue
        observations.append(
            WorldObservation(
                area_id=area,
                metric="real_gdp_acceleration_pp",
                period_start=period,
                period_end=quarter_row.period_end,
                frequency="quarterly",
                unit="percentage_point",
                value=quarter_row.value - prior_q.value,
                status="observed",
                definition=quarter_row.definition
                + "; current minus prior consecutive quarter growth "
                "(percentage points, same edition)",
                receipt=receipt,
            )
        )
    # A daily policy series may report only business days, or have an explicit
    # missing observation. Date any actual nonzero change to its reported day,
    # not a fabricated announcement date; do not bridge an explicit NaN.
    previous_rate: dict[str, WorldObservation] = {}
    rates = sorted(
        (row for row in observations if row.metric == "policy_rate"),
        key=lambda row: (row.area_id, row.period_start),
    )
    for rate_row in rates:
        if rate_row.value is None:
            previous_rate.pop(rate_row.area_id, None)
            continue
        prior_rate = previous_rate.get(rate_row.area_id)
        if (
            prior_rate is not None
            and prior_rate.value is not None
            and rate_row.value != prior_rate.value
        ):
            observations.append(
                WorldObservation(
                    area_id=rate_row.area_id,
                    metric="policy_rate_change_bp",
                    period_start=rate_row.period_start,
                    period_end=rate_row.period_end,
                    frequency="daily",
                    unit="basis_point",
                    value=100 * (rate_row.value - prior_rate.value),
                    status="observed",
                    definition=rate_row.definition
                    + f"; change since prior reported rate on {prior_rate.period_start.isoformat()}"
                    " (not announcement date)",
                    receipt=receipt,
                )
            )
        previous_rate[rate_row.area_id] = rate_row
    return tuple(sorted(observations, key=lambda row: (row.area_id, row.metric, row.period_start)))
