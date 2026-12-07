"""JP margin balances stay in native L1 for research, outside the ordinary Machine."""

from contextlib import closing
from datetime import date, timedelta

import pytest
from tests.helpers.margin_interest_native import AT, DAY, attempt, calendar, records
from tests.helpers.master_calendar_native import (
    native_master_calendar_publication as native_master_calendar_publication,
)
from tests.helpers.price_native import native_price_publication as native_price_publication
from tests.helpers.r2_store import MemoryR2Store

from baibai_engine.data_collection.providers.jquants.margin_interest_native import (
    HEAD_KEY,
    MarginInterestL1,
)
from baibai_engine.machine_analysis.generation.margin_interest_inputs import (
    INPUT_PREFIX,
)
from baibai_engine.machine_analysis.observations.jquants_decode import (
    JQUANTS_NUMERIC_PROJECTION_REVISION,
)
from baibai_engine.storage.snapshots.models import NativeL1SourceRef
from baibai_engine.storage.snapshots.writer import export_dataset_snapshot, sealed_sqlite_snapshot
from baibai_engine.storage.sqlite.source_cache.schema import open_connection
from baibai_jobs.integration import margin_interest_native as projection

WEEK = date(2026, 9, 18)
NAMES = ("jquants.weekly_margin", "jquants.all_issues_daily_margin")


def setup(tmp_path):
    store = MemoryR2Store()
    owner = MarginInterestL1(store, tmp_path / "raw")
    owner.initialize()
    owner.commit(
        [attempt("weekly", day=WEEK), attempt("daily", rows=records(publication=date(2026, 9, 28)))]
    )
    cal = calendar(store, tmp_path / "calendar", WEEK, DAY)
    market, mirror = tmp_path / "market.sqlite", tmp_path / "mirror"
    return store, owner, cal, market, mirror


def rows(path):
    with closing(open_connection(path)) as connection:
        return tuple(
            connection.execute(f"SELECT * FROM {table} ORDER BY 1,2").fetchall()
            for table in ("jquants_weekly_margin", "jquants_all_issues_daily_margin")
        )


@pytest.mark.parametrize("is_weekly", [True, False])
def test_bounded_research_preserves_meaning_of_invalid_and_missing_balance(tmp_path, is_weekly):
    store, owner, cal, market, _ = setup(tmp_path)
    balance = WEEK if is_weekly else DAY
    publication = None if is_weekly else date(2026, 9, 28)
    good = {**records(balance, publication=publication)[0], "Code": "72030"}
    owner.commit(
        [
            attempt(
                "corrected",
                day=balance,
                at=AT + timedelta(hours=1),
                rows=[*records(balance, long=True, publication=publication), good],
            )
        ]
    )
    saved = projection.fixed_input(
        store, owner.fixed(), cal, start=WEEK, end=DAY, evaluated_at=AT + timedelta(hours=1)
    )
    result = projection.materialize_saved_input(store, saved, output=market)
    table = "jquants_weekly_margin" if is_weekly else "jquants_all_issues_daily_margin"
    with closing(open_connection(market)) as connection:
        values = connection.execute(
            f"SELECT ticker,long_vol FROM {table} ORDER BY ticker"
        ).fetchall()
    assert values == ([("1301", None), ("7203", 2000)] if is_weekly else [("7203", 2000)])
    assert result["coverage_status"] == ("complete" if is_weekly else "partial")


def test_bounded_research_distinguishes_failed_and_returned_empty_balance(tmp_path):
    store, owner, cal, market, _ = setup(tmp_path)

    def read_fixed(output, at):
        fixed = projection.fixed_input(
            store, owner.fixed(), cal, start=WEEK, end=DAY, evaluated_at=at
        )
        return projection.materialize_saved_input(store, fixed, output=output)

    owner.commit([attempt("interrupted", at=AT + timedelta(hours=1), partial=True)])
    result = read_fixed(market, AT + timedelta(hours=1))
    assert result["weekly_coverage_status"] == "complete"
    assert result["daily_coverage_status"] == "partial"
    assert result["daily_rows"] == 1
    owner.commit([attempt("returned-empty", at=AT + timedelta(hours=2), rows=[])])
    result = read_fixed(tmp_path / "empty.sqlite", AT + timedelta(hours=2))
    assert result["daily_rows"] == 0
    assert result["daily_coverage_status"] == "partial"


