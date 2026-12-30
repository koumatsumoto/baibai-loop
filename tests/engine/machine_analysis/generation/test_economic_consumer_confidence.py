"""One direct confidence edition in generation, never a splice or a late older replacement."""

import json
from contextlib import closing
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import pytest
from tests.engine.data_collection.providers.test_cao_consumer_confidence import (
    INFID,
    MONTH,
    OLD_INFID,
    PUBLICATION,
    RECEIPT,
    SOURCE,
    workbook,
)
from tests.helpers.r2_store import MemoryR2Store

from baibai_engine.data_collection.providers import cao_consumer_confidence_document as document
from baibai_engine.data_collection.receipts.native_sources.documents import (
    SourceDocument,
    read_documents,
    store_document,
)
from baibai_engine.data_collection.receipts.native_sources.records import store_snapshot
from baibai_engine.data_collection.receipts.native_sources.store import initialize_database
from baibai_engine.machine_analysis.generation.economic_inputs import (
    EconomicInputSession,
    rebuild_economic_input,
)
from baibai_engine.machine_analysis.generation.runners.reading_rules import (
    DEFAULT_RULES_PATH,
    load_reading_rules,
)
from baibai_engine.machine_analysis.observations.economic_indicators.definitions import (
    load_definitions,
)
from baibai_engine.machine_analysis.observations.economic_indicators.service import (
    IndicatorsService,
)
from baibai_engine.machine_analysis.observations.economic_indicators.validation import (
    UnavailableObservationError,
)

SERIES_ID = "jp.consumer_confidence"
OLD_SOURCE = "estat-consumer-confidence-ci"


def _retain(connection, month, publication, infid, received, *, revised=False):
    original = SourceDocument(
        source_id=SOURCE,
        request_key=document.REQUEST_KEY,
        source_url=document.download_url(infid),
        content_type=document.CONTENT_TYPE,
        fetched_at=received,
        payload=workbook(month, revised=revised),
        metadata={
            "published_on": publication.isoformat(),
            "latest_observed_month": month.isoformat(),
            "stat_infid": infid,
            "listing_url": document.LANDING,
            "estat_metadata_url": document.metadata_url(infid),
        },
    )
    store_document(connection, original)


def _reading(context):
    return next(row for row in context["reading"]["series"] if row["series_id"] == SERIES_ID)


def _fixed_reading(remote, path, *, asof, evaluated):
    saved = EconomicInputSession(remote).retain(path, as_of=asof, evaluation_time=evaluated)
    selected = json.loads(
        remote.values[
            "fixed-inputs/economic/v1/" + saved.descriptor["selection_sha256"] + ".json"
        ].body
    )
    assert SOURCE in selected["sources"]
    assert OLD_SOURCE not in selected["sources"]
    assert SOURCE not in selected["record_ranges"]
    assert OLD_SOURCE not in selected["record_ranges"]
    member = selected["months"].get(SOURCE + "/documents")
    keys = (
        []
        if member is None
        else [
            tuple(row["key"])
            for row in json.loads(
                remote.values["fixed-inputs/economic/v1/" + member + ".json"].body
            )["documents"]
        ]
    )
    context = rebuild_economic_input(remote, path, saved).context
    return saved, keys, _reading(context)


