"""Current native source publication preserves unrelated historical originals."""

import gzip
import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import UTC, date, datetime

import pytest
from tests.helpers.lake_fixture_publication import (
    seed_lake_release_fixture,
    seed_prepared_market_lake_fixture,
)
from tests.helpers.lake_policy import narrow_release_policy
from tests.helpers.lake_release import market_store
from tests.helpers.margin_alerts_native import attempt as alert_attempt
from tests.helpers.master_calendar_native import (
    native_master_calendar_publication as native_master_calendar_publication,
)
from tests.helpers.price_native import native_price_publication as native_price_publication
from tests.helpers.r2_store import MemoryR2Store
from tests.helpers.short_sale_reports_native import attempt as short_attempt

import baibai_jobs.publication.snapshot_publication as publication
from baibai_engine.data_collection.providers.jquants.margin_alerts_native import MarginAlertsL1
from baibai_engine.data_collection.providers.jquants.short_sale_reports_native import (
    ShortSaleReportsL1,
)
from baibai_engine.machine_analysis.observations.jquants_writer import (
    store_jquants_margin_alerts,
    store_jquants_short_sale_reports,
)
from baibai_jobs.publication.datasets import LAKE_DATASETS

DAY = date(2026, 10, 1)
AT = datetime(2026, 10, 1, tzinfo=UTC)
POINTER = "lake/pointers/market/current.json"


@pytest.fixture(params=["margin_alerts", "short_sale_reports"])
def native_source(request):
    return request.param


@pytest.fixture
def native_margin_release(tmp_path, monkeypatch, native_source):
    names = ("jquants.source_pages", f"jquants.{native_source}")
    narrow_release_policy(monkeypatch, datasets=names)
    monkeypatch.setattr(publication, "LAKE_DATASETS", {name: LAKE_DATASETS[name] for name in names})
    monkeypatch.setattr(publication, "lake_verified_git_commit", lambda: "a" * 40)

    def create(remaining=(), *, legacy=False, committed=True):
        store = MemoryR2Store()
        market = market_store(tmp_path / "market.sqlite")
        sources = (native_source,)
        if "short_sale_reports" in sources:
            with closing(sqlite3.connect(market)) as connection, connection:
                connection.execute("DELETE FROM jquants_short_sale_reports")
                connection.execute(
                    "DELETE FROM source_coverage WHERE source='jquants_short_sale_reports'"
                )
        for source in sources:
            if source == "margin_alerts":
                owner = MarginAlertsL1(store, tmp_path / source)
                received = alert_attempt(source, day=DAY, at=AT)
                writer = store_jquants_margin_alerts
            else:
                owner = ShortSaleReportsL1(store, tmp_path / source)
                received = short_attempt(source, day=DAY, at=AT)
                writer = store_jquants_short_sale_reports
            owner.initialize()
            received = replace(received, attempted_at=None)
            if committed:
                owner.commit([received])
            with closing(sqlite3.connect(market)) as connection, connection:
                if legacy:
                    for index, page in enumerate(received.pages):
                        connection.execute(
                            "INSERT INTO jquants_source_pages VALUES (?,?,?,?,?,?,?)",
                            (
                                received.request_id,
                                index,
                                page.source,
                                json.dumps(dict(page.query)),
                                page.received_at.isoformat(),
                                page.received_at.date().isoformat(),
                                gzip.compress(page.body, mtime=0),
                            ),
                        )
                writer(
                    connection,
                    json.loads(received.pages[0].body)["data"],
                    requested_start=DAY,
                    requested_end=DAY,
                    fetched_at_utc=AT.isoformat(),
                )
        with closing(sqlite3.connect(market)) as connection, connection:
            for index, (source, received_on) in enumerate(remaining):
                connection.execute(
                    "INSERT INTO jquants_source_pages VALUES (?,?,?,?,?,?,?)",
                    (
                        f"remaining-{index}",
                        0,
                        source,
                        "{}",
                        received_on + "T00:00:00+00:00",
                        received_on,
                        gzip.compress(b'{"data":[]}', mtime=0),
                    ),
                )
        mirror = tmp_path / "mirror"
        # Seed an exact prior release, including an unexpected old layout only
        # in the rejection cases. Current publication owns the native projection.
        from tests.helpers.lake_release import export_market_fixture

        from baibai_engine.storage.snapshots.release import create_release
        from baibai_jobs.publication.policy import release_policy_for_profile

        exported = export_market_fixture(
            sqlite_path=market,
            mirror_root=mirror,
            producer_git_commit="a" * 40,
            catalog=publication.LAKE_DATASETS,
            expected_store_origin=None,
        )
        release_path, _ = create_release(
            dataset_manifest_paths=[item.manifest_path for item in exported.datasets.values()],
            mirror_root=mirror,
            release_id="old-margin",
            catalog=publication.LAKE_DATASETS,
            policy=release_policy_for_profile("production"),
        )
        seed_lake_release_fixture(
            mirror_root=mirror, release_manifest_path=release_path, store=store
        )
        from baibai_engine.storage.sqlite.source_cache.lake_origin import (
            LakeStoreOrigin,
            write_lake_store_origin,
        )
        from baibai_jobs.publication.snapshot_publication import _serving_pointer

        pointer = _serving_pointer(store).pointer
        with closing(sqlite3.connect(market)) as connection, connection:
            write_lake_store_origin(
                connection,
                LakeStoreOrigin(
                    release_id=pointer.release_id, release_manifest_sha256=pointer.manifest_sha256
                ),
            )
        originals = {key: item.body for key, item in store.values.items() if key != POINTER}
        return store, market, mirror, originals

    return create


