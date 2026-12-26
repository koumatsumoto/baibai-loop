"""Native prices reach normal generation and remain independently rebuildable."""

import json
import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pyarrow.parquet as pq
import pytest
from tests.helpers.edinet_native import empty_edinet_input
from tests.helpers.financial_native import fixed_empty_financial_input, seed_empty_financial
from tests.helpers.lake_policy import narrow_release_policy
from tests.helpers.lake_release import market_store
from tests.helpers.master_calendar_native import pinned_jp_listing
from tests.helpers.r2_store import MemoryR2Store

from baibai_engine.data_collection.providers.jquants.contracts import JQuantsPage
from baibai_engine.data_collection.providers.jquants.price_native import (
    HEAD_KEY,
    PriceAttempt,
    PriceL1,
)
from baibai_engine.machine_analysis.generation.price_inputs import read_price_input
from baibai_engine.machine_analysis.generation.query import read_generation
from baibai_engine.storage.snapshots.objects import LakeObjectCache, LocalMirrorSource
from baibai_engine.storage.snapshots.reader import materialize_partitions
from baibai_engine.storage.snapshots.writer import sealed_sqlite_snapshot
from baibai_jobs.integration.price_native import model_input, rebuild_saved_input
from baibai_jobs.publication.datasets import LAKE_DATASETS
from baibai_jobs.publication.l1_price_export import export_prices_from_native_input

DAY = date(2026, 10, 31)
AT = datetime(2026, 11, 3, tzinfo=UTC)


def attempt(identity, *, day=DAY, at=AT, value=100, partial=False):
    body = json.dumps(
        {
            "data": []
            if value is None
            else [{"Code": "13010", "Date": day.isoformat(), "C": value}],
            **({"pagination_key": "next"} if partial else {}),
        }
    ).encode()
    return PriceAttempt(
        identity, day, at, (JQuantsPage("daily_bars", {"date": day.isoformat()}, at, body),)
    )


def test_saved_price_input_retains_failures_missing_and_empty_across_months(tmp_path):
    store = MemoryR2Store()
    owner = PriceL1(store, tmp_path / "native")
    owner.initialize()
    owner.commit([attempt("first"), attempt("empty", day=DAY + timedelta(days=1), value=None)])
    owner.commit([attempt("partial", at=AT + timedelta(hours=1), partial=True)])
    market = market_store(
        tmp_path / "market.sqlite", daily_bars=(("9999", DAY.isoformat(), 999, 1),)
    )
    fixed = owner.fixed()
    end = DAY + timedelta(days=2)
    saved = model_input(
        store, fixed, as_of=end, evaluated_at=AT + timedelta(hours=1), market=market
    )
    with closing(sqlite3.connect(market)) as connection:
        assert connection.execute("SELECT ticker,close FROM jquants_daily_bars").fetchall() == [
            ("1301", 100)
        ]
        assert dict(
            connection.execute(
                "SELECT coverage_start,status FROM source_coverage WHERE source='jquants_daily_bars'"
            )
        ) == {
            DAY.isoformat(): "partial",
            (DAY + timedelta(days=1)).isoformat(): "ok",
            end.isoformat(): "unavailable",
        }
    summary = saved.descriptor["summary"]
    assert summary["failed_days"] == 1
    assert summary["normal_empty_days"] == 1
    assert summary["unavailable_days"] == 1
    assert summary["coverage_status"] == "partial"
    owner.commit([attempt("withdrawn", at=AT + timedelta(hours=2), value=None)])
    del store.values[HEAD_KEY]
    market.unlink()
    store.get_keys.clear()
    counts = rebuild_saved_input(store, saved, start=DAY, end=end, output=tmp_path / "rebuilt")
    assert HEAD_KEY not in store.get_keys
    assert counts["rows"] == 1
    assert counts["failed"] == counts["unavailable"] == 1
    assert pq.read_table(tmp_path / "rebuilt/daily_bars.parquet").to_pylist()[0]["close"] == 100
    selected = read_price_input(store, saved.descriptor, days=(DAY,))
    assert selected["scopes"][DAY.isoformat()]["failure"]
    with pytest.raises(ValueError, match="outside"):
        rebuild_saved_input(
            store, saved, start=DAY - timedelta(days=1), end=end, output=tmp_path / "outside"
        )


