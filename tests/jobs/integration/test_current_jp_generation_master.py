from __future__ import annotations

import json
from contextlib import closing, contextmanager, nullcontext
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from types import SimpleNamespace
from uuid import UUID

import pytest
from tests.helpers.edinet_native import empty_edinet_input
from tests.helpers.financial_native import (
    fixed_empty_financial_input,
    seed_empty_financial,
    seed_financial,
)
from tests.helpers.jpx_earnings import FIXTURES, SOURCE_FILES
from tests.helpers.lake_policy import narrow_release_policy
from tests.helpers.lake_release import market_store
from tests.helpers.model_generation import materialize_generation
from tests.helpers.r2_store import CheckedMemoryR2Store

import baibai_engine.machine_analysis.generation.inputs as generation
import baibai_jobs.integration.models as job
from baibai_engine.data_collection.providers.jpx.discovery import REGULATION_URLS
from baibai_engine.data_collection.providers.jpx.models import JPXResponse
from baibai_engine.data_collection.providers.jpx.receipts import (
    complete_bundle,
    create_bundle,
    retain_bundle_response,
)
from baibai_engine.data_collection.receipts.native_sources.store import initialize_database
from baibai_engine.machine_analysis.generation.contracts import ModelGeneration
from baibai_engine.machine_analysis.generation.edinet_inputs import read_edinet_input
from baibai_engine.machine_analysis.generation.query import read_generation
from baibai_engine.machine_analysis.generation.runners import market_snapshot
from baibai_engine.machine_analysis.models.company_financials.metrics.models import (
    DEFAULT_TTM_RULES,
)
from baibai_engine.machine_analysis.models.company_growth.models import InputRelease
from baibai_engine.machine_analysis.models.market_context.us_industry import (
    calculate_us_industry_market_observation,
)
from baibai_engine.machine_analysis.observations.prices.price_models import PriceBar
from baibai_engine.machine_analysis.observations.stocks.contracts import MasterSnapshot
from baibai_engine.machine_analysis.observations.stocks.listing_master import (
    JapanListingAttributes,
    ListingMasterRow,
    ListingSlice,
    ObservedListing,
    build_jp_listing_slice,
)
from baibai_engine.machine_analysis.observations.stocks.listing_master_file import (
    ALPACA_ASSETS_SOURCE,
    CurrentListingMarket,
    encode_current_listing_master,
)
from baibai_engine.machine_analysis.observations.stocks.models import SecurityMaster
from baibai_engine.machine_analysis.screening.policies.technical_discovery import TechnicalDiscovery
from baibai_engine.machine_analysis.screening.selection_query import read_publication
from baibai_engine.primitives.json import canonical_json
from baibai_engine.storage.snapshots.objects import LocalMirrorSource
from baibai_engine.storage.snapshots.writer import sealed_sqlite_snapshot
from baibai_engine.storage.sqlite.source_cache.schema import open_connection
from baibai_jobs.cli import main as jobs_cli
from baibai_jobs.integration.financial_native import model_input
from baibai_jobs.integration.listing_master_current import (
    LISTING_MASTER_CURRENT_KEY,
    read_current_listing_market,
    refresh_current_jp_listing_master,
)
from baibai_jobs.integration.us_daily_plan import USPriceTarget
from baibai_jobs.integration.us_technical_input import (
    ReadyUSSplit,
    USDiscoveryRow,
    USTechnicalInput,
)
from baibai_jobs.observability.discord import render_generation

_DAY = date(2026, 10, 23)
_PRIOR = _DAY - timedelta(weeks=1)
_RECEIVED = datetime(2026, 10, 23, 7, tzinfo=UTC)
_COLS = (
    ("1001", "合成機械A", "プライム", "機械", "011"),
    ("1002", "合成機械B", "スタンダード", "機械", "011"),
    ("1321", "合成比較ETF", "ETF・ETN", "その他", "014"),
)


def _populate_listing(path, *, day=_DAY, received_at=_RECEIVED, rename=None, companies=_COLS):
    observations = tuple(
        ObservedListing(
            ("XTKS", f"{ticker}0"),
            rename if ticker == "1001" and rename is not None else name,
            "common_stock" if category == "011" else "etf",
            JapanListingAttributes(category, market, sector),
        )
        for ticker, name, market, sector, category in companies
    )
    listing = build_jp_listing_slice(session=day, observations=observations)
    section = CurrentListingMarket(listing, "jquants-jpx", received_at, len(observations))
    path.write_bytes(encode_current_listing_master({"JP": section}))


def _observe_listing_reads(monkeypatch):
    calls = []
    read = job.read_local_listing_market

    def tracked(path, market):
        assert market == "JP"
        calls.append(path)
        return read(path, market)

    monkeypatch.setattr(job, "read_local_listing_market", tracked)
    return calls