def test_direct_series_reads_one_comparable_edition_and_keeps_l1_originals(tmp_path):
    path = tmp_path / "raw.sqlite"
    revised = RECEIPT + timedelta(hours=1)
    late_old = RECEIPT + timedelta(hours=3)
    corrected_publication = date(2026, 12, 15)
    with closing(initialize_database(path)) as connection, connection:
        _retain(connection, MONTH, PUBLICATION, INFID, RECEIPT)
        _retain(connection, MONTH, corrected_publication, INFID, revised, revised=True)
        _retain(connection, MONTH, PUBLICATION, INFID, RECEIPT + timedelta(hours=2))
        _retain(connection, date(2026, 10, 1), date(2026, 10, 29), OLD_INFID, late_old)
        store_snapshot(
            connection,
            source_id=OLD_SOURCE,
            observed_at=MONTH,
            fetched_at=late_old,
            records=[
                {"@time": "2026001111", "@cat01": "1060", "@tab": "200", "@unit": "pt", "$": "88"}
            ],
        )
    before = path.read_bytes()
    assert load_definitions().by_id()[SERIES_ID].source_id == SOURCE
    rule = load_reading_rules(DEFAULT_RULES_PATH).resolve(series_id=SERIES_ID, frequency="monthly")
    assert (rule.publication_lag_days, rule.short_trend_months, rule.long_trend_months) == (
        45,
        3,
        12,
    )
    observed = IndicatorsService(path).get_range(SERIES_ID, start=date(2004, 4, 1), end=MONTH)
    assert observed.observations[0].observed_at == date(2013, 4, 1)
    assert observed.observations[-1].observed_at == MONTH
    assert observed.observations[-1].value == 34.6
    assert {row.source_url for row in observed.observations} == {document.download_url(INFID)}
    assert {row.vintage_at for row in observed.observations} == {revised}
    assert {row.unit for row in observed.observations} == {"pt"}
    values = {row.observed_at: row.value for row in observed.observations}
    assert values[date(2026, 5, 1)] == 0
    assert date(2026, 6, 1) not in values
    assert date(2026, 7, 1) not in values
    assert date(2013, 3, 1) not in values
    assert path.read_bytes() == before
    # If the selected whole edition is unreadable, do not revive a prior one.
    with closing(initialize_database(path)) as connection, connection:
        selected = next(read_documents(connection, SOURCE, request_key="history", cutoff=revised))
        store_document(
            connection,
            replace(selected, fetched_at=late_old + timedelta(hours=1), payload=b"bad XLSX"),
        )
    with pytest.raises(UnavailableObservationError, match="original is unreadable"):
        IndicatorsService(path).get_range(SERIES_ID, start=MONTH, end=MONTH)


def test_fixed_generation_selects_exact_eligible_edition_without_future_or_late_old(tmp_path):
    path = tmp_path / "raw.sqlite"
    remote = MemoryR2Store()
    late_old = RECEIPT + timedelta(hours=1)
    revised = RECEIPT + timedelta(hours=2)
    # The real source receipt is 12/31 JST, after this price session;
    # its publication was already on 12/2 and evaluation is after receipt.
    asof = date(2026, 12, 30)
    evaluated = RECEIPT + timedelta(minutes=90)
    with closing(initialize_database(path)) as connection, connection:
        _retain(connection, MONTH, PUBLICATION, INFID, RECEIPT)
        _retain(connection, date(2026, 10, 1), date(2026, 10, 29), OLD_INFID, late_old)
        _retain(connection, MONTH, PUBLICATION, INFID, revised, revised=True)
        _retain(
            connection,
            date(2026, 12, 1),
            date(2027, 1, 6),
            "000040542000",
            datetime(2027, 1, 6, 5, 10, tzinfo=UTC),
        )
        store_snapshot(
            connection,
            source_id=OLD_SOURCE,
            observed_at=MONTH,
            fetched_at=RECEIPT,
            records=[
                {"@time": "2026001111", "@cat01": "1060", "@tab": "200", "@unit": "pt", "$": "88"}
            ],
        )
    before = path.read_bytes()
    saved, keys, reading = _fixed_reading(remote, path, asof=asof, evaluated=evaluated)
    assert keys == [(SOURCE, "history", RECEIPT.isoformat(timespec="microseconds"))]
    assert reading["latest_value"] == 34.5
    assert reading["observed_at"] == MONTH.isoformat()
    assert reading["short_trend"]["change"] == -1.0
    assert reading["long_trend"]["change"] == pytest.approx(-2.7)
    assert reading["unit"] == "pt"
    assert reading["vintage_at"] == RECEIPT.isoformat()

    _, next_keys, next_reading = _fixed_reading(
        remote, path, asof=asof, evaluated=datetime(2027, 1, 7, tzinfo=UTC)
    )
    assert next_keys == [(SOURCE, "history", revised.isoformat(timespec="microseconds"))]
    assert next_reading["latest_value"] == 34.6
    # The retained older October edition is eligible by publication on 12/1,
    # even though actually received later; November is not.
    _, old_keys, old_reading = _fixed_reading(
        remote, path, asof=date(2026, 12, 1), evaluated=evaluated
    )
    assert old_keys == [(SOURCE, "history", late_old.isoformat(timespec="microseconds"))]
    assert old_reading["latest_value"] == 35
    # No receipt known by evaluation, and no old CI fallback.
    _, absent_keys, absent = _fixed_reading(
        remote, path, asof=asof, evaluated=RECEIPT - timedelta(microseconds=1)
    )
    assert absent_keys == []
    assert absent["latest_value"] is None
    assert _reading(rebuild_economic_input(remote, path, saved).context) == reading
    assert path.read_bytes() == before
