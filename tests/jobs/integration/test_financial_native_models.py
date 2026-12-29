"""Native financial head is fixed once and reaches the ordinary model consumer."""

import json
import sqlite3
from collections import Counter
from contextlib import closing
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import pytest
from tests.helpers.edinet_native import empty_edinet_input
from tests.helpers.lake_release import market_store
from tests.helpers.master_calendar_native import pinned_jp_listing
from tests.helpers.model_generation import materialize_generation
from tests.helpers.price_native import seed_prices
from tests.helpers.r2_store import MemoryR2Store, expect_parallel_reads

import baibai_engine.machine_analysis.generation.inputs as generation
from baibai_engine.data_collection.providers.jquants.contracts import JQuantsPage
from baibai_engine.data_collection.providers.jquants.financial_native import (
    HEAD_KEY as FINANCIAL_HEAD_KEY,
)
from baibai_engine.data_collection.providers.jquants.financial_native import (
    FinancialAttempt,
    FinancialL1,
)
from baibai_engine.machine_analysis.generation.financial_inputs import (
    FINANCIAL_PROJECTION_REVISION,
    read_financial_input,
)
from baibai_engine.machine_analysis.generation.query import read_generation
from baibai_engine.machine_analysis.models.company_financials.metrics.models import (
    DEFAULT_TTM_RULES,
)
from baibai_engine.machine_analysis.models.company_growth.models import InputRelease
from baibai_engine.storage.snapshots.writer import sealed_sqlite_snapshot
from baibai_jobs.integration.financial_native import model_input

DAY = date(2026, 11, 2)
AT = datetime(2026, 11, 3, tzinfo=UTC)


def attempt(identity, *, at=AT, value=1, extra=()):
    body = json.dumps(
        {
            "data": [
                {"Code": "13010", "DiscDate": DAY.isoformat(), "DiscNo": "1", "Sales": value},
                *extra,
            ]
        }
    ).encode()
    return FinancialAttempt(
        identity,
        DAY,
        at,
        (JQuantsPage("financial_summaries", {"date": DAY.isoformat()}, at, body),),
    )


def test_generation_requires_fixed_financial_input_instead_of_the_sqlite_projection(tmp_path):
    market = market_store(
        tmp_path / "market.sqlite",
        daily_bars=(("1301", DAY.isoformat(), 100.0, 1.0),),
        short_sale_reports=(),
    )
    # A valid historical row must not turn an omitted input into a successful generation.
    payload = json.dumps({"Code": "13010", "DiscDate": DAY.isoformat(), "DiscNo": "1", "Sales": 99})
    with closing(sqlite3.connect(market)) as connection, connection:
        connection.execute(
            "INSERT INTO jquants_fin_summaries VALUES (?, ?, ?, ?)",
            ("1301", DAY.isoformat(), "1", payload),
        )
    with (
        sealed_sqlite_snapshot(sqlite_path=market, mirror_root=tmp_path / "mirror") as snapshot,
        pytest.raises(TypeError, match="financial_input"),
    ):
        generation.read_and_generate_models(
            generation_id="missing-financial",
            market_snapshot=snapshot,
            market_release=InputRelease(release_id="market-only", manifest_sha256="a" * 64),
            economic_input=None,
            as_of=DAY,
            evaluation_time=AT,
            ttm_rules=DEFAULT_TTM_RULES,
            tickers=("1301",),
        )


@pytest.mark.parametrize(
    ("value", "expected_sales"), [(1, 1.0), (10**400, None), (-(10**400), None)]
)
def test_native_financial_inputs_generate_all_models_without_old_financial_projection(
    tmp_path, value, expected_sales
):
    store = MemoryR2Store()
    owner = FinancialL1(store, tmp_path / "native")
    owner.initialize()
    owner.commit([attempt("native", value=value)])
    financial = model_input(store, owner.fixed(), as_of=DAY, evaluated_at=AT)
    document = financial.documents[0]
    assert document.sales == expected_sales
    assert document.document_payload is not None
    assert json.loads(document.document_payload)["Sales"] == value
    market = market_store(
        tmp_path / "market.sqlite",
        daily_bars=(("1301", DAY.isoformat(), 100.0, 1.0),),
        short_sale_reports=(),
    )
    # Fail if generation tries to decode the stale projection instead of fixed L1.
    with closing(sqlite3.connect(market)) as connection, connection:
        connection.execute(
            "INSERT INTO jquants_market_calendar VALUES (?, '1')", (DAY.isoformat(),)
        )
        connection.execute(
            "INSERT INTO jquants_fin_summaries VALUES (?, ?, ?, ?)",
            ("1301", DAY.isoformat(), "1", "invalid SQLite projection"),
        )
    with sealed_sqlite_snapshot(sqlite_path=market, mirror_root=tmp_path / "mirror") as snapshot:
        stream = generation.read_and_generate_models(
            generation_id="native-financial",
            market_snapshot=snapshot,
            market_release=InputRelease(release_id="market-only", manifest_sha256="a" * 64),
            economic_input=None,
            as_of=DAY,
            evaluation_time=AT,
            ttm_rules=DEFAULT_TTM_RULES,
            tickers=("1301",),
            financial_input=financial,
            current_master=pinned_jp_listing(as_of=DAY),
        )
        result = materialize_generation(stream)
    assert len({model.model_id for model in result.models}) == 5
    assert result.inputs["financial"] == financial.identity
    growth = result.result("company_growth", "1301").payload["input_release"]
    assert growth["collection_boundary"] == "fixed_source_head"
    assert growth["release_id"] == financial.identity.reference
    assert growth["manifest_sha256"] == financial.identity.sha256


