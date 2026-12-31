"""Fixed portfolio scope and full retained Market read produce the same result."""

import json
import shutil
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest
from tests.helpers.jp_portfolio_inputs import seed_portfolio_inputs
from tests.helpers.lake_policy import narrow_release_policy
from tests.helpers.r2_store import CheckedMemoryR2Store, seed_machine_current
from tests.helpers.screening_sqlite import add_source_coverage, seed_daily_bars
from tests.web.test_portfolio_hydration import NOW, _compact
from tests.web.test_portfolio_hydration import portfolio_lake as portfolio_lake

from baibai_engine.machine_analysis.observations.stocks.listing_master_file import (
    encode_current_listing_master,
)
from baibai_engine.portfolio.holdings import fixed_market_read
from baibai_engine.portfolio.holdings.fixed_market_read import fixed_portfolio_market
from baibai_engine.portfolio.holdings.valuation import current_portfolio
from baibai_engine.portfolio.ledger.drafts import apply_draft, build_sell_execution_draft
from baibai_engine.portfolio.ledger.events import PortfolioLedgerDocument
from baibai_engine.portfolio.ledger.store import LedgerStoreService
from baibai_engine.storage.objects.r2 import R2Error, R2OperationStopped
from baibai_engine.storage.paths import APPLICATION_DB_PATH, MARKET_DB_PATH
from baibai_engine.storage.snapshots.keys import current_release_pointer_key, release_manifest_key
from baibai_engine.storage.snapshots.models import NativeL1SourceRef, canonical_lake_model_bytes
from baibai_engine.storage.snapshots.objects import LakeObjectCache, LakeObjectRejected, open_lake
from baibai_engine.storage.snapshots.reader import partition_period, resolve_current_release
from baibai_engine.storage.snapshots.release import LakeReleasePointer, create_release
from baibai_engine.storage.snapshots.sources import sha256_file
from baibai_engine.storage.snapshots.writer import export_dataset_snapshot, sealed_sqlite_snapshot
from baibai_jobs.integration.listing_master_current import LISTING_MASTER_CURRENT_KEY
from baibai_jobs.publication import portfolio_current
from baibai_jobs.publication.datasets import LAKE_DATASETS
from baibai_jobs.publication.policy import release_policy_for_profile
from baibai_web.readmodel.builders import dashboard
from baibai_web.sources.db_sources import CurrentJpMarketSource, DbLedgerSource


@contextmanager
def bounded(case, mirror, fixed, ledger, now, mocker):
    original = LakeObjectCache.materialize
    keys = set()

    def record(self, item):
        keys.add(item.key)
        return original(self, item)

    mocker.patch.object(LakeObjectCache, "materialize", record)
    with (
        open_lake(mirror=mirror, bucket=None) as (session, cache),
        fixed_portfolio_market(
            document=ledger,
            now=now,
            compact_market=case.market,
            release=fixed,
            session=session,
            cache=cache,
            bucket=None,
        ) as connection,
    ):
        if connection is not None:
            assert (
                connection.execute(
                    "SELECT name FROM sqlite_schema WHERE name='lake_store_origin'"
                ).fetchone()
                is None
            )
            assert connection.execute("PRAGMA query_only").fetchone() == (1,)
        yield connection, keys


def outcome(case, ledger, now, connection=None):
    try:
        return current_portfolio(
            ledger,
            sqlite_path=case.market,
            now=now,
            connection=connection,
            listing=case.listing_reader(),
        )
    except ValueError as e:
        return (type(e), str(e))


@pytest.mark.parametrize(
    "portfolio_lake", ["none", "no_trade", "mixed_price", "share_basis"], indirect=True
)
@pytest.mark.parametrize(
    "case_type", ["native", "stale", "quote_before_buy", "closed_sale", "cash_only"]
)
def test_scope_reuses_current_portfolio_exactly(portfolio_lake, case_type, mocker):
    case, mirror, _origin, fixed, _ = portfolio_lake
    ledger, now = case.ledger, NOW
    payload = ledger.model_dump(mode="json")
    if case_type == "stale":
        now = NOW + timedelta(days=31)
    elif case_type == "cash_only":
        payload["events"] = payload["events"][:1]
        ledger = PortfolioLedgerDocument.model_validate(payload)
    elif case_type == "quote_before_buy":
        for event in payload["events"][1:]:
            event["occurred_at"] = event["occurred_at"].replace("2026-10-14", "2026-10-16")
            if event.get("expires_at"):
                event["expires_at"] = event["expires_at"].replace("2026-10-14", "2026-10-16")
        payload["as_of"] = "2026-10-16T16:00:00+09:00"
        ledger = PortfolioLedgerDocument.model_validate(payload)
    elif case_type == "closed_sale":
        payload["events"].append(
            {
                "type": "execution",
                "event_id": "synthetic-sale",
                "execution_id": "synthetic-sale-id",
                "occurred_at": "2026-10-16T13:00:00+09:00",
                "ticker": "1234",
                "side": "sell",
                "quantity": 100,
                "price_yen": "1100",
            }
        )
        payload["as_of"] = "2026-10-16T16:00:00+09:00"
        ledger = PortfolioLedgerDocument.model_validate(payload)
    before = case.market.read_bytes(), case.app.read_bytes()
    expected = outcome(case, ledger, now)
    with bounded(case, mirror, fixed, ledger, now, mocker) as (conn, keys):
        assert (not keys) == (case_type == "cash_only")
        actual = outcome(case, ledger, now, connection=conn)
    assert actual == expected
    assert before == (case.market.read_bytes(), case.app.read_bytes())