def test_native_margin_exports_remaining_sources_and_preserves_originals(
    native_margin_release, native_source
):
    store, market, mirror, originals = native_margin_release(
        [("financial_summaries", "2026-10-02")]
    )
    query = {
        "margin_alerts": "SELECT * FROM jquants_margin_alerts ORDER BY 1,2",
        "short_sale_reports": "SELECT * FROM jquants_short_sale_reports ORDER BY 1,2",
    }[native_source]
    with closing(sqlite3.connect(market)) as connection:
        raw = connection.execute("SELECT * FROM jquants_source_pages").fetchall()
        normalized = connection.execute(query).fetchall()
    assert raw[0][2] == "financial_summaries"
    assert normalized
    with publication.prepare_market_lake(
        sqlite_path=market, mirror_root=mirror, store=store, as_of=DAY, release_id="native-margin"
    ) as prepared:
        assert prepared.export.datasets["jquants.source_pages"].manifest.coverage_start == date(
            2026, 10, 2
        )
        seed_prepared_market_lake_fixture(prepared, store=store)
    assert all(store.values[key].body == body for key, body in originals.items())
    with closing(sqlite3.connect(market)) as connection:
        assert connection.execute("SELECT * FROM jquants_source_pages").fetchall() == raw
        assert connection.execute(query).fetchall() == normalized


def test_native_margin_without_historical_pages_omits_optional_dataset(
    native_margin_release,
):
    store, market, mirror, originals = native_margin_release()
    with publication.prepare_market_lake(
        sqlite_path=market, mirror_root=mirror, store=store, as_of=DAY, release_id="only-native"
    ) as prepared:
        assert "jquants.source_pages" not in prepared.release.datasets
        seed_prepared_market_lake_fixture(prepared, store=store)
    assert all(store.values[key].body == body for key, body in originals.items())


@pytest.mark.parametrize("committed", [True, False])
def test_old_margin_receipt_is_rejected_even_if_already_in_native_l1(
    native_margin_release, native_source, committed
):
    store, market, mirror, originals = native_margin_release(
        [("financial_summaries", "2026-10-02")], legacy=True, committed=committed
    )
    pointer = store.values[POINTER].body
    with closing(sqlite3.connect(market)) as connection:
        before = connection.execute(
            "SELECT * FROM jquants_source_pages ORDER BY request_id,page_index"
        ).fetchall()
    assert len(before) == 2
    with (
        pytest.raises(ValueError, match=f"{native_source} legacy raw pages"),
        publication.prepare_market_lake(
            sqlite_path=market, mirror_root=mirror, store=store, as_of=DAY, release_id="old-layout"
        ),
    ):
        pytest.fail("the current owner must not migrate an old SQL raw layout")
    assert store.values[POINTER].body == pointer
    assert all(store.values[key].body == body for key, body in originals.items())
    with closing(sqlite3.connect(market)) as connection:
        assert (
            connection.execute(
                "SELECT * FROM jquants_source_pages ORDER BY request_id,page_index"
            ).fetchall()
            == before
        )


pytestmark = pytest.mark.usefixtures(
    "native_price_publication", "native_master_calendar_publication"
)
