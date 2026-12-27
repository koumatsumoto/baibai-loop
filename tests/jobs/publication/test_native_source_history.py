"""Native price/calendar publication preserves historical financial originals."""

import gzip
import sqlite3
from contextlib import closing
from datetime import date

import pytest
from tests.engine.data_collection.providers.jquants.test_calendar_native import (
    attempt as calendar_attempt,
)
from tests.helpers.lake_fixture_publication import (
    seed_lake_release_fixture,
    seed_prepared_market_lake_fixture,
)
from tests.helpers.lake_policy import narrow_release_policy
from tests.helpers.lake_release import market_store
from tests.helpers.r2_store import MemoryR2Store
from tests.jobs.integration.test_price_native_models import DAY
from tests.jobs.integration.test_price_native_models import attempt as price_attempt

import baibai_jobs.publication.snapshot_publication as publication
from baibai_engine.data_collection.providers.jquants.calendar_native import CalendarL1
from baibai_engine.data_collection.providers.jquants.price_native import PriceL1
from baibai_jobs.publication.datasets import LAKE_DATASETS

POINTER = "lake/pointers/market/current.json"


@pytest.fixture
def mixed_release(tmp_path, monkeypatch):
    names = ("jquants.source_pages", "jquants.short_sale_reports")
    narrow_release_policy(monkeypatch, datasets=names)
    monkeypatch.setattr(publication, "LAKE_DATASETS", {n: LAKE_DATASETS[n] for n in names})
    monkeypatch.setattr(publication, "lake_verified_git_commit", lambda: "a" * 40)

    def create(rows):
        store = MemoryR2Store()
        for owner_type, label, received in (
            (PriceL1, "price", price_attempt("price", day=DAY)),
            (CalendarL1, "calendar", calendar_attempt("calendar", start=DAY)),
        ):
            owner = owner_type(store, tmp_path / label)
            owner.initialize()
            owner.commit([received])
        market = market_store(tmp_path / "market.sqlite")
        with closing(sqlite3.connect(market)) as connection, connection:
            for index, (source, received) in enumerate(rows):
                connection.execute(
                    "INSERT INTO jquants_source_pages VALUES (?,?,?,?,?,?,?)",
                    (
                        f"legacy-{index}",
                        0,
                        source,
                        "{}",
                        received + "T00:00:00+00:00",
                        received,
                        gzip.compress(b'{"data":[]}'),
                    ),
                )
        from tests.helpers.native_margin_sources import seed_short_reports

        seed_short_reports(store, market, tmp_path / "short-baseline")
        mirror = tmp_path / "mirror"
        from tests.helpers.lake_release import export_market_fixture

        from baibai_engine.storage.snapshots.release import create_release
        from baibai_engine.storage.sqlite.source_cache.lake_origin import (
            LakeStoreOrigin,
            write_lake_store_origin,
        )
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
            release_id="old-mixed",
            catalog=publication.LAKE_DATASETS,
            policy=release_policy_for_profile("production"),
        )
        seed_lake_release_fixture(
            mirror_root=mirror, release_manifest_path=release_path, store=store
        )
        pointer = publication._serving_pointer(store).pointer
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


def test_native_publication_keeps_historical_financial_originals(mixed_release):
    store, market, mirror, originals = mixed_release([("financial_summaries", "2026-02-01")])
    with closing(sqlite3.connect(market)) as connection:
        raw = connection.execute("SELECT * FROM jquants_source_pages").fetchall()
    with publication.prepare_market_lake(
        sqlite_path=market, mirror_root=mirror, store=store, as_of=DAY, release_id="native"
    ) as prepared:
        actual = prepared.export.datasets["jquants.source_pages"].manifest
        assert actual.coverage_start == date(2026, 2, 1)
        seed_prepared_market_lake_fixture(prepared, store=store)
    assert all(store.values[key].body == body for key, body in originals.items())
    # Normal Market publication needs neither a retired master head nor its packs.
    assert not any(key.startswith("l1/jquants/master/") for key in store.get_keys)
    with closing(sqlite3.connect(market)) as connection:
        assert connection.execute("SELECT * FROM jquants_source_pages").fetchall() == raw
        assert connection.execute(
            "SELECT ticker,short_shares,short_trading_units FROM jquants_short_sale_reports "
            "ORDER BY disclosed_at"
        ).fetchall() == [("7203", 600, 6), ("6758", None, None)]


@pytest.mark.parametrize("source", ["daily_bars", "market_calendar"])
def test_legacy_price_or_calendar_raw_blocks_publication_without_removal(mixed_release, source):
    store, market, mirror, originals = mixed_release(
        [(source, "2026-01-01"), ("financial_summaries", "2026-02-01")]
    )
    pointer = store.values[POINTER].body
    with closing(sqlite3.connect(market)) as connection:
        raw = connection.execute(
            "SELECT * FROM jquants_source_pages ORDER BY request_id,page_index"
        ).fetchall()
    with (
        pytest.raises(ValueError, match=f"{source} legacy raw pages"),
        publication.prepare_market_lake(
            sqlite_path=market, mirror_root=mirror, store=store, as_of=DAY, release_id="old-layout"
        ),
    ):
        pytest.fail("the current owner must not migrate the old SQL raw layout")
    assert store.values[POINTER].body == pointer
    assert all(store.values[key].body == body for key, body in originals.items())
    with closing(sqlite3.connect(market)) as connection:
        assert (
            connection.execute(
                "SELECT * FROM jquants_source_pages ORDER BY request_id,page_index"
            ).fetchall()
            == raw
        )


def test_native_only_capture_needs_no_optional_historical_dataset(mixed_release):
    store, market, mirror, originals = mixed_release([])
    with publication.prepare_market_lake(
        sqlite_path=market, mirror_root=mirror, store=store, as_of=DAY, release_id="native-only"
    ) as prepared:
        assert "jquants.source_pages" not in prepared.release.datasets
        seed_prepared_market_lake_fixture(prepared, store=store)
    assert all(store.values[key].body == body for key, body in originals.items())