DATASETS = ("jquants.daily_bars", "jquants.market_calendar")


@pytest.mark.parametrize(
    "variant",
    [
        "ordinary",
        "confirmed_missing",
        "partial_missing",
        "preclose",
        "after_cutoff",
        "no_trade",
        "rights_issue",
        "split",
        "confirmed_conversion",
        "closed_sale",
    ],
)
def test_current_portfolio_selected_native_parts_exact(tmp_path, monkeypatch, mocker, variant):
    case = seed_portfolio_inputs(tmp_path / "source", holding=True)
    now = NOW
    listing = case.listing_reader()
    case.listing_reader = lambda: replace(
        listing,
        slice=replace(listing.slice, session=now.date()),
        received_at=now - timedelta(minutes=1),
    )
    # Irrelevant old and other-issuer rows must not prevent the exact current read.
    seed_daily_bars(
        case.market,
        [
            ("1234", "2025-12-31", 500, 0.5),
            ("1234", "2026-09-30", 600, 1),
            ("1234", "2026-10-15", 1000, 1),
            ("1234", "2026-10-16", 1100, 1),
            ("2345", "2026-10-16", 1500, 1),
        ],
    )
    with closing(sqlite3.connect(case.market)) as conn, conn:
        # Actual daily receipt shapes: native full, partial, preclose and future receipt.
        if variant in {"confirmed_missing", "partial_missing"}:
            conn.execute(
                "DELETE FROM jquants_daily_bars WHERE ticker='1234' AND traded_at='2026-10-16'"
            )
        elif variant == "no_trade":
            conn.execute(
                "UPDATE jquants_daily_bars SET close=NULL WHERE ticker='1234' AND traded_at='2026-10-16'"
            )
        elif variant in {"split", "confirmed_conversion", "closed_sale"}:
            conn.execute(
                "UPDATE jquants_daily_bars SET adjustment_factor=.5,ex_right_type='1' WHERE ticker='1234' AND traded_at='2026-10-15'"
            )
        elif variant == "rights_issue":
            conn.execute(
                "UPDATE jquants_daily_bars SET adjustment_factor=.5,ex_right_type='3' WHERE ticker='1234' AND traded_at='2026-10-15'"
            )
        for day in ("2026-10-14", "2026-10-15", "2026-10-16"):
            received = day + "T07:00:00Z"
            status = "ok"
            if day.endswith("16"):
                if variant == "partial_missing":
                    status = "partial"
                if variant == "preclose":
                    received = day + "T05:00:00Z"
                if variant == "after_cutoff":
                    received = day + "T10:00:00Z"
            add_source_coverage(
                conn,
                source="jquants_daily_bars",
                coverage_key="native:" + day,
                min_date=day,
                max_date=day,
                fetched_at_utc=received,
                status=status,
                record_count=2,
            )
        # Known complete old calendar, with a year partition outside the relevant portfolio window.
        first = date(2025, 12, 31)
        for i in range((date(2026, 10, 14) - first).days):
            d = first + timedelta(days=i)
            conn.execute(
                "INSERT OR IGNORE INTO jquants_market_calendar VALUES(?,?)",
                (d.isoformat(), str(int(d.weekday() < 5))),
            )
        add_source_coverage(
            conn,
            source="jquants_market_calendar",
            coverage_key="synthetic-old-calendar",
            min_date=first.isoformat(),
            max_date="2026-10-13",
            record_count=(date(2026, 10, 14) - first).days,
        )
    payload = case.ledger.model_dump(mode="json")
    if variant == "confirmed_conversion":
        payload["schema_version"] = 4
        payload["events"].append(
            {
                "type": "share_conversion",
                "event_id": "conversion",
                "action_id": "synthetic-action",
                "ticker": "1234",
                "occurred_at": "2026-10-15T00:00:00+09:00",
                "occurred_on": "2026-10-15",
                "confirmed_at": "2026-10-15T16:01:00+09:00",
                "numerator": 2,
                "denominator": 1,
                "quantity_before": 100,
                "quantity_after": 200,
                "source_ref": "synthetic",
            }
        )
        payload["as_of"] = "2026-10-16T16:00:00+09:00"
    elif variant == "closed_sale":
        payload["events"].append(
            {
                "type": "execution",
                "event_id": "sale",
                "execution_id": "sale-id",
                "ticker": "1234",
                "side": "sell",
                "occurred_at": "2026-10-16T13:00:00+09:00",
                "quantity": 100,
                "price_yen": "1100",
            }
        )
        payload["as_of"] = "2026-10-16T16:00:00+09:00"
    ledger = PortfolioLedgerDocument.model_validate(payload)
    narrow_release_policy(monkeypatch, datasets=DATASETS)
    mirror = tmp_path / "mirror"
    # A synthetic native source descriptor with native Parquet schema. No actual L1 claims.
    with sealed_sqlite_snapshot(sqlite_path=case.market, mirror_root=mirror) as sealed:
        manifests = []
        for name, namespace in zip(DATASETS, ("jquants-price", "jquants-calendar"), strict=True):
            native = NativeL1SourceRef.from_selection(
                namespace, prefix=f"fixed-inputs/{namespace}/v1/", digest="a" * 64
            )
            report = export_dataset_snapshot(
                dataset=LAKE_DATASETS[name],
                mirror_root=mirror,
                source_snapshot=sealed,
                producer_git_commit="a" * 40,
                native_source=native,
                native_coverage_status="partial" if name == DATASETS[0] else "complete",
                object_date_grain="day" if name == DATASETS[0] else "month",
            )
            manifests.append(report.manifest_path)
    path, release = create_release(
        dataset_manifest_paths=manifests,
        mirror_root=mirror,
        release_id="scoped-native-fixture",
        catalog=LAKE_DATASETS,
        policy=release_policy_for_profile("production"),
    )
    ptr = LakeReleasePointer(
        release_id=release.release_id,
        manifest_key=path.relative_to(mirror).as_posix(),
        manifest_sha256=sha256_file(path),
    )
    current = mirror / current_release_pointer_key()
    current.parent.mkdir(parents=True, exist_ok=True)
    current.write_bytes(canonical_lake_model_bytes(ptr))
    with open_lake(mirror=mirror, bucket=None) as (_, cache):
        fixed = resolve_current_release(
            cache.source, catalog=LAKE_DATASETS, policy=release_policy_for_profile("production")
        )
    old_keys = {
        obj.key
        for name in DATASETS
        for part in fixed.dataset_manifest(name).partitions
        for obj in part.objects
        if part.values["year"] < 2026
        or (name == DATASETS[0] and partition_period(part, ("year", "month")) < (2026, 10))
    }
    assert old_keys
    before = case.market.read_bytes(), case.app.read_bytes()
    expected = outcome(case, ledger, now)
    with bounded(case, mirror, fixed, ledger, now, mocker) as (conn, keys):
        assert conn is not None
        assert old_keys.isdisjoint(keys)
        assert not conn.execute("SELECT 1 FROM jquants_daily_bars WHERE ticker='2345'").fetchone()
        actual = outcome(case, ledger, now, connection=conn)
    assert actual == expected
    assert (case.market.read_bytes(), case.app.read_bytes()) == before
    # Unmatched known split, confirmed conversion, explicit no trade and latest receipt selection remain native owner behavior.
    if variant == "split":
        assert actual.holdings[0].quantity_unresolved
    if variant == "confirmed_conversion":
        assert actual.holdings[0].quantity == 200
        assert not actual.holdings[0].quantity_unresolved
    if variant == "closed_sale":
        assert isinstance(actual, tuple)
    if variant in ("preclose", "after_cutoff", "partial_missing", "no_trade"):
        assert actual.holdings[0].market_price_as_of.isoformat() == "2026-10-15"
    if variant == "confirmed_missing":
        assert actual.holdings[0].market_price_yen is None


