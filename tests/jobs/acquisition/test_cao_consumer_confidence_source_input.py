"""The scheduled direct confidence input uses the existing generic seed path."""

from contextlib import closing
from datetime import date

import pytest
from tests.engine.data_collection.providers.test_cao_consumer_confidence import (
    INFID,
    LISTING,
    MONTH,
    PUBLICATION,
    RECEIPT,
    SOURCE,
    workbook,
)
from tests.helpers.native_handoff import publish_fixture_input
from tests.helpers.r2_store import MemoryR2Store

from baibai_engine.data_collection.acquisition import policy
from baibai_engine.data_collection.providers import cao_consumer_confidence as provider
from baibai_engine.data_collection.providers import cao_consumer_confidence_document as document
from baibai_engine.data_collection.receipts.native_sources import store
from baibai_engine.data_collection.receipts.native_sources.documents import (
    SourceDocument,
    read_documents,
    store_document,
)
from baibai_engine.data_collection.receipts.native_sources.planning_inputs import (
    validate_planning_input,
)
from baibai_engine.data_collection.receipts.native_sources.records import store_snapshot
from baibai_jobs.acquisition.source_inputs import load_input
from baibai_jobs.integration.economic_handoff import acquire, selected_sources

OLD = "estat-consumer-confidence-ci"
DAY = date(2026, 12, 31)
GROUP = "economic-cao_consumer_confidence"


def _old_run(connection):
    connection.execute(
        "INSERT INTO economic_source_runs VALUES (?,?,?,?,?,?,?,?,?)",
        (
            "legacy-ci",
            OLD,
            "2026-10-01",
            "2026-10-31",
            RECEIPT.isoformat(),
            RECEIPT.isoformat(),
            "ok",
            1,
            None,
        ),
    )


def test_next_common_republishes_both_scoped_inputs_without_reacquiring(tmp_path, monkeypatch):
    canonical = tmp_path / "canonical.sqlite"
    body = workbook()
    with closing(store.initialize_database(canonical)) as connection, connection:
        _old_run(connection)
        store_snapshot(
            connection,
            source_id=OLD,
            observed_at=date(2026, 10, 1),
            fetched_at=RECEIPT,
            records=[{"$": "35"}],
        )
        store_document(
            connection,
            SourceDocument(
                source_id=SOURCE,
                request_key=document.REQUEST_KEY,
                source_url=document.download_url(INFID),
                content_type=document.CONTENT_TYPE,
                fetched_at=RECEIPT,
                payload=body,
                metadata={
                    "published_on": PUBLICATION.isoformat(),
                    "latest_observed_month": MONTH.isoformat(),
                    "stat_infid": INFID,
                    "listing_url": document.LANDING,
                    "estat_metadata_url": document.metadata_url(INFID),
                },
            ),
        )
    before = canonical.read_bytes()
    assert selected_sources("cao_consumer_confidence") == [SOURCE]
    assert OLD not in selected_sources("estat")
    assert policy.retains_all_returned_periods(
        policy.acquisition_group_sources("cao_consumer_confidence")[0]
    )

    remote = MemoryR2Store()
    inputs = {}
    for group in ("economic-estat", GROUP):
        publish_fixture_input(
            remote,
            economic=canonical,
            identity="direct-cci",
            asof=DAY,
            generations={"economic_etag": "fixed"},
            group=group,
        )
        target = tmp_path / (group + ".sqlite")
        load_input(remote, group, target, tmp_path / group)
        inputs[group] = target
        with closing(store.open_read_only_connection(target)) as connection:
            assert (
                connection.execute("SELECT COUNT(*) FROM economic_source_documents").fetchone()[0]
                == 0
            )
            assert (
                connection.execute("SELECT COUNT(*) FROM economic_source_records").fetchone()[0]
                == 0
            )
            assert (
                connection.execute(
                    "SELECT COUNT(*) FROM economic_source_runs WHERE source_id=?", (OLD,)
                ).fetchone()[0]
                == 0
            )
            assert (
                connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='economic_estat_consumer_confidence_ci_input_days'"
                ).fetchone()
                is None
            )
    assert canonical.read_bytes() == before

    # A pre-switch eStat seed containing the old source's run must not be used.
    with closing(store.initialize_database(inputs["economic-estat"])) as connection, connection:
        _old_run(connection)
    with pytest.raises(ValueError, match="contains another source"):
        validate_planning_input(inputs["economic-estat"], "economic-estat")

    # The ordinary group can consume its new empty seed, checking one complete edition.
    calls = []

    def fake_fetch(_session, url, **kwargs):
        calls.append(url)
        return {document.LANDING: LISTING, document.download_url(INFID): body}[url]

    monkeypatch.setattr(provider, "fetch_bytes", fake_fetch)
    packet = tmp_path / "packet"
    assert acquire("cao_consumer_confidence", "", DAY, packet, inputs[GROUP]) == 0
    assert calls == [document.LANDING, document.download_url(INFID)]
    with closing(store.open_read_only_connection(packet / "receipts.sqlite")) as connection:
        (source,) = tuple(read_documents(connection, SOURCE))
        assert source.payload == body
        assert source.metadata["published_on"] == PUBLICATION.isoformat()
    assert canonical.read_bytes() == before