def test_new_empty_response_withdraws_all_old_rows(tmp_path):
    store = MemoryR2Store()
    owner = PriceL1(store, tmp_path / "native")
    owner.initialize()
    owner.commit([attempt("first")])
    owner.commit([attempt("withdrawn", at=AT + timedelta(hours=1), value=None)])
    market = market_store(
        tmp_path / "market.sqlite", daily_bars=(("1301", DAY.isoformat(), 100, 1),)
    )
    saved = model_input(
        store, owner.fixed(), as_of=DAY, evaluated_at=AT + timedelta(hours=1), market=market
    )
    with closing(sqlite3.connect(market)) as connection:
        assert connection.execute("SELECT COUNT(*) FROM jquants_daily_bars").fetchone()[0] == 0
    assert saved.descriptor["summary"]["normal_empty_days"] == 1
    assert saved.descriptor["summary"]["coverage_status"] == "complete"
    assert (
        rebuild_saved_input(store, saved, start=DAY, end=DAY, output=tmp_path / "rebuilt")["rows"]
        == 0
    )


@pytest.mark.parametrize(
    "invalid",
    [
        pytest.param({"C": 0.0}, id="zero-close"),
        pytest.param({"C": 110.0, "AdjFactor": None, "ExRT": "1"}, id="one-missing-action-factor"),
        pytest.param({"C": -100.0}, id="negative-close"),
        pytest.param({"Code": True}, id="boolean-code"),
        pytest.param({"Date": "2026-11-02junk"}, id="junk-date"),
    ],
)
def test_invalid_native_prices_do_not_enter_market_model_populations(tmp_path, invalid):
    from tests.helpers.model_generation import materialize_generation

    from baibai_engine.machine_analysis.generation.inputs import read_and_generate_models
    from baibai_engine.machine_analysis.models.company_financials.metrics.models import (
        DEFAULT_TTM_RULES,
    )
    from baibai_engine.machine_analysis.models.company_growth.models import InputRelease

    as_of = date(2026, 11, 2)
    days = tuple(as_of - timedelta(days=28 - index) for index in range(29))
    store = MemoryR2Store()
    owner = PriceL1(store, tmp_path / "native")
    owner.initialize()
    attempts = []
    for day in days:
        records = (
            [
                {
                    "Code": ticker + "0",
                    "Date": day.isoformat(),
                    **dict.fromkeys(
                        ("O", "H", "L", "C"),
                        invalid.get("C", 110)
                        if ticker == "1301" and day == as_of
                        else 110
                        if day == as_of
                        else 100,
                    ),
                    "Vo": 100,
                    "Va": 10000,
                    "AdjFactor": 1,
                    **(invalid if ticker == "1301" and day == as_of else {}),
                }
                for ticker in ("1301", "1302", "1321")
            ]
            if day.weekday() < 5
            else []
        )
        page = JQuantsPage(
            "daily_bars", {"date": day.isoformat()}, AT, json.dumps({"data": records}).encode()
        )
        attempts.append(PriceAttempt("synthetic-" + day.isoformat(), day, AT, (page,)))
    owner.commit(attempts)
    market = market_store(tmp_path / "market.sqlite")
    with closing(sqlite3.connect(market)) as connection, connection:
        connection.executemany(
            "INSERT INTO jquants_market_calendar VALUES (?,?)",
            [(day.isoformat(), "1" if day.weekday() < 5 else "0") for day in days],
        )
    saved = model_input(store, owner.fixed(), as_of=as_of, evaluated_at=AT, market=market)
    assert saved.descriptor["summary"]["coverage_status"] == (
        "complete" if "C" in invalid else "partial"
    )
    with closing(sqlite3.connect(market)) as connection:
        assert (
            connection.execute("SELECT 1 FROM jquants_daily_bars WHERE ticker='TRUE'").fetchone()
            is None
        )
        assert connection.execute(
            "SELECT close FROM jquants_daily_bars WHERE ticker='1301' AND traded_at=?",
            (as_of.isoformat(),),
        ).fetchone() == ((invalid["C"],) if "C" in invalid else None)
    with sealed_sqlite_snapshot(sqlite_path=market, mirror_root=tmp_path / "mirror") as snapshot:
        generation = materialize_generation(
            read_and_generate_models(
                generation_id="invalid-native-price",
                financial_input=fixed_empty_financial_input(tmp_path / "financial-native", as_of),
                market_snapshot=snapshot,
                market_release=InputRelease(release_id="synthetic", manifest_sha256="a" * 64),
                economic_input=None,
                as_of=as_of,
                evaluation_time=AT,
                ttm_rules=DEFAULT_TTM_RULES,
                tickers=("1301", "1302"),
                price_identity=saved,
                current_master=pinned_jp_listing(as_of=as_of, tickers=("1301", "1302")),
            )
        )
    broken = generation.result("market_context", "1301").payload
    if "ExRT" in invalid:
        assert broken["price"]["resolved_date"] == as_of.isoformat()
        assert broken["price"]["close"] == 110.0
        path = generation.result("technical_analysis", "1301").payload["price_path"]
        assert path["current_price"] == 110.0
        assert path["observations"]["R20"]["coverage"]["complete"] is False
    elif "C" in invalid:
        assert broken["price"]["resolved_date"] == as_of.isoformat()
        assert broken["price"]["close"] is None
    else:
        # The historical quote keeps its real date; it cannot fill the current session.
        assert broken["price"]["resolved_date"] == (as_of - timedelta(days=3)).isoformat()
        price_path = generation.result("technical_analysis", "1301").payload["price_path"]
        assert price_path["expected_price_date"] == as_of.isoformat()
        assert price_path["current_price"] is None
        assert price_path["current_row_state"] == "absent"
    assert broken["price"]["return_20d"] is None
    assert broken["relative"]["relative_20d"] is None
    good = generation.result("market_context", "1302").payload
    assert good["price"]["return_20d"] == pytest.approx(0.1)
    assert good["relative"]["sector"] is None  # The invalid peer is not a -100% observation.
    shared = generation.result("market_context", "market").payload["market"]
    assert shared["points"][-1]["breadth_sample_size"] == 1
    assert shared["sectors"][0]["observation_date"] == as_of.isoformat()
    assert shared["sectors"][0]["ticker_count"] == 1
    assert shared["sectors"][0]["median_return_20d"] == pytest.approx(0.1)