@pytest.fixture
def run_inputs(tmp_path):
    rows = [
        (
            ticker,
            (_DAY - timedelta(days=offset)).isoformat(),
            start + 0.2 * (90 - offset),
            1000.0,
        )
        for ticker, start in (("1001", 100.0), ("1002", 200.0), ("1321", 300.0), ("5555", 400.0))
        for offset in range(90, -1, -1)
    ]
    market = market_store(tmp_path / "market.sqlite", daily_bars=rows)
    with closing(open_connection(market)) as connection, connection:
        connection.executemany(
            "INSERT OR REPLACE INTO jquants_market_calendar VALUES (?, ?)",
            [(_DAY.isoformat(), "1"), (_PRIOR.isoformat(), "1")],
        )
    financial = fixed_empty_financial_input(tmp_path / "financial", _DAY)
    with sealed_sqlite_snapshot(sqlite_path=market, mirror_root=tmp_path / "mirror") as seal:
        yield dict(
            generation_id="same-generation",
            financial_input=financial,
            market_snapshot=seal,
            market_release=InputRelease(release_id="same-release", manifest_sha256="a" * 64),
            economic_input=None,
            as_of=_DAY,
            evaluation_time=_RECEIVED + timedelta(hours=1),
            ttm_rules=DEFAULT_TTM_RULES,
        )


def test_jp_master_identity_retains_the_existing_slice_and_input_digests():
    receipt = datetime(2026, 12, 1, 14, 34, tzinfo=UTC)
    row = ListingMasterRow(
        ("XTKS", "90001"), "国内の比較用テスト", None, "listed", instrument_id="jp:test:1"
    )
    market = CurrentListingMarket(
        ListingSlice("JP", receipt.date(), (row,)), "j-quants", receipt, 1
    )
    identity = generation.PinnedGenerationMaster(market, "fixture:jp-current").input_identity()
    # Same synthetic slice as before any Alpaca inventory is retained.
    assert identity.descriptor == {
        "session": "2026-12-01",
        "received_at": "2026-12-01T14:34:00+00:00",
        "slice_sha256": "b04058ba653c2b0064c575483405fd589778f98bcfac6a1d50bb7e3901cfb8ea",
    }
    assert identity.sha256 == "1dc416daf65ad4a66b243ffaf3475127ef534a81f0aefff8a17b8f744e8bb8af"


@pytest.mark.parametrize("receipt", [_RECEIVED, _RECEIVED - timedelta(days=1)])
def test_pinned_l2_keeps_exact_session_and_never_reuses_history(
    tmp_path, run_inputs, monkeypatch, receipt
):
    path = tmp_path / "current.json"
    _populate_listing(path, received_at=receipt)
    calls = _observe_listing_reads(monkeypatch)
    pinned = job.pin_current_jp_generation_master(path)
    assert calls == [path]
    # A replacement after the pin must not affect either name or membership.
    _populate_listing(path, received_at=_RECEIVED + timedelta(minutes=1), rename="別の新名称")
    stream = generation.read_and_generate_models(**run_inputs, current_master=pinned)
    assert stream.subjects == ("1001", "1002")
    saved = materialize_generation(stream)
    assert calls == [path]
    assert saved.result("market_context", "1001").payload["master"]["name"] == "合成機械A"
    market = saved.result("market_context", "market").payload["market"]
    older, latest = market["points"][-2:]
    assert latest["observation_date"] == _DAY.isoformat()
    assert latest["breadth_sample_size"] == 2
    assert older["observation_date"] == _PRIOR.isoformat()
    assert older["breadth_pct_above_ma20"] is None
    assert older["breadth_sample_size"] == 0
    assert older["benchmark_return_20d"] is not None
    check = saved.inputs["master"]
    assert check == pinned.input_identity()
    assert check.kind == "current_listing_master"
    assert check.reference == f"{LISTING_MASTER_CURRENT_KEY}#JP"
    assert check.descriptor["session"] == _DAY.isoformat()
    assert check.descriptor["received_at"] == receipt.isoformat()
    assert check == ModelGeneration.model_validate_json(saved.model_dump_json()).inputs["master"]