def test_fixed_head_survives_new_acquisition_and_missing_days_are_explicit(tmp_path):
    store = MemoryR2Store()
    owner = FinancialL1(store, tmp_path / "native")
    owner.initialize()
    owner.commit([attempt("a")])
    old = owner.fixed()
    owner.commit([attempt("b", at=AT + timedelta(hours=1), value=2)])
    first = model_input(store, old, as_of=DAY + timedelta(days=1), evaluated_at=AT)
    second = model_input(store, owner.fixed(), as_of=DAY, evaluated_at=AT + timedelta(hours=1))
    assert first.documents[0].sales == 1
    assert second.documents[0].sales == 2
    selected = read_financial_input(
        store, first.identity.descriptor, days=(DAY, DAY + timedelta(days=1))
    )
    assert selected["scopes"][(DAY + timedelta(days=1)).isoformat()] == {}
    assert first.identity.descriptor["summary"]["unavailable_days"] == 1


def test_partial_financial_day_keeps_identified_companies_and_does_not_relabel_old_rows(tmp_path):
    from baibai_jobs.integration.financial_native import rebuild_saved_input

    store = MemoryR2Store()
    owner = FinancialL1(store, tmp_path / "native")
    owner.initialize()
    b = {"Code": "13020", "DiscDate": str(DAY), "DiscNo": "2", "Sales": 90}
    owner.commit([attempt("original", extra=(b,))])
    old = owner.fixed()
    before = model_input(store, old, as_of=DAY, evaluated_at=AT)
    assert [(d.ticker, d.sales) for d in before.documents] == [("1301", 1), ("1302", 90)]

    later = AT + timedelta(hours=1)
    bad = {**b, "DiscNo": None, "Sales": 999}
    corrected = attempt("current", at=later, value=3, extra=(bad,))
    owner.commit([corrected])
    fixed = owner.fixed()
    current = model_input(store, fixed, as_of=DAY, evaluated_at=later)
    assert [(d.ticker, d.disclosure_number, d.sales) for d in current.documents] == [
        ("1301", "1", 3)
    ]
    summary = current.identity.descriptor["summary"]
    assert (summary["partial_days"], summary["normal_empty_days"], summary["unavailable_days"]) == (
        1,
        0,
        0,
    )
    assert summary["unresolved_ranges"] == [{"start": str(DAY), "end": str(DAY)}]
    assert current.identity != before.identity
    (retained,) = fixed.requests(store, days=(DAY,))
    assert retained.request is not None
    assert retained.request.pages == corrected.pages
    assert retained.request.records()[-1] == bad
    rebuilt = rebuild_saved_input(
        store, current.identity, start=DAY, end=DAY, output=tmp_path / "cold"
    )
    assert (rebuilt["rows"], rebuilt["partial"], rebuilt["unavailable"]) == (1, 1, 0)
    assert model_input(store, old, as_of=DAY, evaluated_at=AT).documents == before.documents


def test_same_value_confirmation_after_evaluation_clock_is_not_used(tmp_path):
    store = MemoryR2Store()
    owner = FinancialL1(store, tmp_path / "native")
    owner.initialize()
    owner.commit([attempt("a")])
    owner.commit([attempt("equal", at=AT + timedelta(hours=2))])
    with pytest.raises(ValueError, match="confirmation state is later"):
        model_input(store, owner.fixed(), as_of=DAY, evaluated_at=AT + timedelta(hours=1))


@pytest.mark.parametrize("field", ["confirmed_at", "last_attempt_at", "changed_at"])
def test_an_unzoned_head_clock_is_not_admissible_as_a_retained_instant(tmp_path, field):
    store = MemoryR2Store()
    owner = FinancialL1(store, tmp_path / "native")
    owner.initialize()
    owner.commit([attempt("a")])
    fixed = owner.fixed()
    head = fixed.value()
    head["scopes"][DAY.isoformat()][field] = AT.replace(tzinfo=None).isoformat()
    unzoned = replace(fixed, payload=json.dumps(head).encode())
    with pytest.raises(ValueError, match="timezone"):
        model_input(store, unzoned, as_of=DAY, evaluated_at=AT)