@pytest.mark.parametrize(
    "bad_fields",
    [
        {},
        {"C": "invalid"},
        {"C": []},
        pytest.param({"Code": True, "C": 100}, id="boolean-code"),
        pytest.param({"Date": DAY.isoformat() + "junk", "C": 100}, id="junk-date"),
    ],
)
def test_saved_price_rebuild_keeps_rejections_nulls_and_partial_rows_on_retry(tmp_path, bad_fields):
    from baibai_engine.machine_analysis.observations.prices.price_observation import (
        classify_price_day,
    )

    fields = ("O", "H", "L", "C", "Vo", "Va")
    records = [
        {
            "Code": "13010",
            "Date": DAY.isoformat() + "T00:00:00",
            **dict(zip(fields, (100, 100, 100, 100, 0, 0), strict=True)),
        },
        {"Code": "13020", "Date": DAY.isoformat(), **bad_fields},
        {"Code": "13030", "Date": DAY.isoformat(), **dict.fromkeys(fields)},
        {"Code": "13040", "Date": DAY.isoformat(), "C": 100},
        {"Code": "13011", "Date": DAY.isoformat(), "C": 200},
    ]
    store = MemoryR2Store()
    owner = PriceL1(store, tmp_path / "native")
    owner.initialize()
    page = JQuantsPage(
        "daily_bars", {"date": DAY.isoformat()}, AT, json.dumps({"data": records}).encode()
    )
    owner.commit([PriceAttempt("fixed", DAY, AT, (page,))])
    (retained,) = owner.fixed().requests(store, days=(DAY,))
    assert retained.request is not None
    assert retained.request.pages[0].body == page.body
    market = market_store(tmp_path / "market.sqlite")
    saved = model_input(store, owner.fixed(), as_of=DAY, evaluated_at=AT, market=market)
    assert saved.descriptor["summary"]["partial_days"] == 1
    assert saved.descriptor["summary"]["normal_empty_days"] == 0
    assert saved.descriptor["summary"]["coverage_status"] == "partial"
    with closing(sqlite3.connect(market)) as connection:
        warm = connection.execute("SELECT * FROM jquants_daily_bars ORDER BY ticker").fetchall()
        assert connection.execute(
            "SELECT status FROM source_coverage WHERE source='jquants_daily_bars'"
        ).fetchone() == ("partial",)
    assert [(row[0], classify_price_day(row[2:8])) for row in warm] == [
        ("1301", "invalid"),
        ("1303", "no_trade"),
        ("1304", "mixed"),
    ]
    owner.commit([attempt("later-correction", at=AT + timedelta(hours=1), value=999)])
    del store.values[HEAD_KEY]
    market.unlink()
    store.get_keys.clear()
    for name in ("cold", "retry"):
        output = tmp_path / name
        result = rebuild_saved_input(store, saved, start=DAY, end=DAY, output=output)
        assert result["rows"] == 3
        assert result["partial"] == 1
        cold = pq.read_table(output / "daily_bars.parquet").to_pylist()
        assert [tuple(row.values()) for row in cold] == warm
        status = pq.read_table(output / "price_receipt_status.parquet").to_pylist()[0]
        assert status["projection_status"] == "partial"
        assert status["rejected_count"] == 1
        assert status["excluded_count"] == 1
    assert HEAD_KEY not in store.get_keys