def test_l2_publishes_latest_available_classification_with_the_real_master_date(
    tmp_path, run_inputs, caplog
):
    path = tmp_path / "current.json"
    receipt = _RECEIVED - timedelta(days=1)
    _populate_listing(path, day=_PRIOR, received_at=receipt)
    pinned = job.pin_current_jp_generation_master(path)

    stream = generation.read_and_generate_models(**run_inputs, current_master=pinned)
    assert stream.subjects == ("1001", "1002")
    saved = materialize_generation(stream)
    assert saved.inputs["master"] == pinned.input_identity()
    assert saved.inputs["master"].descriptor["session"] == _PRIOR.isoformat()
    assert saved.inputs["master"].descriptor["received_at"] == receipt.isoformat()
    context = saved.result("market_context", "1001").payload
    assert context["master"]["name"] == "合成機械A"
    points = saved.result("market_context", "market").payload["market"]["points"]
    assert points[-1]["observation_date"] == _DAY.isoformat()
    assert points[-1]["breadth_sample_size"] == 2
    assert [record.message for record in caplog.records if record.levelname == "WARNING"] == [
        f"WARNING: older JP listing master used: master_session={_PRIOR} reference_date={_DAY}"
    ]


@pytest.mark.parametrize(
    "case", ["missing", "invalid_labels", "future_session", "late_receipt", "missing_ticker"]
)
def test_fixed_price_and_corporate_receipts_supply_only_supported_subjects(
    tmp_path, run_inputs, case
):
    store = CheckedMemoryR2Store()
    documents = seed_financial(
        store,
        tmp_path / "company-evidence",
        by_day={
            _DAY: [
                {
                    "Code": ticker + "0",
                    "DiscDate": _DAY.isoformat(),
                    "DiscNo": str(index),
                    "DocType": kind,
                    "Sales": 100,
                }
                for index, (ticker, kind) in enumerate(
                    (
                        ("1001", "FYFinancialStatements_Consolidated_JP"),
                        ("1002", "2QFinancialStatements_NonConsolidated_Foreign"),
                        ("1321", "DividendForecastRevision"),
                        ("5555", "FYFinancialStatements_Consolidated_REIT"),
                        ("7777", "FYFinancialStatements_Consolidated_IFRS"),
                    ),
                    1,
                )
            ],
        },
        received_at=_RECEIVED,
    )
    run_inputs["financial_input"] = model_input(
        store, documents.fixed(), as_of=_DAY, evaluated_at=run_inputs["evaluation_time"]
    )
    pinned = None
    if case != "missing":
        path = tmp_path / "current.json"
        args = {}
        if case == "future_session":
            args["day"] = _DAY + timedelta(days=1)
        if case == "late_receipt":
            late = run_inputs["evaluation_time"] + timedelta(seconds=1)
            args["received_at"] = late
        if case == "missing_ticker":
            args.update(day=_PRIOR, companies=_COLS[1:])
        _populate_listing(path, **args)
        pinned = job.pin_current_jp_generation_master(path)
        if case == "invalid_labels":
            section = pinned.section
            row = replace(section.slice.rows[0], japan=None)
            pinned = generation.PinnedGenerationMaster(
                replace(section, slice=replace(section.slice, rows=(row,))), "fixture:bad-labels"
            )
    stream = generation.read_and_generate_models(**run_inputs, current_master=pinned)
    assert stream.subjects == (("1001", "1002") if case == "missing_ticker" else ("1001",))
    saved = materialize_generation(stream)
    if case == "missing_ticker":
        assert saved.result("market_context", "1002").payload["master"]["name"] == "合成機械B"
    else:
        assert "master" not in saved.inputs
    assert saved.result("market_context", "1001").payload["master"] is None
    price = saved.result("market_context", "1001").payload["price"]
    assert price["close"] == 118.0
    assert price["resolved_date"] == _DAY.isoformat()
    if case != "missing_ticker":
        assert saved.result("market_context", "market").payload["market"]["sectors"] == []