def test_first_native_daily_publishes_models_and_upload_copy_without_financial_dataset(
    tmp_path, monkeypatch
):
    import shutil

    from tests.helpers.lake_policy import narrow_release_policy

    import baibai_jobs.integration.models as job
    import baibai_jobs.publication.snapshot_publication as publication
    from baibai_engine.data_collection.receipts.native_sources.store import initialize_database
    from baibai_engine.machine_analysis.screening.selection_query import read_publication
    from baibai_engine.storage.snapshots.duck import lake_session
    from baibai_engine.storage.snapshots.hydrate import dehydrate_market_store, hydrate_market_store
    from baibai_engine.storage.snapshots.objects import LakeObjectCache
    from baibai_engine.storage.snapshots.reader import (
        LakeReadError,
        resolve_current_release,
        resolve_release,
    )
    from baibai_jobs.publication.datasets import LAKE_DATASETS
    from baibai_jobs.publication.policy import release_policy_for_profile
    from baibai_jobs.publication.snapshot_write_cli import hydrate_release

    monkeypatch.setenv("BAIBAI_FINANCIAL_NATIVE", "false")
    names = (
        "jquants.daily_bars",
        "jquants.fin_summaries",
        "jquants.market_calendar",
    )
    narrow_release_policy(monkeypatch, datasets=names)
    monkeypatch.setattr(publication, "LAKE_DATASETS", {key: LAKE_DATASETS[key] for key in names})
    monkeypatch.setattr(publication, "lake_verified_git_commit", lambda: "a" * 40)
    monkeypatch.setattr(job, "_load_handle", lambda _: object())
    monkeypatch.setattr(job, "verify_held", lambda *_: None)
    store = MemoryR2Store()
    owner = FinancialL1(store, tmp_path / "native")
    owner.initialize()
    raw = attempt(
        "native",
        extra=(
            {"Code": True, "DiscDate": DAY.isoformat(), "DiscNo": "bad-code"},
            {"Code": "13010", "DiscDate": f"{DAY}junk", "DiscNo": "bad-date", "Sales": 99},
        ),
    )
    owner.commit([raw])
    before = owner.fixed()
    market = market_store(
        tmp_path / "market.sqlite",
        daily_bars=(("1301", DAY.isoformat(), 100.0, 1.0),),
        short_sale_reports=(),
    )
    with closing(sqlite3.connect(market)) as connection, connection:
        connection.execute(
            "INSERT INTO jquants_fin_summaries VALUES (?, ?, ?, ?)",
            ("1301", DAY.isoformat(), "old", "{}"),
        )
        connection.execute(
            "INSERT INTO source_coverage VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "jquants_fin_summaries",
                "old",
                DAY.isoformat(),
                DAY.isoformat(),
                AT.isoformat(),
                1,
                "ok",
                None,
            ),
        )
    # The first native publication must be allowed to retire a previously served
    # financial projection, without weakening history guards for the legacy writer.
    from tests.helpers.lake_release import publish_market_fixture

    from baibai_engine.storage.snapshots.keys import (
        current_release_pointer_key,
        release_manifest_key,
    )
    from baibai_engine.storage.snapshots.models import canonical_lake_model_bytes
    from baibai_engine.storage.snapshots.release import LakeReleasePointer
    from baibai_engine.storage.sqlite.source_cache.lake_origin import (
        read_lake_store_origin,
        write_lake_store_origin,
    )

    publish_market_fixture(market, "legacy-financial", created_at=AT)
    for path in (tmp_path / "mirror" / "lake").rglob("*"):
        if path.is_file():
            store.store_object(
                path.relative_to(tmp_path / "mirror").as_posix(),
                path.read_bytes(),
                content_type="application/vnd.apache.parquet"
                if path.suffix == ".parquet"
                else "application/json",
            )
    origin = read_lake_store_origin(market)
    assert origin is not None
    store.store_object(
        current_release_pointer_key(),
        canonical_lake_model_bytes(
            LakeReleasePointer(
                release_id=origin.release_id,
                manifest_key=release_manifest_key(release_id=origin.release_id),
                manifest_sha256=origin.release_manifest_sha256,
            )
        ),
    )
    financial_policy = next(
        item
        for item in release_policy_for_profile("production").datasets
        if item.dataset == "jquants.fin_summaries"
    )
    assert not financial_policy.required
    seed_prices(store, market, tmp_path / "native-price", as_of=DAY)
    from tests.helpers.master_calendar_native import seed_calendar

    seed_calendar(store, market, tmp_path / "calendar-native", as_of=DAY)
    economic = tmp_path / "economic.sqlite"
    initialize_database(economic).close()
    edinet = empty_edinet_input(store, tmp_path)
    store.get_keys.clear()
    store.head_keys.clear()
    result = job.integrate_models(
        store=store,
        edinet_input=edinet,
        market=market,
        economic=economic,
        runs=tmp_path / "runs",
        mirror=tmp_path / "mirror",
        as_of=DAY,
        current_master=pinned_jp_listing(as_of=DAY),
        lease_handle=tmp_path / "lease",
        growth_start=None,
    )
    saved = read_generation(result["generation_id"], path=tmp_path / "runs")
    metadata_reads = Counter(
        key for key in store.get_keys if key.startswith("fixed-inputs/edinet/v1/")
    )
    assert len(metadata_reads) == 3
    assert set(metadata_reads.values()) == {1}
    assert set(metadata_reads).isdisjoint(store.head_keys)
    assert saved.inputs["edinet"] == edinet
    assert store.get_keys.count(FINANCIAL_HEAD_KEY) == 1
    assert saved.inputs["financial"].descriptor["head_sha256"] == before.content_id
    summary = saved.inputs["financial"].descriptor["summary"]
    assert summary["projection_revision"] == FINANCIAL_PROJECTION_REVISION
    assert summary["partial_days"] == 1
    selection = read_publication(path=tmp_path / "runs", selection_id=result["selection_id"])
    assert selection.generation.inputs["financial"] == saved.inputs["financial"]
    assert FinancialL1(store, tmp_path / "cold").fixed().payload == before.payload
    assert next(before.requests(store, days=(DAY,))).request.pages == raw.pages
    with closing(sqlite3.connect(market)) as connection:
        assert connection.execute("SELECT COUNT(*) FROM jquants_fin_summaries").fetchone()[0] == 0
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM source_coverage WHERE source='jquants_fin_summaries'"
            ).fetchone()[0]
            == 0
        )
    # Another workflow reads the published release without a cutover setting.
    from types import SimpleNamespace

    source = SimpleNamespace(read_bytes=store.get_bytes)
    release = resolve_current_release(
        source, catalog=LAKE_DATASETS, policy=release_policy_for_profile("production")
    )
    assert "jquants.fin_summaries" not in release.dataset_names()
    with pytest.raises(LakeReadError, match="does not contain dataset"):
        release.dataset_manifest("jquants.fin_summaries")
    upload = tmp_path / "upload.sqlite"
    shutil.copyfile(market, upload)
    dehydrate_market_store(upload, catalog=LAKE_DATASETS, release=release)
    with lake_session() as session:
        hydrate_market_store(
            session,
            catalog=LAKE_DATASETS,
            release=release,
            cache=LakeObjectCache(root=tmp_path / "mirror", source=source),
            store=upload,
            dataset_names=release.dataset_names(),
        )
    with closing(sqlite3.connect(upload)) as connection:
        assert connection.execute("SELECT close FROM jquants_daily_bars").fetchone()[0] == 100

    # Daily prepare does not refill the retired projection, but the fixed read still can.
    old = resolve_release(source, origin.release_id, manifest_sha256=origin.release_manifest_sha256)
    old_store = market_store(tmp_path / "old.sqlite", daily_bars=(), short_sale_reports=())
    with closing(sqlite3.connect(old_store)) as connection, connection:
        write_lake_store_origin(connection, origin)
    cache = LakeObjectCache(root=tmp_path / "old-cache", source=source)
    legacy_keys = {
        obj.key
        for part in old.dataset_manifest("jquants.fin_summaries").partitions
        for obj in part.objects
    }
    assert len(legacy_keys) == 1
    store.get_keys.clear()
    with lake_session() as session:
        daily = hydrate_release(
            session, cache, store=old_store, release=old, bucket=None, mode="daily"
        )
        assert daily.rows == {"jquants.daily_bars": 1}
        assert legacy_keys.isdisjoint(store.get_keys)
        full = hydrate_release(
            session, cache, store=old_store, release=old, bucket=None, mode="full"
        )
    assert full.rows == {"jquants.daily_bars": 1, "jquants.fin_summaries": 1}
    assert legacy_keys.issubset(store.get_keys)
    with closing(sqlite3.connect(old_store)) as connection:
        legacy = connection.execute("SELECT disclosure_number FROM jquants_fin_summaries")
        assert legacy.fetchone() == ("old",)