def test_native_publication_is_derived_from_saved_selection_not_latest_or_source_pages(tmp_path):
    import duckdb

    store = MemoryR2Store()
    owner = PriceL1(store, tmp_path / "native")
    owner.initialize()
    owner.commit([attempt("first"), attempt("next-month", day=DAY + timedelta(days=1), value=110)])
    market = market_store(tmp_path / "market.sqlite")
    saved = model_input(
        store, owner.fixed(), as_of=DAY + timedelta(days=1), evaluated_at=AT, market=market
    )
    with sealed_sqlite_snapshot(sqlite_path=market, mirror_root=tmp_path / "seal") as snapshot:
        del store.values[HEAD_KEY]
        # Later changes to the live execution copy do not enter the already fixed seal.
        with closing(sqlite3.connect(market)) as connection, connection:
            connection.execute("UPDATE jquants_daily_bars SET close=999")
        store.get_keys.clear()
        exported = export_prices_from_native_input(
            source_snapshot=snapshot,
            saved=saved,
            mirror_root=tmp_path / "mirror",
            producer_git_commit="a" * 40,
            created_at=AT,
        )
        assert store.get_keys == []
    assert exported.manifest.coverage_status == "complete"
    assert len(exported.manifest.partitions) == 2
    for partition in exported.manifest.partitions:
        assert len(partition.sources) == 1
        source = partition.sources[0]
        assert source.kind == "native_l1"
        assert source.sha256 == saved.descriptor["selection_sha256"]
        assert source.key in store.values
    paths = materialize_partitions(
        LakeObjectCache(root=tmp_path / "mirror", source=LocalMirrorSource(tmp_path / "mirror")),
        dataset=LAKE_DATASETS["jquants.daily_bars"],
        partitions=exported.manifest.partitions,
    )
    with duckdb.connect(":memory:") as connection:
        assert connection.execute(
            "SELECT close FROM read_parquet(?) ORDER BY traded_at", [[str(p) for p in paths]]
        ).fetchall() == [(100,), (110,)]


def test_future_confirmation_rejected_before_old_execution_rows_change(tmp_path):
    store = MemoryR2Store()
    owner = PriceL1(store, tmp_path / "native")
    owner.initialize()
    owner.commit([attempt("first")])
    owner.commit([attempt("confirmed", at=AT + timedelta(hours=1))])
    market = market_store(
        tmp_path / "market.sqlite", daily_bars=(("1301", DAY.isoformat(), 999, 1),)
    )
    with pytest.raises(ValueError, match="confirmation state is later"):
        model_input(store, owner.fixed(), as_of=DAY, evaluated_at=AT, market=market)
    with closing(sqlite3.connect(market)) as connection:
        assert connection.execute("SELECT close FROM jquants_daily_bars").fetchone()[0] == 999