@pytest.mark.parametrize(
    "case",
    [
        "stale_master",
        "missing_master",
        "future_event",
        "late_receipt",
        "new_master",
        "new_price",
        "old_document",
        "other_market",
        "explicit_ticker",
    ],
)
def test_dated_jpx_delisting_ends_stale_research_admission(tmp_path, run_inputs, case):
    # The last price can still be the market's common close during a holiday
    # after the effective delisting date. Do not revive it via issuer fallback.
    market = tmp_path / "market.sqlite"
    delisted_on = (
        _DAY - timedelta(days=1)
        if case in {"new_price", "old_document"}
        else _DAY + timedelta(days=1)
    )
    received = _RECEIVED + timedelta(days=3) if case == "late_receipt" else _RECEIVED
    with closing(open_connection(market)) as connection:
        bundle = create_bundle(
            connection, "regulations", _DAY, received, tuple(REGULATION_URLS.items())
        )
        for name, url in REGULATION_URLS.items():
            body = (FIXTURES / SOURCE_FILES[name]).read_bytes()
            if name == "上場廃止警告":
                body = body.replace(b"2026/10/01", delisted_on.strftime("%Y/%m/%d").encode())
                body = body.replace(b"7709", b"1001")
                body = body.replace("クボテック（株）".encode(), "合成機械A（株）".encode())
                market_label = "ETF・ETN" if case == "other_market" else "プライム"
                body = body.replace("スタンダード".encode(), market_label.encode(), 1)
            retain_bundle_response(
                connection, bundle, name, JPXResponse(url, received, "text/html", body)
            )
        complete_bundle(connection, bundle)

    store = CheckedMemoryR2Store()
    by_day = {}
    for index, ticker in enumerate(("1001", "1002"), 1):
        disclosed = (
            _DAY - timedelta(days=2) if case == "old_document" and ticker == "1001" else _DAY
        )
        by_day.setdefault(disclosed, []).append(
            {
                "Code": ticker + "0",
                "DiscDate": disclosed.isoformat(),
                "DiscNo": str(index),
                "DocType": "FYFinancialStatements_Consolidated_JP",
                "Sales": 100,
            }
        )
    documents = seed_financial(
        store,
        tmp_path / "delisting-financial",
        by_day=by_day,
        received_at=_RECEIVED,
    )
    as_of = (
        _DAY if case in {"future_event", "new_price", "old_document"} else _DAY + timedelta(days=2)
    )
    known = _RECEIVED + (as_of - _DAY) + timedelta(hours=1)
    run_inputs["financial_input"] = model_input(
        store, documents.fixed(), as_of=_DAY, evaluated_at=known
    )
    pinned = None
    if case != "missing_master":
        listing = tmp_path / "current.json"
        _populate_listing(
            listing,
            day=as_of if case == "new_master" else _PRIOR,
            received_at=known,
            rename="新しい企業名" if case == "new_master" else None,
        )
        pinned = job.pin_current_jp_generation_master(listing)
    tickers = ("1001",) if case == "explicit_ticker" else None
    with sealed_sqlite_snapshot(sqlite_path=market, mirror_root=tmp_path / "event-mirror") as seal:
        stream = generation.read_and_generate_models(
            **{
                **run_inputs,
                "market_snapshot": seal,
                "as_of": as_of,
                "evaluation_time": known,
            },
            current_master=pinned,
            tickers=tickers,
        )
        expected = (
            ("1002",)
            if case in {"stale_master", "missing_master", "old_document"}
            else ("1001",)
            if case == "explicit_ticker"
            else ("1001", "1002")
        )
        assert stream.subjects == expected
        saved = materialize_generation(stream)
        if "1001" in expected:
            assert saved.result("market_context", "1001").payload["price"]["close"] == 118.0


def test_classified_issuers_do_not_need_independent_price_discovery(
    tmp_path, run_inputs, monkeypatch
):
    path = tmp_path / "current.json"
    _populate_listing(path)
    pinned = job.pin_current_jp_generation_master(path)
    store = CheckedMemoryR2Store()
    financial = seed_financial(
        store,
        tmp_path / "company-evidence",
        by_day={
            _DAY: [
                {
                    "Code": "10010",
                    "DiscDate": _DAY.isoformat(),
                    "DiscNo": "1",
                    "DocType": "FYFinancialStatements_Consolidated_JP",
                    "Sales": 100,
                }
            ],
        },
        received_at=_RECEIVED,
    )
    run_inputs["financial_input"] = model_input(
        store, financial.fixed(), as_of=_DAY, evaluated_at=run_inputs["evaluation_time"]
    )
    monkeypatch.setattr(
        generation, "read_latest_daily_bar_date", lambda *_: pytest.fail("no unclassified issuer")
    )
    stream = generation.read_and_generate_models(**run_inputs, current_master=pinned)
    assert stream.subjects == ("1001", "1002")
    saved = materialize_generation(stream)
    assert saved.result("market_context", "1001").payload["price"]["close"] == 118.0
    assert saved.result("market_context", "1002").payload["price"]["close"] == 218.0


def test_bare_snapshot_has_prices_without_classification(run_inputs):
    snapshot = market_snapshot.build_market_snapshot(
        sqlite_path=run_inputs["market_snapshot"].path, asof_date=_DAY
    )
    assert snapshot["master_snapshot_date"] is None
    assert snapshot["sectors"] == []
    assert snapshot["points"][-1]["observation_date"] == _DAY.isoformat()
    assert snapshot["points"][-1]["breadth_sample_size"] == 0