@pytest.mark.parametrize(
    "mode",
    ["fixed", "market_failure", "listing_absent", "listing_failure", "app_missing", "app_corrupt"],
)
def test_current_operation_reuses_dashboard_and_failure_boundary(
    portfolio_lake, tmp_path, monkeypatch, mocker, mode
):
    case, mirror, _origin, fixed, _missing = portfolio_lake

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW if tz is None else NOW.astimezone(tz)

    monkeypatch.setattr(dashboard, "datetime", Clock)
    captured = case.listing_reader()
    assert captured is not None
    listing = replace(
        captured,
        slice=replace(captured.slice, session=NOW.date()),
        received_at=NOW - timedelta(minutes=1),
    )
    compact = _compact(case.market, tmp_path / "compact")

    store = CheckedMemoryR2Store()
    pointer = seed_machine_current(
        store,
        LakeReleasePointer(
            release_id=fixed.release_id,
            manifest_key=release_manifest_key(release_id=fixed.release_id),
            manifest_sha256=fixed.manifest_sha256,
        ),
        market=compact.read_bytes(),
    )
    assert pointer.machine is not None
    if mode != "listing_absent":
        store.store_object(
            LISTING_MASTER_CURRENT_KEY, encode_current_listing_master({"JP": listing})
        )
    if mode == "listing_failure":
        # The same existing checked metadata/body owner refuses a changed pin.
        store.values[LISTING_MASTER_CURRENT_KEY].metadata["sha256"] = "0" * 64
    before_store = dict(store.values)
    if mode == "market_failure":
        # Required immutable body absent, not a guessed partial Market.
        part = fixed.dataset_manifest("jquants.daily_bars").partitions[0]
        (mirror / part.objects[0].key).unlink()
    app = case.app
    if mode == "app_missing":
        app = tmp_path / "absent.sqlite"
    elif mode == "app_corrupt":
        app = tmp_path / "broken.sqlite"
        app.write_bytes(b"not sqlite")
    before = (case.app.read_bytes(), case.market.read_bytes(), compact.read_bytes())
    with open_lake(mirror=mirror, bucket=None) as (_, cache):
        current = portfolio_current.CurrentPortfolioSource(
            app=app,
            store=store,
            source=cache.source,
            mirror=mirror,
            bucket=None,
            scratch=tmp_path,
        )
        if mode == "listing_failure":
            with pytest.raises(portfolio_current.PortfolioListingReadError):
                dashboard.build_dashboard(current, current)
            assert not current.market_failed
        else:
            actual = dashboard.build_dashboard(current, current)
            market = tmp_path / "unavailable" if mode == "market_failure" else case.market
            expected_listing = None if mode in {"market_failure", "listing_absent"} else listing
            expected = dashboard.build_dashboard(
                DbLedgerSource(app, market, listing=expected_listing),
                CurrentJpMarketSource(listing=expected_listing),
            )
            assert actual.model_dump_json() == expected.model_dump_json()
            assert current.market_failed is (mode == "market_failure")
        assert pointer.machine.market.key in store.get_keys
        assert pointer.machine.runs.key not in store.get_keys
        assert store.get_keys.count(LISTING_MASTER_CURRENT_KEY) == int(mode != "market_failure")
        assert store.values == before_store
        assert not store.put_keys
    assert before == (case.app.read_bytes(), case.market.read_bytes(), compact.read_bytes())