def test_retained_later_correction_preserves_growth_retrospective_semantics(tmp_path):
    from baibai_engine.machine_analysis.models.company_growth.generation import (
        generate_company_growth,
    )
    from baibai_engine.machine_analysis.observations.financials.financial_documents import (
        normalize_financial_summary,
    )

    evaluation = datetime(2026, 10, 1, tzinfo=UTC)
    as_of = date(2026, 6, 30)
    store = MemoryR2Store()
    owner = FinancialL1(store, tmp_path / "native")
    owner.initialize()
    originals = []
    attempts = []
    for identity, disclosed, sales in (
        ("original", "2026-05-15", 100),
        ("correction", "2026-09-15", 200),
    ):
        record = {
            "Code": "13010",
            "DiscDate": disclosed,
            "DiscNo": identity,
            "DiscTime": "15:00:00",
            "DocType": "FYFinancialStatements_Consolidated_JP",
            "CurPerType": "FY",
            "CurPerSt": "2025-04-01",
            "CurPerEn": "2026-03-31",
            "CurFYSt": "2025-04-01",
            "CurFYEn": "2026-03-31",
            "Sales": sales,
        }
        originals.append(normalize_financial_summary(record))
        page = JQuantsPage(
            "financial_summaries",
            {"date": disclosed},
            evaluation,
            json.dumps({"data": [record]}).encode(),
        )
        attempts.append(
            FinancialAttempt(identity, date.fromisoformat(disclosed), evaluation, (page,))
        )
    owner.commit(attempts)
    native = model_input(store, owner.fixed(), as_of=as_of, evaluated_at=evaluation)

    def growth(documents):
        return generate_company_growth(
            documents,
            ticker="1301",
            sector=None,
            as_of=as_of,
            input_release=InputRelease(release_id="fixed", manifest_sha256="a" * 64),
        )

    legacy = growth(originals)
    result = growth(native.documents)
    assert result.periods == legacy.periods
    assert result.periods[0].observations[0].metrics["sales"].value == 200
    assert result.calculation_method == "company_growth_retrospective_v26"
    assert result.read_semantics == "retained_latest_in_fixed_release_not_point_in_time"