@pytest.mark.parametrize("has_benchmark", [True, False])
@pytest.mark.parametrize("price_lag", [0, 1])
def test_current_sector_breadth_uses_actual_price_day_even_on_weekend(
    tmp_path, has_benchmark, price_lag
):
    sunday = _DAY + timedelta(days=2)
    endpoint = _DAY - timedelta(days=price_lag)
    source = tmp_path / "never-read.sqlite"
    master = MasterSnapshot(
        _DAY,
        {
            ticker: SecurityMaster(ticker, name, market, sector, category == "011")
            for ticker, name, market, sector, category in _COLS
        },
    )
    prices = {
        ticker: [
            PriceBar(endpoint - timedelta(days=offset), base + (70 - offset), None)
            for offset in range(70, -1, -1)
        ]
        for ticker, base in (("1001", 100), ("1002", 200), ("1321", 300))
        if has_benchmark or ticker != "1321"
    }
    prepared = market_snapshot.prepare_market_context_from_bars(
        sqlite_path=source,
        asof_date=sunday,
        master=master,
        bars_by_ticker=prices.items(),
        subjects=("1001", "1002"),
        history_weeks=2,
    )
    result = market_snapshot.build_market_snapshot(
        sqlite_path=source,
        asof_date=sunday,
        prepared=prepared,
        history_weeks=2,
        min_breadth_sample=1,
    )
    point = result["points"][-1]
    assert (point["breadth_pct_above_ma20"], point["breadth_sample_size"]) == (
        (1.0, 2) if has_benchmark else (None, 0)
    )
    (sector,) = result["sectors"]
    assert sector["observation_date"] == endpoint.isoformat()
    assert (sector["pct_above_ma20"], sector["sample_sizes"]["pct_above_ma20"]) == (1.0, 2)


def _run_cli(root, name, *, listing=None, unavailable=False):
    args = [
        "model-integration",
        "--asof",
        _DAY.isoformat(),
        "--market",
        str(root / "market.sqlite"),
        "--economic",
        str(root / "economic.sqlite"),
        "--runs",
        str(root / f"{name}.sqlite"),
        "--mirror",
        str(root / "job-mirror"),
        "--lease-handle",
        str(root / "lease"),
        "--integration-report",
        str(root / "integration.json"),
        "--notice-output",
        str(root / f"{name}.json"),
    ]
    if listing is not None:
        args += ["--current-listing-master", str(listing)]
    if unavailable:
        args += ["--listing-master-unavailable"]
    status = jobs_cli(args)
    return status, json.loads((root / f"{name}.json").read_bytes())


@pytest.fixture
def cli_case(tmp_path, run_inputs, monkeypatch):
    narrow_release_policy(monkeypatch)
    initialize_database(tmp_path / "economic.sqlite").close()
    store = CheckedMemoryR2Store()
    seed_empty_financial(store, tmp_path / "financial-cli", _DAY)
    edinet = empty_edinet_input(store, tmp_path)
    (tmp_path / "integration.json").write_text(
        json.dumps({"asof": _DAY.isoformat(), "edinet_input": edinet.model_dump(mode="json")})
    )
    listing = tmp_path / "current.json"
    seal = run_inputs["market_snapshot"]
    known = seal.sealed_at + timedelta(minutes=1)
    prepared = SimpleNamespace(
        receipt_set=None,
        serving=SimpleNamespace(pointer=None),
        release=SimpleNamespace(
            release_id="no-master-fixture",
            datasets={"jquants.daily_bars": object()},
        ),
        release_sha256="b" * 64,
        source_snapshot=seal,
        edinet_input=None,
        price_identity=None,
        calendar_identity=None,
        margin_alerts_identity=None,
        short_sale_reports_identity=None,
    )
    calls = []

    class FakeClient:
        def __new__(cls, **_kwargs):
            return store

    class FixedClock(datetime):
        @classmethod
        def now(cls, tz):
            return known.astimezone(tz)

    @contextmanager
    def market_preparation(**args):
        calls.append("prepare")
        prepared.edinet_input = read_edinet_input(args["store"], args["edinet_input"])
        if listing.exists():
            # The CLI already decoded this file. Replacing it cannot change this run.
            _populate_listing(listing, rename="次の実行の名称", received_at=known)
        yield prepared

    def stage(prepared_release, **_):
        assert prepared_release is prepared
        calls.append("stage")
        return object(), SimpleNamespace(
            as_dict=lambda: {"release_id": prepared.release.release_id}
        )

    def publish(**kwargs):
        calls.append("publish")
        saved = read_generation(f"models-{prepared.release.release_id}", path=kwargs["runs"])
        assert saved is not None  # Real local ModelGenerationStore/Screening ran before this seam.
        return {}

    monkeypatch.setattr(job, "Boto3R2Store", FakeClient)
    # This fixture has no external receipt bodies; bind the actual reader
    # to its private local mirror, without opening real R2.
    monkeypatch.setattr(
        job, "open_lake_source", lambda *, mirror, **_: nullcontext(LocalMirrorSource(mirror))
    )
    monkeypatch.setattr(job, "datetime", FixedClock)
    monkeypatch.setattr(job, "read_machine_current", lambda store: None)
    monkeypatch.setattr(job, "_load_handle", lambda path: object())
    monkeypatch.setattr(job, "verify_held", lambda *_: None)
    monkeypatch.setattr(job, "prepare_market_lake", market_preparation)
    monkeypatch.setattr(job, "stage_prepared_market_lake", stage)
    monkeypatch.setattr(job, "_publish_machine", publish)
    return SimpleNamespace(listing=listing, prepared=prepared, calls=calls, seal=seal, store=store)