def test_ordinary_integration_fixes_head_once_and_models_use_native_prices(tmp_path, monkeypatch):
    import baibai_jobs.integration.models as job
    import baibai_jobs.publication.snapshot_publication as publication
    from baibai_engine.data_collection.receipts.native_sources.store import initialize_database
    from baibai_engine.storage.snapshots.reader import resolve_current_release
    from baibai_jobs.publication.policy import release_policy_for_profile

    names = ("jquants.daily_bars", "jquants.market_calendar")
    narrow_release_policy(monkeypatch, datasets=names)
    monkeypatch.setattr(publication, "LAKE_DATASETS", {name: LAKE_DATASETS[name] for name in names})
    monkeypatch.setattr(job, "_load_handle", lambda path: None)
    monkeypatch.setattr(job, "verify_held", lambda *args: None)
    monkeypatch.setattr(publication, "lake_verified_git_commit", lambda: "a" * 40)
    store = MemoryR2Store()
    owner = PriceL1(store, tmp_path / "native")
    owner.initialize()
    owner.commit([attempt("native")])
    fixed = owner.fixed()
    market = market_store(
        tmp_path / "market.sqlite",
        daily_bars=(("1301", DAY.isoformat(), 999, 1),),
        short_sale_reports=(),
    )
    from tests.helpers.master_calendar_native import seed_calendar

    seed_calendar(store, market, tmp_path / "calendar-native", as_of=DAY)
    economic = tmp_path / "economic.sqlite"
    initialize_database(economic).close()
    import baibai_engine.machine_analysis.generation.inputs as generation

    original_reader = generation.iter_price_bar_batches
    consumed_prices = []

    def read_prices(*args, **kwargs):
        for subjects, prices in original_reader(*args, **kwargs):
            consumed_prices.append((subjects, [bar.price for bar in prices["1301"]]))
            yield subjects, prices

    monkeypatch.setattr(generation, "iter_price_bar_batches", read_prices)
    store.get_keys.clear()
    seed_empty_financial(store, tmp_path / "financial-native", DAY)
    result = job.integrate_models(
        store=store,
        edinet_input=empty_edinet_input(store, tmp_path),
        market=market,
        economic=economic,
        runs=tmp_path / "runs",
        mirror=tmp_path / "mirror",
        as_of=DAY,
        current_master=pinned_jp_listing(as_of=DAY),
        lease_handle=tmp_path / "lease",
        growth_start=None,
    )
    assert consumed_prices == [(("1301", "1306", "1321"), [100]), (("1301",), [100])]
    assert store.get_keys.count(HEAD_KEY) == 1
    pack_reads = [key for key in store.get_keys if "/daily-bars/v1/packs/" in key]
    assert len(pack_reads) == len(set(pack_reads)) == 1
    saved = read_generation(result["generation_id"], path=tmp_path / "runs")
    assert saved.inputs["price"].descriptor["head_sha256"] == fixed.content_id
    with closing(sqlite3.connect(market)) as connection:
        assert connection.execute("SELECT close FROM jquants_daily_bars").fetchone()[0] == 100
    release = resolve_current_release(
        SimpleNamespace(read_bytes=store.get_bytes),
        catalog=LAKE_DATASETS,
        policy=release_policy_for_profile("production"),
    )
    manifest = release.dataset_manifest("jquants.daily_bars")
    assert manifest.partitions[0].sources[0].kind == "native_l1"


def test_held_is_not_complete(tmp_path):
    store = MemoryR2Store()
    owner = PriceL1(store, tmp_path / "native")
    owner.initialize()
    owner.commit([attempt("adopted")])
    owner.commit([attempt("held", value=200)])
    market = market_store(tmp_path / "market.sqlite")
    saved = model_input(store, owner.fixed(), as_of=DAY, evaluated_at=AT, market=market)
    assert saved.descriptor["summary"]["held_days"] == 1
    assert saved.descriptor["summary"]["coverage_status"] == "partial"
    result = rebuild_saved_input(store, saved, start=DAY, end=DAY, output=tmp_path / "held")
    assert result["held"] == 1
    assert result["coverage_status"] == "partial"
    assert pq.read_table(tmp_path / "held/daily_bars.parquet").to_pylist()[0]["close"] == 100


@pytest.mark.parametrize("legacy", [False, True])
def test_native_refresh_preserves_financial_raw_and_rejects_old_price_raw(tmp_path, legacy):
    import gzip

    store = MemoryR2Store()
    owner = PriceL1(store, tmp_path / "native")
    owner.initialize()
    owner.commit([attempt("native")])
    market = market_store(tmp_path / "market.sqlite")
    sources = ("financial_summaries", "daily_bars") if legacy else ("financial_summaries",)
    with closing(sqlite3.connect(market)) as connection, connection:
        for source in sources:
            connection.execute(
                "INSERT INTO jquants_source_pages VALUES (?,?,?,?,?,?,?)",
                (
                    source,
                    0,
                    source,
                    "{}",
                    AT.isoformat(),
                    DAY.isoformat(),
                    gzip.compress(b'{"data":[]}'),
                ),
            )

    def rows():
        with closing(sqlite3.connect(market)) as connection:
            return tuple(
                connection.execute(f"SELECT * FROM {table} ORDER BY 1,2").fetchall()
                for table in ("jquants_source_pages", "jquants_daily_bars", "source_coverage")
            )

    before = rows()
    if legacy:
        with pytest.raises(ValueError, match="daily_bars legacy raw pages"):
            model_input(store, owner.fixed(), as_of=DAY, evaluated_at=AT, market=market)
        assert rows() == before
    else:
        model_input(store, owner.fixed(), as_of=DAY, evaluated_at=AT, market=market)
        raw, prices, coverage = rows()
        assert raw == before[0]
        assert prices
        assert coverage