def test_native_input_summary_bounds_unresolved_ranges_and_separates_confirmed_changed(tmp_path):
    store = MemoryR2Store()
    owner = FinancialL1(store, tmp_path / "native")
    owner.initialize()
    owner.commit([attempt("a")])
    owner.commit([attempt("equal", at=AT + timedelta(hours=1))])
    observed = model_input(
        store, owner.fixed(), as_of=DAY + timedelta(days=30), evaluated_at=AT + timedelta(hours=1)
    )
    summary = observed.identity.descriptor["summary"]
    assert summary["adopted_requests"] == 1
    assert summary["unavailable_days"] == 30
    assert summary["unresolved_ranges"] == [
        {
            "start": (DAY + timedelta(days=1)).isoformat(),
            "end": (DAY + timedelta(days=30)).isoformat(),
        }
    ]
    assert summary["latest_changed_at"] == AT.isoformat()
    assert summary["latest_confirmed_at"] == (AT + timedelta(hours=1)).isoformat()
    assert len(json.dumps(summary)) < 1500


def test_native_input_summary_limits_disjoint_gaps_without_hiding_their_count(tmp_path):
    store = MemoryR2Store()
    owner = FinancialL1(store, tmp_path / "native")
    owner.initialize()
    start = DAY - timedelta(days=50)
    days = tuple(start + timedelta(days=offset) for offset in range(0, 51, 2))
    owner.commit(
        [
            FinancialAttempt(
                f"empty-{day}",
                day,
                AT,
                (
                    JQuantsPage(
                        "financial_summaries", {"date": day.isoformat()}, AT, b'{"data":[]}'
                    ),
                ),
            )
            for day in days
        ]
    )
    observed = model_input(store, owner.fixed(), as_of=DAY, evaluated_at=AT)
    summary = observed.identity.descriptor["summary"]
    assert summary["normal_empty_days"] == 26
    assert summary["unavailable_days"] == 25
    assert len(summary["unresolved_ranges"]) == 12
    assert summary["additional_unresolved_ranges"] == 13
    assert summary["unresolved_ranges"][0] == {
        "start": (start + timedelta(days=1)).isoformat(),
        "end": (start + timedelta(days=1)).isoformat(),
    }
    assert len(json.dumps(summary)) < 1800