@pytest.mark.parametrize("mode", ["daily", "full"])
def test_daily_cuts_over_from_published_credit_to_bounded_research(tmp_path, monkeypatch, mode):
    from types import SimpleNamespace

    from tests.helpers.jquants_receipts import body
    from tests.helpers.lake_policy import narrow_release_policy

    from baibai_engine.data_collection.providers.jquants.contracts import JQuantsPage
    from baibai_engine.data_collection.providers.jquants.price_native import PriceAttempt, PriceL1
    from baibai_engine.storage.snapshots.duck import lake_session
    from baibai_engine.storage.snapshots.objects import LakeObjectCache
    from baibai_engine.storage.snapshots.reader import resolve_current_release
    from baibai_engine.storage.snapshots.release import create_release
    from baibai_engine.storage.snapshots.transfer import make_market_transfer
    from baibai_engine.storage.sqlite.source_cache.lake_origin import (
        LakeStoreOrigin,
        write_lake_store_origin,
    )
    from baibai_jobs.publication import snapshot_publication as publication
    from baibai_jobs.publication.datasets import LAKE_DATASETS
    from baibai_jobs.publication.policy import release_policy_for_profile
    from baibai_jobs.publication.snapshot_release import publish_release
    from baibai_jobs.publication.snapshot_write_cli import hydrate_release, prepare_market_transfer

    store, owner, cal, market, mirror = setup(tmp_path)
    prices = PriceL1(store, mirror / "price-native")
    prices.initialize()
    originals = []
    for offset in range((DAY - WEEK).days + 1):
        day = WEEK + timedelta(days=offset)
        if day.weekday() >= 5:  # No provider request on the two known closed days.
            continue
        text = day.isoformat()
        page = JQuantsPage(
            "daily_bars",
            {"date": text},
            AT,
            body(
                [
                    {
                        "Date": text,
                        "Code": "13010",
                        "O": 99,
                        "H": 101,
                        "L": 98,
                        "C": 100,
                        "AdjFactor": 1,
                        "Vo": 1500,
                        "Va": 150000,
                    }
                ]
            ),
        )
        originals.append(PriceAttempt("price-" + text, day, AT, (page,)))
    prices.commit(originals)
    active = ("jquants.market_calendar", "jquants.daily_bars")
    catalog = {name: LAKE_DATASETS[name] for name in (*active, *NAMES)}
    narrow_release_policy(monkeypatch, datasets=catalog)
    monkeypatch.setattr(publication, "LAKE_DATASETS", catalog)
    monkeypatch.setattr(publication, "lake_verified_git_commit", lambda: "a" * 40)
    source = SimpleNamespace(read_bytes=store.get_bytes)
    from tests.helpers.financial_native import fixed_empty_financial_input
    from tests.helpers.master_calendar_native import pinned_jp_listing

    from baibai_engine.machine_analysis.generation.inputs import read_and_generate_models
    from baibai_engine.machine_analysis.models.company_financials.metrics.models import (
        DEFAULT_TTM_RULES,
    )
    from baibai_engine.machine_analysis.models.company_growth.models import InputRelease
    from baibai_engine.machine_analysis.screening.policies.discovery import (
        evaluate_discovery_rows,
        project_discovery_row,
    )

    financial = fixed_empty_financial_input(tmp_path / "financial", DAY)

    def ordinary_outputs(snapshot):
        # Hold price, calendar, release provenance and evaluation clock constant. Vary only
        # whether ordinary generation can see populated credit tables in its working store.
        generation = read_and_generate_models(
            generation_id="control",
            market_snapshot=snapshot,
            market_release=InputRelease(release_id="control", manifest_sha256="a" * 64),
            financial_input=financial,
            economic_input=None,
            as_of=DAY,
            evaluation_time=AT,
            ttm_rules=DEFAULT_TTM_RULES,
            current_master=pinned_jp_listing(as_of=DAY, tickers=("1301",)),
        )
        models = tuple(generation.models)
        result = project_discovery_row(
            "1301",
            models=tuple(m for m in models if m.subject == "1301"),
            metadata=generation.metadata,
        )
        assert result["price_ready"] is True
        selected = evaluate_discovery_rows(
            generation.metadata, tickers=generation.subjects, rows={"1301": result}
        )
        return models, selected

    # Existing production transfers are empty SQLite copies bound to a mixed release.
    # Build it with real credit originals, projections and published objects.
    saved = projection.fixed_input(store, owner.fixed(), cal, start=WEEK, end=DAY, evaluated_at=AT)
    assert any(key.startswith(INPUT_PREFIX) for key in store.put_keys)
    writes = tuple(store.put_keys)
    report = projection.materialize_saved_input(store, saved, output=market)
    assert report["coverage_status"] == "complete"
    assert tuple(store.put_keys) == writes
    digest = saved.descriptor["selection_sha256"]
    source_ref = NativeL1SourceRef(
        kind="native_l1",
        source_id=f"native-l1-{digest[:24]}",
        sha256=digest,
        namespace="jquants-margin-interest",
        key=f"{INPUT_PREFIX}selections/{digest}.json",
    )
    with sealed_sqlite_snapshot(sqlite_path=market, mirror_root=mirror) as snapshot:
        credit = {
            name: export_dataset_snapshot(
                dataset=catalog[name],
                source_snapshot=snapshot,
                native_source=source_ref,
                native_coverage_status="complete",
                object_date_grain="month",
                mirror_root=mirror,
                producer_git_commit="a" * 40,
                projection_revision=JQUANTS_NUMERIC_PROJECTION_REVISION,
            )
            for name in NAMES
        }
    expected = rows(market)
    assert all(expected)
    credit_paths = [item.manifest_path for item in credit.values()]
    with monkeypatch.context() as initial:
        narrow_release_policy(initial, datasets=active)
        initial.setattr(publication, "LAKE_DATASETS", {name: catalog[name] for name in active})
        with publication.prepare_market_lake(
            sqlite_path=market, mirror_root=mirror, store=store, as_of=DAY
        ) as core:
            active_paths = [item.manifest_path for item in core.export.datasets.values()]
            with_credit = ordinary_outputs(core.source_snapshot)
    path, _ = create_release(
        dataset_manifest_paths=[*active_paths, *credit_paths],
        mirror_root=mirror,
        release_id="mixed-credit",
        catalog=catalog,
        policy=release_policy_for_profile("production"),
    )
    publish_release(mirror_root=mirror, release_manifest_path=path, store=store)
    old = resolve_current_release(
        source, catalog=catalog, policy=release_policy_for_profile("production")
    )
    with closing(open_connection(market)) as connection, connection:
        write_lake_store_origin(connection, LakeStoreOrigin(old.release_id, old.manifest_sha256))
    daily_market = tmp_path / "daily.sqlite"
    make_market_transfer(market, daily_market, release=old, catalog=catalog)
    old_payloads = {
        o.key for item in credit.values() for p in item.manifest.partitions for o in p.objects
    }
    store.get_keys.clear()
    with lake_session() as session:
        hydration = hydrate_release(
            session,
            LakeObjectCache(tmp_path / "cache", source),
            store=daily_market,
            release=old,
            bucket=None,
            mode=mode,
        )
    if mode == "daily":
        assert not (set(NAMES) & hydration.rows.keys())
    else:
        assert set(NAMES) <= hydration.rows.keys()
        assert rows(daily_market) == expected
    with publication.prepare_market_lake(
        sqlite_path=daily_market,
        mirror_root=mirror,
        store=store,
        as_of=DAY,
        release_id="without-credit",
    ) as prepared:
        assert set(prepared.release.datasets) == set(active)
        assert ordinary_outputs(prepared.source_snapshot) == with_credit
        assert prepared.price_identity.descriptor["summary"]["closed_unrequested_days"] == 2
        publication.publish_prepared_market_lake(prepared, store=store)
    current = resolve_current_release(
        source, catalog=catalog, policy=release_policy_for_profile("production")
    )
    prepare_market_transfer(
        daily_market, tmp_path / "next.sqlite", release=current, mirror=mirror, bucket=None
    )
    assert rows(tmp_path / "next.sqlite") == ([], [])
    assert rows(daily_market) == (expected if mode == "full" else ([], []))
    assert HEAD_KEY not in store.get_keys
    if mode == "daily":
        assert old_payloads.isdisjoint(store.get_keys)
    else:
        assert old_payloads <= set(store.get_keys)
    assert old_payloads <= store.values.keys()
    assert not store.delete_keys

    # Current research fixes source heads directly; no retired Machine lineage is needed.
    bounded = projection.fixed_input(
        store, owner.fixed(), cal, start=WEEK, end=DAY, evaluated_at=AT
    )
    research = tmp_path / "research.sqlite"
    projection.materialize_saved_input(store, bounded, output=research)
    assert rows(research) == expected


pytestmark = pytest.mark.usefixtures(
    "native_price_publication", "native_master_calendar_publication"
)