@pytest.mark.parametrize(
    "mode",
    [
        "fixed",
        "missing_body",
        "store_init",
        "bad_listing",
        "blocked_output",
        "market_rejected_403",
        "market_rejected_429",
        "market_stopped",
        "lake_rejected",
        "store_stopped",
    ],
)
def test_materialize_current_cli_uses_private_scope_and_keeps_status(
    portfolio_lake, tmp_path, monkeypatch, mocker, mode, caplog
):
    case, mirror, _origin, fixed, _missing = portfolio_lake

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW if tz is None else NOW.astimezone(tz)

    monkeypatch.setattr(dashboard, "datetime", Clock)
    compact = _compact(case.market, tmp_path / "compact")
    store = CheckedMemoryR2Store()
    pointer = seed_machine_current(
        store,
        LakeReleasePointer(
            release_id=fixed.release_id,
            manifest_key=release_manifest_key(release_id=fixed.release_id),
            manifest_sha256=fixed.manifest_sha256,
        ),
        market=compact.read_bytes(),
    )
    original = fixed_market_read.prefetching_object_cache
    mocker.patch.object(
        fixed_market_read,
        "prefetching_object_cache",
        side_effect=lambda cache, *, objects, bucket: original(cache, objects=objects, bucket=None),
    )

    rejected_source = mocker.Mock() if mode == "lake_rejected" else None
    if rejected_source is not None:
        rejected_source.read_bytes.side_effect = LakeObjectRejected("synthetic")

    @contextmanager
    def source(*, mirror, bucket):
        if rejected_source is not None:
            yield rejected_source
            return
        with open_lake(mirror=mirror, bucket=None) as (_, cache):
            yield cache.source

    if mode == "store_init":
        mocker.patch.object(portfolio_current, "Boto3R2Store", side_effect=OSError("synthetic"))
    elif mode == "store_stopped":
        mocker.patch.object(
            portfolio_current,
            "Boto3R2Store",
            side_effect=R2OperationStopped("synthetic", http_status=403),
        )
    else:
        mocker.patch.object(portfolio_current, "Boto3R2Store", return_value=store)
    mocker.patch.object(portfolio_current, "open_lake_source", source)
    rejected_download = None
    if mode in {"market_rejected_403", "market_rejected_429", "market_stopped"}:
        error = (
            R2OperationStopped("synthetic", http_status=403)
            if mode == "market_stopped"
            else R2Error("synthetic", http_status=int(mode.rsplit("_", 1)[1]))
        )
        rejected_download = mocker.patch.object(store, "download_file", side_effect=error)
    root = tmp_path / "application"
    (root / "engine/src/baibai_engine").mkdir(parents=True)
    (root / "pyproject.toml").write_text("")
    app = root / APPLICATION_DB_PATH
    app.parent.mkdir(parents=True)
    shutil.copyfile(case.app, app)
    if mode in {"missing_body", "store_init"}:
        service = LedgerStoreService(app)
        draft = build_sell_execution_draft(
            service,
            occurred_at=NOW,
            ticker="1234",
            quantity=100,
            price_yen=Decimal("1100"),
            execution_id="synthetic-market-failure-sale",
            now=NOW,
        )
        apply_draft(service, draft, human_confirmed=True, now=NOW)
    # A stale local Market must never be read or moved by the single operation.
    market = root / MARKET_DB_PATH
    market.parent.mkdir(parents=True)
    market.write_bytes(b"synthetic stale Market")
    output = tmp_path / "output"
    if mode == "missing_body":
        part = fixed.dataset_manifest("jquants.daily_bars").partitions[0]
        (mirror / part.objects[0].key).unlink()
    elif mode == "bad_listing":
        store.store_object(LISTING_MASTER_CURRENT_KEY, b"corrupt")
        store.values[LISTING_MASTER_CURRENT_KEY].metadata["sha256"] = "0" * 64
    elif mode == "blocked_output":
        output.mkdir()
        (output / "views").write_text("synthetic obstruction")
    before = app.read_bytes(), market.read_bytes(), dict(store.values)
    monkeypatch.setenv("R2_LAKE_MIRROR", str(mirror))
    code = portfolio_current.main(
        ["--root", str(root), "--output-dir", str(output), "--scratch", str(tmp_path)]
    )
    assert (
        code
        == {
            "fixed": 0,
            "missing_body": 3,
            "store_init": 3,
            "bad_listing": 1,
            "blocked_output": 1,
            "market_rejected_403": 1,
            "market_rejected_429": 1,
            "market_stopped": 1,
            "lake_rejected": 1,
            "store_stopped": 1,
        }[mode]
    )
    generated = output / "views/portfolio-dashboard.json"
    if code in (0, 3):
        expected = dashboard.build_dashboard(
            DbLedgerSource(app, case.market if code == 0 else tmp_path / "absent"),
            CurrentJpMarketSource(),
        )
        assert generated.read_text() == expected.model_dump_json() + "\n"
        if code == 3:
            data = json.loads(generated.read_text())
            assert data["holding_quantity_unresolved"] is True
            assert data["total_capital_yen"] is data["realized_gross_pnl_yen"] is None
            assert data["available_cash_yen"] == 320000
            assert data["executions"][0]["gross_pnl_yen"] is None
            assert data["executions"][0]["purchase_lots"] == []
    else:
        assert not generated.exists()
    if rejected_download is not None:
        assert rejected_download.call_count == 1
    if rejected_source is not None:
        assert rejected_source.read_bytes.call_count == 1
    if mode.startswith("market_rejected_") or mode in {
        "market_stopped",
        "lake_rejected",
        "store_stopped",
    }:
        assert LISTING_MASTER_CURRENT_KEY not in store.get_keys
    assert "synthetic stale Market" not in caplog.text
    assert str(root) not in caplog.text
    assert before == (app.read_bytes(), market.read_bytes(), store.values)
    assert pointer.machine is not None
    assert pointer.machine.runs.key not in store.get_keys
    assert not store.put_keys
    assert not list(tmp_path.glob(".portfolio-current-*"))