@pytest.mark.parametrize(("first_hour", "last_hour"), [(2, 0), (0, 2), (0, 0)])
def test_native_page_clock_guard_preserves_receipts_and_model_payload(
    tmp_path, first_hour, last_hour
):
    from baibai_engine.machine_analysis.observations.financials.financial_documents import (
        normalize_financial_summary,
    )

    store = MemoryR2Store()
    owner = FinancialL1(store, tmp_path / "native")
    owner.initialize()
    record = {"Code": "13010", "DiscDate": DAY.isoformat(), "DiscNo": "1", "Sales": 999}
    first_at, last_at = (AT + timedelta(hours=hour) for hour in (first_hour, last_hour))
    pages = (
        JQuantsPage(
            "financial_summaries",
            {"date": DAY.isoformat()},
            first_at,
            json.dumps({"data": [record], "pagination_key": "next"}).encode(),
        ),
        JQuantsPage(
            "financial_summaries",
            {"date": DAY.isoformat(), "pagination_key": "next"},
            last_at,
            b'{"data":[]}',
        ),
    )
    original = FinancialAttempt("paged", DAY, AT, pages)
    assert owner.commit([original])["changed"] == ["paged"]
    fixed = owner.fixed()
    source_objects = {key: value.body for key, value in store.values.items()}
    scope = fixed.value()["scopes"][DAY.isoformat()]
    assert original.order_time == last_at
    assert all(
        scope[field] == last_at.isoformat()
        for field in ("confirmed_at", "last_attempt_at", "changed_at")
    )
    retained = next(fixed.requests(store, days=(DAY,)))
    assert retained.request is not None
    assert retained.request.pages == pages
    assert retained.request.received_at == last_at
    assert retained.last_received_at == max(first_at, last_at)

    evaluated_at = AT + timedelta(hours=1)
    if max(first_at, last_at) > evaluated_at:
        with pytest.raises(ValueError, match="later than the evaluation clock"):
            model_input(store, fixed, as_of=DAY, evaluated_at=evaluated_at)
    else:
        within_clock = model_input(store, fixed, as_of=DAY, evaluated_at=evaluated_at)
        assert within_clock.documents == (normalize_financial_summary(record),)

    observed = model_input(store, fixed, as_of=DAY, evaluated_at=max(first_at, last_at))
    assert observed.documents == (normalize_financial_summary(record),)
    assert owner.fixed().payload == fixed.payload
    assert all(store.values[key].body == body for key, body in source_objects.items())


@pytest.mark.parametrize("with_page", [False, True])
def test_native_page_clock_guard_keeps_failed_requests_incomplete(tmp_path, with_page):
    store = MemoryR2Store()
    owner = FinancialL1(store, tmp_path / "native")
    owner.initialize()
    pages = (
        (
            JQuantsPage(
                "financial_summaries",
                {"date": DAY.isoformat()},
                AT,
                b'{"data":[],"pagination_key":"next"}',
            ),
        )
        if with_page
        else ()
    )
    original = FinancialAttempt("incomplete", DAY, AT, pages, "interrupted")
    assert owner.commit([original])["failed"] == ["incomplete"]
    retained = next(owner.fixed().requests(store, days=(DAY,)))
    assert retained.request is None
    assert retained.last_received_at == AT
    observed = model_input(store, owner.fixed(), as_of=DAY, evaluated_at=AT)
    assert observed.documents == ()
    summary = observed.identity.descriptor["summary"]
    assert summary["unavailable_days"] == 1
    assert summary["incomplete_days"] == 1
    assert summary["failed_days"] == 1