def test_jobs_cli_generates_stock_models_from_one_fixed_current_file(
    tmp_path, monkeypatch, cli_case
):
    _populate_listing(cli_case.listing)
    reads = _observe_listing_reads(monkeypatch)

    status, notice = _run_cli(tmp_path, "fixed", listing=cli_case.listing)
    assert status == 0
    assert notice["models_ready"] is True
    assert notice["company_count"] == 2
    new = read_generation(notice["generation_id"], path=tmp_path / "fixed.sqlite")
    assert reads == [cli_case.listing]
    assert LISTING_MASTER_CURRENT_KEY not in cli_case.store.get_keys
    assert cli_case.calls == ["prepare", "stage", "publish"]
    assert new.inputs["market_snapshot"].sha256 == cli_case.seal.ref.sha256
    assert new.inputs["master"].kind == "current_listing_master"
    assert new.result("market_context", "1001").payload["master"]["name"] == "合成機械A"


def _us_industry(closed, received):
    latest = closed.date()
    prior = latest - timedelta(days=1)
    result = calculate_us_industry_market_observation(
        previous_session=prior,
        latest_session=latest,
        us_session_close_at=closed,
        received_at=received,
        split_sha256="1" * 64,
        closes={"SPY": {prior: 100, latest: 101}, "SOXX": {prior: 100, latest: 102}},
        cutoff_at=received,
    )
    assert result is not None
    return result


@pytest.mark.parametrize(
    "admission",
    [
        "new_split",
        "same_split",
        "same_split_boundary",
        "rejected_us_publication",
        "rejected_context_source",
        "retained_eligible",
    ],
)
def test_jobs_cli_adds_only_admitted_shared_us_context_without_changing_discovery(
    tmp_path, monkeypatch, cli_case, admission
):
    # Receipt is after Tokyo opens on the JP model date, and visible by generation.
    observation = _us_industry(
        datetime(2026, 10, 22, 20, tzinfo=UTC), datetime(2026, 10, 23, 4, tzinfo=UTC)
    )
    ready = ReadyUSSplit(
        USTechnicalInput(
            listing_session=observation.latest_session,
            price_session=observation.latest_session,
            closed_at=observation.us_session_close_at,
            cutoff_at=(
                cli_case.seal.sealed_at + timedelta(minutes=2)
                if admission == "rejected_us_publication"
                else observation.received_at
            ),
            listing_sha256="2" * 64,
            listing_source=ALPACA_ASSETS_SOURCE,
            listing_received_at=observation.us_session_close_at - timedelta(hours=2),
            models=(),
            rows=(
                USDiscoveryRow(
                    USPriceTarget(("XNAS", "AAPL"), f"us:alpaca:{UUID(int=1)}"),
                    TechnicalDiscovery(
                        "unavailable", observation.latest_session.isoformat(), False
                    ),
                    missing_current=True,
                ),
            ),
        ),
        observation.split_sha256,
        "3" * 64,
        us_industry=replace(observation, split_sha256="0" * 64)
        if admission == "rejected_context_source"
        else observation,
        history_boundaries_sha256="e" * 64 if admission == "same_split_boundary" else None,
        history_boundaries_received_at=observation.received_at + timedelta(seconds=1)
        if admission == "same_split_boundary"
        else None,
    )
    _populate_listing(cli_case.listing)
    status, without = _run_cli(tmp_path, "without-us-context", listing=cli_case.listing)
    assert status == 0
    assert without["us_technical_publication"] == "absent"

    split_reads = []
    prior_digest = (
        observation.split_sha256
        if admission in {"same_split", "same_split_boundary", "retained_eligible"}
        else None
    )
    read_prior_sha = job.previous_source_sha256
    if prior_digest is not None:
        monkeypatch.setattr(job, "previous_source_sha256", lambda *_: prior_digest)
        monkeypatch.setattr(job, "previous_financial_reference", lambda _: None)
        monkeypatch.setattr(job, "previous_financial_cutoff", lambda _: None)
        monkeypatch.setattr(job, "previous_history_boundaries_sha256", lambda _: None)

    if admission == "retained_eligible":
        previous = tmp_path / "previous-us-only.sqlite"
        seed_us = job.seed_us_publication
        assert (
            seed_us(
                previous,
                previous=None,
                ready=ready,
                source_key=job.SPLIT_CURRENT_KEY,
                cutoff=ready.technical.cutoff_at,
            )
            == "published"
        )
        assert read_prior_sha(previous, job.SPLIT_CURRENT_KEY) == observation.split_sha256

        def retain(path, **options):
            return seed_us(path, **{**options, "previous": previous})

        monkeypatch.setattr(job, "seed_us_publication", retain)

    def read_ready(_store, *, cutoff, previous_sha256, **_):
        split_reads.append(cutoff)
        assert previous_sha256 == prior_digest
        assert observation.received_at <= cutoff
        return None if admission == "retained_eligible" else ready

    monkeypatch.setattr(job, "read_current_us_technical", read_ready)
    _populate_listing(cli_case.listing)
    status, result = _run_cli(tmp_path, "with-us-context", listing=cli_case.listing)
    assert status == 0
    assert result["us_technical_publication"] == (
        {"rejected_us_publication": "absent", "retained_eligible": "retained"}.get(
            admission, "published"
        )
    )

    without_runs = tmp_path / "without-us-context.sqlite"
    with_runs = tmp_path / "with-us-context.sqlite"
    baseline = read_generation(without["generation_id"], path=without_runs)
    saved = read_generation(result["generation_id"], path=with_runs)
    assert baseline is not None
    assert saved is not None
    assert split_reads == [saved.evaluation_time]
    assert baseline.subject_plan == saved.subject_plan
    assert [m for m in baseline.models if m.subject != "market"] == [
        m for m in saved.models if m.subject != "market"
    ]
    assert (
        read_publication(path=without_runs).selection == read_publication(path=with_runs).selection
    )
    before, after = (g.result("market_context", "market") for g in (baseline, saved))
    assert after.calculation_revision == before.calculation_revision
    if admission not in {"new_split", "same_split", "same_split_boundary", "retained_eligible"}:
        assert saved.inputs == baseline.inputs
        assert after.payload == before.payload
        return
    inputs = dict(saved.inputs)
    identity = inputs.pop("us_industry")
    assert inputs == baseline.inputs
    assert identity.kind == "native_l1"
    assert identity.reference == f"alpaca-sip-split-{observation.split_sha256}"
    assert identity.descriptor == {
        "split_sha256": observation.split_sha256,
        "previous_session": observation.previous_session.isoformat(),
        "latest_session": observation.latest_session.isoformat(),
        "us_session_close_at": observation.us_session_close_at.isoformat(),
        "received_at": observation.received_at.isoformat(),
        "price_basis": "split_adjusted_close_not_total_return",
    }
    assert identity.sha256 == sha256(canonical_json(identity.descriptor).encode()).hexdigest()
    assert after.payload == {**before.payload, "us_industry": observation.to_dict()}
    assert after.payload["us_industry"]["jp_preopen_proven"] is False