def test_partial_normalization_never_claims_complete_coverage(tmp_path):
    store = MemoryR2Store()
    owner = PriceL1(store, tmp_path / "native")
    owner.initialize()
    body = json.dumps(
        {
            "data": [
                {"Code": "13010", "Date": DAY.isoformat(), "C": 100},
                {"Date": DAY.isoformat(), "C": 200},
            ]
        }
    ).encode()
    owner.commit(
        [
            PriceAttempt(
                "mixed", DAY, AT, (JQuantsPage("daily_bars", {"date": DAY.isoformat()}, AT, body),)
            )
        ]
    )
    market = market_store(tmp_path / "market.sqlite")
    saved = model_input(store, owner.fixed(), as_of=DAY, evaluated_at=AT, market=market)
    assert saved.descriptor["summary"]["partial_days"] == 1
    assert saved.descriptor["summary"]["coverage_status"] == "partial"
    with sealed_sqlite_snapshot(sqlite_path=market, mirror_root=tmp_path / "seal") as snapshot:
        result = export_prices_from_native_input(
            source_snapshot=snapshot,
            saved=saved,
            mirror_root=tmp_path / "mirror",
            producer_git_commit="a" * 40,
            created_at=AT,
        )
    assert result.manifest.coverage_status == "partial"
    assert result.manifest.totals.rows == 1


@pytest.mark.parametrize(
    ("first", "last"),
    [(date.min, date.max), (DAY, DAY), (DAY, DAY - timedelta(days=1))],
)
def test_saved_price_interval_validates_bounds_without_expanding_history(monkeypatch, first, last):
    import hashlib

    from baibai_engine.machine_analysis.generation.contracts import InputSnapshot
    from baibai_engine.machine_analysis.generation.price_inputs import (
        INPUT_FORMAT,
        PRICE_PROJECTION_REVISION,
        rehydrate_price_input,
    )
    from baibai_engine.primitives.json import canonical_json
    from baibai_jobs.integration import price_native

    descriptor = {
        "format": INPUT_FORMAT,
        "summary": {
            "projection_revision": PRICE_PROJECTION_REVISION,
            "selection_start": first.isoformat(),
            "selection_end": last.isoformat(),
        },
    }
    digest = hashlib.sha256(canonical_json(descriptor).encode()).hexdigest()
    saved = InputSnapshot(
        kind="native_l1", reference="jquants-price-" + digest, sha256=digest, descriptor=descriptor
    )
    monkeypatch.setattr(
        price_native, "_days", lambda *args: pytest.fail("interval validation must not expand days")
    )
    if first <= last:
        assert rehydrate_price_input(saved)[1] == (first, last)
    else:
        with pytest.raises(ValueError, match="invalid saved price interval"):
            rehydrate_price_input(saved)