def test_financial_hot_and_cold_reuse_only_bounded_verified_adopted_pages(tmp_path, monkeypatch):
    """Use one decoded chain only when that receipt's normal selection is proven."""
    import pyarrow.parquet as pq

    from baibai_engine.data_collection.providers.jquants import contracts
    from baibai_jobs.integration.financial_native import rebuild, rebuild_saved_input

    store = MemoryR2Store()
    owner = FinancialL1(store, tmp_path / "reused-native")
    owner.initialize()
    days = tuple(DAY + timedelta(days=i) for i in range(6))

    def row(day, number, value):
        return {
            "Code": "13010",
            "DiscDate": day.isoformat(),
            "DiscNo": number,
            "Sales": value,
        }

    def page(day, data, *, next_key=None, key=None, large=False, received=AT):
        query = {"date": day.isoformat()}
        if key:
            query["pagination_key"] = key
        body = {"data": data}
        if next_key:
            body["pagination_key"] = next_key
        if large:
            body["extra"] = "x" * (4 * 1024**2)
        return JQuantsPage("financial_summaries", query, received, json.dumps(body).encode())

    def receipt(identity, i, pages, *, at=AT, failure=None):
        return FinancialAttempt(identity, days[i], at, tuple(pages), failure)

    owner.commit(
        [
            receipt(
                "paged",
                0,
                (
                    page(days[0], [row(days[0], "one", 1)], next_key="next"),
                    page(days[0], [row(days[0], "two", 2)], key="next"),
                ),
            ),
            receipt("empty", 1, (page(days[1], []),)),
            receipt("large", 2, (page(days[2], [row(days[2], "large", 3)], large=True),)),
            receipt("before-failure", 3, (page(days[3], [row(days[3], "old", 4)]),)),
            receipt("before-held", 4, (page(days[4], [row(days[4], "held", 5)]),)),
        ]
    )
    later = AT + timedelta(minutes=1)
    owner.commit(
        [
            receipt(
                "incomplete",
                3,
                (page(days[3], [row(days[3], "later", 99)], next_key="missing", received=later),),
                at=later,
                failure="interrupted",
            ),
            receipt("same-clock", 4, (page(days[4], [row(days[4], "held", 99)]),)),
        ]
    )
    fixed = owner.fixed()
    scope = fixed.value()["scopes"]
    assert scope[days[3].isoformat()]["failure"] == "incomplete"
    assert scope[days[4].isoformat()]["held"] == "same-clock"
    original = {key: value.body for key, value in store.values.items()}
    calls = Counter()
    envelope = contracts.page_envelope

    def counted(value):
        calls[value.query["date"]] += 1
        return envelope(value)

    monkeypatch.setattr(contracts, "page_envelope", counted)
    result = model_input(store, fixed, as_of=days[-1], evaluated_at=later)
    assert [calls[day.isoformat()] for day in days] == [2, 1, 2, 3, 2, 0]
    assert sorted(document.sales for document in result.documents) == [1, 2, 3, 4, 5]
    summary = result.identity.descriptor["summary"]
    assert summary["normal_empty_days"] == 1
    assert summary["failed_days"] == summary["held_days"] == summary["unavailable_days"] == 1
    assert summary["incomplete_days"] == 2

    outputs = []
    for path, run in (
        (
            tmp_path / "raw-rebuild",
            lambda output: rebuild(store, fixed, start=days[0], end=days[-1], output=output),
        ),
        (
            tmp_path / "saved-rebuild",
            lambda output: rebuild_saved_input(
                store, result.identity, start=days[0], end=days[-1], output=output
            ),
        ),
    ):
        calls.clear()
        report = run(path)
        assert [calls[day.isoformat()] for day in days] == [2, 1, 2, 3, 2, 0]
        outputs.append(
            (
                report,
                pq.read_table(path / "financial_summaries.parquet").to_pylist(),
                pq.read_table(path / "financial_receipt_status.parquet").to_pylist(),
            )
        )
    assert outputs[0] == outputs[1]
    assert {
        (item["ticker"], item["disclosed_at"], item["disclosure_number"], item["document_payload"])
        for item in outputs[0][1]
    } == {
        (doc.ticker, doc.disclosed_at.isoformat(), doc.disclosure_number, doc.document_payload)
        for doc in result.documents
    }
    assert all(store.values[key].body == body for key, body in original.items())


def _separate_financial_packs(tmp_path):
    from baibai_engine.data_collection.providers.jquants.financial_native import PREFIX

    store = MemoryR2Store()
    owner = FinancialL1(store, tmp_path / "native")
    owner.initialize()
    stamp = AT + timedelta(days=8)

    def day_attempt(index, name, *, value=1, at=stamp):
        day = DAY + timedelta(days=index)
        rows = (
            []
            if value is None
            else [{"Code": "13010", "DiscDate": str(day), "DiscNo": name, "Sales": value}]
        )
        body = json.dumps({"data": rows}).encode()
        return FinancialAttempt(
            name,
            day,
            at,
            (JQuantsPage("financial_summaries", {"date": str(day)}, at, body),),
        )

    owner.commit([day_attempt(0, "first"), day_attempt(1, "empty", value=None)])
    owner.commit([day_attempt(2, "third")])
    owner.commit([day_attempt(4, "fifth", value="不明")])
    owner.commit([day_attempt(5, "sixth")])
    owner.commit([day_attempt(6, "seventh")])
    # A later failed retry still needs its exact failure pack. A held same-clock
    # conflict retains its reason but its body is not read by the projection.
    owner.commit([FinancialAttempt("failed", DAY, stamp + timedelta(hours=1), (), "failed")])
    owner.commit([day_attempt(4, "held", value=999)])
    fixed = owner.fixed()
    receipts = fixed.value()["receipts"]
    expected = [
        PREFIX + "packs/" + receipts[key]["pack"] + ".json.gz"
        for key in ("first", "failed", "third", "fifth", "sixth", "seventh")
    ]
    assert len(set(expected)) == 6
    assert receipts["empty"]["pack"] == receipts["first"]["pack"]
    assert PREFIX + "packs/" + receipts["held"]["pack"] + ".json.gz" not in expected
    return store, fixed, DAY + timedelta(days=6), stamp + timedelta(hours=2), expected