@pytest.mark.parametrize("clock", ["late_receipt", "us_close_after_jp_model_date"])
def test_jp_generation_omits_us_context_outside_its_own_clocks(tmp_path, run_inputs, clock):
    listing = tmp_path / "current.json"
    _populate_listing(listing)
    pinned = job.pin_current_jp_generation_master(listing)
    if clock == "late_receipt":
        closed = datetime(2026, 10, 22, 20, tzinfo=UTC)
        received = run_inputs["evaluation_time"] + timedelta(seconds=1)
    else:
        # A later manual rerun cannot give Oct 23 JST the subsequent NY close.
        closed = datetime(2026, 10, 23, 20, tzinfo=UTC)
        received = closed + timedelta(minutes=1)
        run_inputs["evaluation_time"] = received + timedelta(minutes=1)
    observation = _us_industry(closed, received)
    stream = generation.read_and_generate_models(
        **run_inputs, current_master=pinned, us_industry=observation
    )
    saved = materialize_generation(stream)
    assert "us_industry" not in saved.inputs
    assert "us_industry" not in saved.result("market_context", "market").payload


@pytest.mark.parametrize("both", [False, True])
def test_publishing_cli_requires_exactly_one_listing_intent(tmp_path, monkeypatch, both):
    def unexpected_owner(**_):
        pytest.fail("invalid CLI intent must not open the owner")

    monkeypatch.setattr(job, "Boto3R2Store", unexpected_owner)
    listing = tmp_path / "current.json" if both else None
    with pytest.raises(SystemExit) as raised:
        _run_cli(tmp_path, "invalid-intent", listing=listing, unavailable=both)
    assert raised.value.code == 2
    assert not (tmp_path / "invalid-intent.json").exists()