@pytest.mark.parametrize(
    ("day_receipts", "use_monday", "clock", "monday_in_calendar"),
    [
        ((), False, "monday", True),  # still waiting for publication after exchange close
        (((5, False), (7, True)), False, "monday", True),  # 14:00 receipt, failed 16:00 retry
        (((5, False), (7, False)), True, "monday", True),  # re-confirmed identical full response
        (
            ((7, False), (8, True)),
            True,
            "monday",
            True,
        ),  # the failed retry cannot withdraw a confirmed close
        (((6, "cross-close"),), False, "monday", True),  # an intact cursor chain can span the close
        (((6, "cross-close"), (7, False)), True, "monday", True),  # a later normal request recovers
        (
            ((5, False), (7, True)),
            False,
            "tuesday",
            True,
        ),  # still no Monday close before Tuesday opens
        (((5, False), (7, True)), False, "pinned-monday", True),
        (((5, False), (7, True)), False, "monday", False),
        (((6, "already-adopted"),), False, "monday", True),
        (((6, "already-adopted"), (7, False)), True, "monday", True),
    ],
)
def test_native_close_reaches_discovery_and_saved_opportunity_evidence(
    tmp_path, monkeypatch, capsys, day_receipts, use_monday, clock, monday_in_calendar
):
    from dataclasses import replace

    from tests.helpers.model_generation import materialize_generation, publish_generation

    from baibai_engine.cli.opportunity import main as opportunity
    from baibai_engine.machine_analysis.generation.inputs import read_and_generate_models
    from baibai_engine.machine_analysis.models.company_financials.metrics.models import (
        DEFAULT_TTM_RULES,
    )
    from baibai_engine.machine_analysis.models.company_growth.models import InputRelease
    from baibai_engine.machine_analysis.screening.policies.discovery import project_discovery_row
    from baibai_engine.portfolio.holdings.market_observations import read_unadjusted_closes

    friday, monday = date(2026, 12, 4), date(2026, 12, 7)
    cutoff = datetime(2026, 12, 7, 9, tzinfo=UTC)
    if clock != "monday":
        cutoff = cutoff.replace(hour=22)  # 07:00 JST Tuesday
    business_day = monday + timedelta(days=int(clock == "tuesday"))
    tickers = ("1301", "1302", "1303")
    store = MemoryR2Store()
    source = PriceL1(store, tmp_path / "price")
    source.initialize()

    def receive(day, hour, *, partial=False):
        instant = datetime(day.year, day.month, day.day, hour, tzinfo=UTC)
        # Monday: 1301 trades, 1302 is absent and 1303 has the provider's explicit no-trade row.
        records = [
            {
                "Code": ticker + "0",
                "Date": str(day),
                **dict.fromkeys(("O", "H", "L", "C"), value),
                "Vo": 10,
                "Va": 10 * value,
                "AdjFactor": 1,
            }
            for ticker, value in (
                zip(tickers, (100, 200, 300), strict=True) if day == friday else [("1301", 105)]
            )
        ]
        if day == monday:
            records.append(
                {
                    "Code": "13030",
                    "Date": str(day),
                    **dict.fromkeys(("O", "H", "L", "C", "Vo", "Va")),
                    "AdjFactor": 1,
                }
            )

        def page(at, rows, *, following=False, more=False):
            query = {"date": str(day), **({"pagination_key": "more"} if following else {})}
            body = json.dumps({"data": rows, **({"pagination_key": "more"} if more else {})})
            return JQuantsPage("daily_bars", query, at, body.encode())

        if partial in ("cross-close", "already-adopted"):
            instant = instant.replace(minute=29)
            pages = (
                page(instant, records[:1], more=True),
                page(instant.replace(minute=31), records[1:], following=True),
            )
        else:
            pages = (page(instant, records, more=partial),)
        native = PriceAttempt(instant.isoformat(), day, instant, pages)
        if partial == "already-adopted":
            from baibai_engine.data_collection.providers.jquants.full_day_native import (
                FullDayAttempt,
            )
            from baibai_engine.data_collection.providers.jquants.price_native import (
                read_price_requests,
            )

            # Earlier heads adopted complete chains regardless of which side of the close
            # the fetch started on. Read the real immutable pack in both projection paths.
            with monkeypatch.context() as patch:
                patch.setattr(PriceAttempt, "complete", FullDayAttempt.complete)
                assert source.commit([native])["changed"] == [native.request_id]
            fixed = source.fixed().value()
            for sink in (None, lambda *_: pytest.fail("mixed receipt reached the fast projector")):
                (retained,) = read_price_requests(
                    store,
                    scopes=fixed["scopes"],
                    receipts=fixed["receipts"],
                    days=(day,),
                    consume=sink,
                )
                assert retained.request is None
            return
        result = source.commit([native])
        if partial:
            assert result["failed"] == [instant.isoformat()]

    receive(friday, 7)
    for hour, partial in day_receipts:
        receive(monday, hour, partial=partial)
    path = market_store(tmp_path / "market.sqlite", daily_bars=())
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.executemany(
            "INSERT OR REPLACE INTO jquants_market_calendar VALUES (?,?)",
            [
                (str(friday + timedelta(days=n)), "1" if n in (0, 3, 4) else "0")
                for n in range(5)
                if n != 3 or monday_in_calendar
            ],
        )
    identity = model_input(
        store, source.fixed(), as_of=business_day, evaluated_at=cutoff, market=path
    )
    with sealed_sqlite_snapshot(sqlite_path=path, mirror_root=tmp_path / "mirror") as seal:
        generation = materialize_generation(
            read_and_generate_models(
                generation_id="japan-publication",
                as_of=business_day,
                evaluation_time=cutoff,
                market_snapshot=replace(seal, sealed_at=cutoff),
                financial_input=fixed_empty_financial_input(tmp_path / "financial", business_day),
                market_release=InputRelease(release_id="fixed", manifest_sha256="a" * 64),
                economic_input=None,
                ttm_rules=DEFAULT_TTM_RULES,
                tickers=tickers,
                price_identity=identity,
            )
        )
    runs = tmp_path / "runs.sqlite"
    assert publish_generation(generation, path=runs)
    evidence = ["evidence", "--runs-path", str(runs), "--generation-id", generation.generation_id]
    # The research entry point reads L2 evidence, not a portfolio quote or an order.
    for subject in ("1301", "1303"):  # traded and (on Monday) explicitly no trade
        assert opportunity([*evidence, "--market", "JP", "--subject", subject]) == 0
        packet = json.loads(capsys.readouterr().out)
        (technical,) = (
            model
            for model in packet["models"]
            if model["subject"] == subject and model["model_id"] == "technical_analysis"
        )
        assert technical == generation.result("technical_analysis", subject).model_dump(mode="json")
        assert packet["generation_id"] == generation.generation_id
        assert "quote_price" not in packet  # a technical observation is not a reviewed valuation

    assert generation.as_of == business_day
    session = monday if use_monday else friday
    friday_closes = {"1301": 100.0, "1302": 200.0, "1303": 300.0}
    discovery_closes = {"1301": 105.0} if use_monday else friday_closes
    for ticker in tickers:
        models = tuple(m for m in generation.models if m.subject == ticker)
        row = project_discovery_row(ticker, models=models, metadata=generation)
        assert row["expected_price_date"] == str(session)
        assert row["price_ready"] == (ticker in discovery_closes)
        if ticker in discovery_closes:
            assert row["price"] == discovery_closes[ticker]

    # The portfolio can retain Friday's close when Monday has no row for 1302,
    # but 1303's explicit no-trade row still leaves it without a close.
    observed = read_unadjusted_closes(sqlite_path=path, tickers=tickers, at=cutoff)
    portfolio_closes = {ticker: (friday, close) for ticker, close in friday_closes.items()}
    if use_monday:
        portfolio_closes["1301"] = (monday, 105.0)
        del portfolio_closes["1303"]
    assert {
        ticker: (quote.price_as_of, quote.close_yen) for ticker, quote in observed.items()
    } == portfolio_closes