def test_financial_model_prefetch_reuses_exact_pack_membership_and_order(tmp_path, monkeypatch):
    import hashlib

    import baibai_jobs.integration.financial_native as job
    from baibai_engine.data_collection.providers.jquants.full_day_native import MAX_PACK_BYTES

    store, fixed, end, evaluated, expected = _separate_financial_packs(tmp_path)
    # The serial branch uses the unchanged native decoder and fixed descriptor.
    baseline = model_input(store, fixed, as_of=end, evaluated_at=evaluated)
    assert baseline.identity.descriptor["summary"]["failed_days"] == 1
    assert baseline.identity.descriptor["summary"]["held_days"] == 1
    assert baseline.identity.descriptor["summary"]["unavailable_days"] == 1
    assert baseline.identity.descriptor["summary"]["normal_empty_days"] == 1
    store.get_keys.clear()
    store.put_keys.clear()
    raw = {key: hashlib.sha256(value.body).hexdigest() for key, value in store.values.items()}
    calls = []
    get = store.get_bytes_with_metadata

    def bounded(key, *, sha256, max_bytes):
        assert key.endswith(sha256 + ".json.gz")
        assert max_bytes == MAX_PACK_BYTES + 128 * 1024
        calls.append(key)
        result = get(key)
        assert result is not None
        return result[0]

    # The test store opts into the same bounded-read path as the production normal adapter.
    monkeypatch.setattr(job, "Boto3R2Store", MemoryR2Store)
    monkeypatch.setattr(store, "allows_read_ahead", True, raising=False)
    monkeypatch.setattr(store, "get_verified_bytes", bounded, raising=False)
    with expect_parallel_reads(store, "get_verified_bytes", max_workers=2):
        current = model_input(store, fixed, as_of=end, evaluated_at=evaluated)
    assert Counter(calls) == Counter(expected)
    assert current.identity.model_dump_json() == baseline.identity.model_dump_json()
    assert current.documents == baseline.documents
    assert store.put_keys == []
    assert {
        key: hashlib.sha256(value.body).hexdigest() for key, value in store.values.items()
    } == raw


@pytest.mark.parametrize("failure_index", [0, 1])
@pytest.mark.parametrize("fault", ["missing", "corrupt", "refused"])
def test_financial_prefetch_failure_does_not_retain_descriptor(
    tmp_path, monkeypatch, failure_index, fault
):
    import baibai_jobs.integration.financial_native as job
    from baibai_engine.storage.objects.r2 import LakePublishError, R2Error

    store, fixed, end, evaluated, expected = _separate_financial_packs(tmp_path)
    store.put_keys.clear()
    calls = []
    get = store.get_bytes_with_metadata
    original = {key: value.body for key, value in store.values.items()}

    def bounded(key, *, sha256, max_bytes):
        calls.append(key)
        if key == expected[failure_index]:
            if fault == "missing":
                return None
            if fault == "corrupt":
                return b"bad"
            raise R2Error("refused")
        return get(key)[0]

    monkeypatch.setattr(job, "Boto3R2Store", MemoryR2Store)
    monkeypatch.setattr(store, "allows_read_ahead", True, raising=False)
    monkeypatch.setattr(store, "get_verified_bytes", bounded, raising=False)
    error = R2Error if fault == "refused" else LakePublishError
    with pytest.raises(error):
        model_input(store, fixed, as_of=end, evaluated_at=evaluated)
    assert expected[failure_index] in calls
    assert set(calls) <= set(expected[: failure_index + 2])
    assert len(calls) == len(set(calls))
    assert not store.put_keys
    assert {key: value.body for key, value in store.values.items()} == original


@pytest.mark.parametrize("strict", [True, False])
def test_financial_ordered_store_does_not_admit_a_second_pack(tmp_path, monkeypatch, strict):
    from contextlib import nullcontext
    from types import SimpleNamespace

    from botocore.exceptions import ClientError

    from baibai_engine.storage.objects.r2 import Boto3R2Store, R2Error, R2OperationStopped

    _, fixed, end, evaluated, expected = _separate_financial_packs(tmp_path)
    store = Boto3R2Store(
        bucket="fixture",
        env={
            "R2_ACCOUNT_ID": "a" * 32,
            "R2_ACCESS_KEY_ID": "fake",
            "R2_SECRET_ACCESS_KEY": "fake",
            **({"R2_STOP_ON_REJECTION": "1"} if strict else {}),
        },
    )
    calls = []
    status = 403 if strict else 429

    def reject(**kwargs):
        calls.append(kwargs["Key"])
        raise ClientError(
            {"Error": {"Code": str(status)}, "ResponseMetadata": {"HTTPStatusCode": status}},
            "GetObject",
        )

    monkeypatch.setattr(store, "_client", lambda *_, **__: SimpleNamespace(get_object=reject))
    serial = nullcontext() if strict else store.serial_requests(min_interval_seconds=0.1)
    with pytest.raises(R2OperationStopped if strict else R2Error), serial:
        model_input(store, fixed, as_of=end, evaluated_at=evaluated)
    assert calls == [expected[0]]