@pytest.mark.parametrize("case", ["missing_file", "directory", "malformed_file"])
def test_publishing_cli_refuses_invalid_claimed_listing_pin_before_owner(
    tmp_path, cli_case, monkeypatch, case
):
    listing = cli_case.listing
    if case == "malformed_file":
        listing.write_bytes(b'{"JP":{"bad":"shape"}}')
    elif case == "directory":
        listing.mkdir()

    def unexpected_owner(**_):
        pytest.fail("invalid claimed listing pin must not open the owner")

    monkeypatch.setattr(job, "Boto3R2Store", unexpected_owner)
    result, notice = _run_cli(tmp_path, "invalid-pin", listing=listing)
    assert result == 1
    assert notice["models_ready"] is False
    assert notice["failed_stage"] == "model-integration"
    assert cli_case.calls == []
    assert not (tmp_path / "invalid-pin.sqlite").exists()


@pytest.mark.parametrize("case", ["unavailable", "us_only", "future_receipt"])
def test_first_run_without_issuer_evidence_still_publishes_market_context(tmp_path, cli_case, case):
    listing = None if case == "unavailable" else cli_case.listing
    if case == "us_only":
        section = CurrentListingMarket(
            ListingSlice(
                "US",
                _DAY,
                (
                    ListingMasterRow(
                        ("XNAS", "AAPL"),
                        "US fixture",
                        "common_stock",
                        "listed",
                        instrument_id=f"us:alpaca:{UUID(int=1)}",
                    ),
                ),
            ),
            ALPACA_ASSETS_SOURCE,
            _RECEIVED,
            1,
            alpaca_assets_sha256="a" * 64,
        )
        listing.write_bytes(encode_current_listing_master({"US": section}))
    elif case == "future_receipt":
        _populate_listing(listing, received_at=cli_case.seal.sealed_at + timedelta(minutes=2))

    result, notice = _run_cli(
        tmp_path, "market-only", listing=listing, unavailable=case == "unavailable"
    )
    assert result == 0
    assert notice["models_ready"] is True
    assert notice["company_count"] == 0
    assert notice["screening_summary"]["universe_basis"] == "market_context_only"
    lines = render_generation(notice)
    assert (
        lines[0] == f"日本株のモデル生成: {notice['model_count']}件（市場環境のみ。個別株は未評価）"
    )
    assert not any("適格0/0" in line for line in lines)
    assert cli_case.calls == ["prepare", "stage", "publish"]
    runs = tmp_path / "market-only.sqlite"
    published = read_publication(path=runs)
    assert published.selection.universe_tickers == ()
    assert published.selection.result.summary["universe_basis"] == "market_context_only"
    saved = read_generation(notice["generation_id"], path=runs)
    assert "master" not in saved.inputs
    assert (
        saved.result("market_context", "market").payload["market"]["points"][-1]["observation_date"]
        == _DAY.isoformat()
    )


def test_latest_native_roster_changes_research_targets_without_changing_current_prices(run_inputs):
    previous_rows = (
        ObservedListing(
            ("XTKS", "10010"),
            "以前の企業名",
            "common_stock",
            JapanListingAttributes("011", "プライム", "機械"),
        ),
        ObservedListing(
            ("XTKS", "55550"),
            "今回の一覧にない企業",
            "common_stock",
            JapanListingAttributes("011", "スタンダード", "機械"),
        ),
    )
    observations = tuple(
        ObservedListing(
            ("XTKS", f"{ticker}0"),
            name,
            "common_stock" if category == "011" else "etf",
            JapanListingAttributes(category, market, sector),
        )
        for ticker, name, market, sector, category in _COLS
    )
    generated = []
    for with_previous in (True, False):
        store = CheckedMemoryR2Store()
        if with_previous:
            assert (
                refresh_current_jp_listing_master(
                    store,
                    session=_PRIOR,
                    received_at=_RECEIVED - (_DAY - _PRIOR),
                    observations=previous_rows,
                    complete=True,
                )
                == "updated"
            )
        assert (
            refresh_current_jp_listing_master(
                store, session=_DAY, received_at=_RECEIVED, observations=observations, complete=True
            )
            == "updated"
        )
        section = read_current_listing_market(store, "JP")
        assert section is not None
        pin = generation.PinnedGenerationMaster(section, "fixture:jp-current")
        stream = generation.read_and_generate_models(**run_inputs, current_master=pin)
        assert stream.subjects == ("1001", "1002")
        generated.append(materialize_generation(stream))
    with_old, fresh = generated
    for ticker, close in (("1001", 118.0), ("1002", 218.0)):
        evidence = with_old.result("market_context", ticker).payload
        assert evidence == fresh.result("market_context", ticker).payload
        assert evidence["price"]["close"] == close
        assert evidence["price"]["resolved_date"] == _DAY.isoformat()
    assert with_old.inputs["master"] == fresh.inputs["master"]