def test_earlier_intraday_receipt_is_not_a_close_in_later_technical_history(tmp_path):
    from baibai_engine.machine_analysis.generation.runners.technical_analysis import (
        technical_analysis,
    )

    monday, tuesday = date(2026, 12, 7), date(2026, 12, 8)
    store = MemoryR2Store()
    source = PriceL1(store, tmp_path / "price")
    source.initialize()
    market = market_store(tmp_path / "market.sqlite", daily_bars=())
    with closing(sqlite3.connect(market)) as connection, connection:
        connection.executemany(
            "INSERT INTO jquants_market_calendar VALUES (?, '1')", [(str(monday),), (str(tuesday),)]
        )

    def receive(day, hour, close):
        instant = datetime.combine(day, datetime.min.time(), UTC) + timedelta(hours=hour)
        row = {
            "Code": "13010",
            "Date": str(day),
            **dict.fromkeys(("O", "H", "L", "C"), close),
            "Vo": 10,
            "Va": 10 * close,
            "AdjFactor": 1,
        }
        page = JQuantsPage(
            "daily_bars", {"date": str(day)}, instant, json.dumps({"data": [row]}).encode()
        )
        receipt = PriceAttempt(instant.isoformat(), day, instant, (page,))
        assert source.commit([receipt])["changed"] == [receipt.request_id]

    def compare(expected_rows):
        saved = model_input(
            store,
            source.fixed(),
            as_of=tuesday,
            evaluated_at=datetime(2026, 12, 8, 12, tzinfo=UTC),
            market=market,
        )
        assert saved.descriptor["summary"]["coverage_status"] == "complete"
        assert saved.descriptor["summary"]["normal_empty_days"] == 0
        with closing(sqlite3.connect(market)) as connection:
            assert connection.execute(
                "SELECT status,record_count FROM source_coverage WHERE coverage_key=?",
                ("native:" + str(monday),),
            ).fetchone() == ("ok", 1)
        cold = tmp_path / f"cold-{expected_rows}"
        counts = rebuild_saved_input(store, saved, start=monday, end=tuesday, output=cold)
        assert counts["rows"] == expected_rows
        assert set(pq.read_table(cold / "daily_bars.parquet").column("traded_at").to_pylist()) == (
            {str(monday), str(tuesday)} if expected_rows == 2 else {str(tuesday)}
        )
        path = technical_analysis(market, ticker="1301", as_of=tuesday)["price_path"]
        assert path["current_price"] == 110
        return path["observations"]["R1"]["value"]

    receive(monday, 5, 100)  # 14:00 JST, genuinely received but not a close
    receive(tuesday, 7, 110)  # 16:00 JST, the current close really is available
    assert compare(1) is None
    receive(monday, 7, 100)  # even the same bytes, now confirmed after close
    assert compare(2) == pytest.approx(0.1)
