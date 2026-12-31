"""Production-shaped independently scheduled daily US/JP readers, with a slow SEC replay."""

import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from hashlib import sha256
from json import dumps
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit
from uuid import UUID
from zoneinfo import ZoneInfo

import pytest
from httpx2 import MockTransport
from tests.helpers.alpaca_assets import asset as _asset
from tests.helpers.alpaca_assets import receipt as _receipt
from tests.helpers.model_generation import publish_machine_generation
from tests.helpers.r2_store import seed_machine_current
from tests.helpers.us_daily_capture import collect_fixture_us_daily_prices
from tests.jobs.integration import test_current_jp_generation_master as jp
from tests.jobs.integration.test_current_jp_generation_master import cli_case as cli_case
from tests.jobs.integration.test_current_jp_generation_master import run_inputs as run_inputs
from tests.jobs.integration.test_listing_master_current import _Store
from tests.jobs.integration.test_us_sec_daily_wiring import _saved_finance, _with_finance_reference
from tests.jobs.integration.test_us_sec_prepared import _advance_split
from tests.jobs.integration.test_us_technical_handoff import _AUTH, _body, _preclose_test_roster
from tests.jobs.integration.test_us_technical_input import _DAYS, _FRI, _MON, _calendars

from baibai_engine.data_collection.providers.alpaca import BarsResponse
from baibai_engine.data_collection.providers.alpaca_http import AlpacaCredentials
from baibai_engine.data_collection.providers.alpaca_sip_native import (
    read_alpaca_sip_day,
    save_alpaca_sip_day,
)
from baibai_engine.machine_analysis.generation.query import read_generation
from baibai_engine.machine_analysis.observations.stocks.alpaca_listing_input import (
    prepare_alpaca_research_inventory,
)
from baibai_engine.machine_analysis.observations.stocks.listing_master_file import (
    decode_current_listing_master,
    encode_current_listing_master,
)
from baibai_engine.machine_analysis.screening.selection_query import read_publication
from baibai_engine.storage.snapshots import writer
from baibai_engine.storage.snapshots.keys import release_manifest_key
from baibai_engine.storage.snapshots.release import LakeReleasePointer
from baibai_engine.storage.sqlite.source_cache.coverage import record_source_coverage
from baibai_engine.storage.sqlite.source_cache.lake_origin import (
    LakeStoreOrigin,
    write_lake_store_origin,
)
from baibai_jobs.acquisition.us_history_boundaries import BOUNDARY_SOURCE_KEY
from baibai_jobs.integration import models as integration
from baibai_jobs.integration.us_daily_native import prepare_alpaca_sip_day
from baibai_jobs.integration.us_sec_prepared import (
    CURRENT_PREPARED_US_FINANCIAL_KEY,
    PreparedUSFinancialPin,
    prepare_us_financial,
    read_prepared_us_pair,
    save_prepared_us_financial,
)
from baibai_jobs.integration.us_split_current import (
    SPLIT_CURRENT_KEY,
    read_current_us_split_wire,
    read_current_us_technical,
    save_current_us_split,
)
from baibai_jobs.integration.us_split_starter import acquire_us_split_starter
from baibai_jobs.integration.us_split_wire import source_from_wire
from baibai_jobs.integration.us_technical_publication import seed_us_publication
from baibai_jobs.publication.machine_current import read_machine_current

_NY = ZoneInfo("America/New_York")
_TUE = _MON + timedelta(days=1)
_WED = _TUE + timedelta(days=1)
_OPEN = {*_DAYS, _MON, _TUE, _WED}


def _admit_daily_split(store, session, *, listing_bytes=None):
    close = datetime.combine(session, time(13 if session == _FRI else 16), tzinfo=_NY)
    cutoff = datetime.combine(session + timedelta(days=1), time(8, 43), tzinfo=_NY)
    if session == _FRI:
        cutoff += timedelta(days=2)  # Monday morning admission, actual previous Friday close.
    if listing_bytes is None:
        listing_bytes = _preclose_test_roster(close - timedelta(minutes=5))
    listing = decode_current_listing_master(listing_bytes)["US"]
    assert listing.slice.session == session

    def bar(day):
        return {
            "t": datetime.combine(day, time.min, tzinfo=_NY).astimezone(UTC).isoformat(),
            "o": 90,
            "h": 110,
            "l": 85,
            "c": 100,
            "v": 500,
        }

    def raw_reply(url):
        opts = parse_qs(urlsplit(url).query)
        assert opts["start"] == opts["end"] == [session.isoformat()]
        assert opts["adjustment"] == ["raw"]
        return BarsResponse(
            200,
            cutoff,
            dumps(
                {
                    "bars": {symbol: [bar(session)] for symbol in opts["symbols"][0].split(",")},
                    "next_page_token": None,
                }
            ).encode(),
        )

    raw_receipts = collect_fixture_us_daily_prices(
        listing,
        _calendars(
            start=session, end=cutoff.astimezone(_NY).date(), cutoff=cutoff, open_days=tuple(_OPEN)
        )[0],
        attempt_id=UUID(int=10),
        clock=lambda: cutoff,
        transport=raw_reply,
        expected_price_session=session,
    )
    assert raw_receipts is not None
    raw = save_alpaca_sip_day(store, prepare_alpaca_sip_day(raw_receipts))
    assert raw is not None
    assert not raw.day.unverified

    def provider(request):
        parts = urlsplit(str(request.url))
        opts = parse_qs(parts.query)
        first, last = [date.fromisoformat(opts[key][0]) for key in ("start", "end")]
        opened = sorted(day for day in _OPEN if first <= day <= last)
        if parts.path == "/v2/calendar":
            return _body(
                request,
                [
                    {
                        "date": day.isoformat(),
                        "open": "09:30",
                        "close": "13:00" if day == _FRI else "16:00",
                    }
                    for day in opened
                ],
            )
        assert parts.path == "/v2/stocks/bars"
        assert opts["adjustment"] == ["split"]
        return _body(
            request,
            {
                "bars": {
                    symbol: [bar(day) for day in opened] for symbol in opts["symbols"][0].split(",")
                },
                "currency": "USD",
                "next_page_token": None,
            },
        )

    source = acquire_us_split_starter(
        listing_bytes=listing_bytes,
        raw_day=raw,
        credentials=AlpacaCredentials(*_AUTH),
        transport=MockTransport(provider),
        clock=lambda: cutoff,
    )
    assert source is not None
    assert save_current_us_split(store, source, raw_day=raw) == "updated"
    split, digest, body = read_current_us_split_wire(store)
    return PreparedUSFinancialPin.from_split(split, sha256=digest, body=body)


def _after_freeze(store, pin, when):
    finance = _with_finance_reference(
        _saved_finance(pin.target, when - timedelta(seconds=1)),
        f"fx:financial:{pin.target.listing.slice.session.isoformat()}",
    )
    packet = prepare_us_financial(pin, finance, prepared_at=when)
    assert save_prepared_us_financial(store, packet, before_write=lambda: True) == "updated"
    return finance


def test_current_split_does_not_carry_a_late_previous_financial_pair(tmp_path):
    store = _Store()
    first = _admit_daily_split(store, _FRI)
    baseline_finance = _after_freeze(store, first, first.split_cutoff + timedelta(seconds=10))
    initial_stamp = first.split_cutoff + timedelta(seconds=11)
    baseline_ready = read_current_us_technical(
        store, cutoff=initial_stamp, use_prepared_financial=True
    )
    assert baseline_ready is not None
    assert baseline_ready.financial == baseline_finance
    runs = tmp_path / "baseline.sqlite"
    assert (
        seed_us_publication(
            runs,
            previous=None,
            ready=baseline_ready,
            source_key=SPLIT_CURRENT_KEY,
            cutoff=initial_stamp,
        )
        == "published"
    )

    second = _admit_daily_split(store, _MON)
    second_freeze = second.split_cutoff + timedelta(minutes=2)
    unpaired = read_current_us_technical(
        store,
        cutoff=second_freeze,
        previous_sha256=first.split_sha256,
        previous_financial_reference=baseline_finance.reference,
        use_prepared_financial=True,
    )
    assert unpaired is not None
    assert unpaired.financial is None
    assert unpaired.sha256 == second.split_sha256
    second_finance = _after_freeze(store, second, second_freeze + timedelta(minutes=2))
    assert read_prepared_us_pair(store, cutoff=second_freeze + timedelta(minutes=2))[1:] == (
        second.split_sha256,
        second_finance,
    )
    assert SPLIT_CURRENT_KEY in store.values
    assert CURRENT_PREPARED_US_FINANCIAL_KEY in store.values

    third = _admit_daily_split(store, _TUE)
    third_freeze = third.split_cutoff + timedelta(minutes=2)
    assert read_prepared_us_pair(store, cutoff=third_freeze)[1:] == (
        second.split_sha256,
        second_finance,
    )
    store.get_keys.clear()
    ready = read_current_us_technical(
        store,
        cutoff=third_freeze,
        previous_sha256=first.split_sha256,
        previous_financial_reference=baseline_finance.reference,
        use_prepared_financial=True,
    )
    assert ready is not None
    assert ready.technical.price_session == _TUE
    assert ready.financial is None
    assert ready.sha256 == third.split_sha256
    assert ready.raw_sha256 == third.raw_day_sha256
    assert store.get_keys == [
        BOUNDARY_SOURCE_KEY,
        CURRENT_PREPARED_US_FINANCIAL_KEY,
        SPLIT_CURRENT_KEY,
    ]
    result = tmp_path / "next.sqlite"
    assert (
        seed_us_publication(
            result, previous=runs, ready=ready, source_key=SPLIT_CURRENT_KEY, cutoff=third_freeze
        )
        == "published"
    )
    saved = read_publication(path=result, market="US")
    assert saved.generation.as_of == _TUE
    assert "financial" not in saved.generation.inputs


def test_new_session_prices_publish_while_sec_is_delayed_then_rejoin_only_same_day(tmp_path):
    store = _Store()
    first = _admit_daily_split(store, _FRI)
    first_finance = _after_freeze(store, first, first.split_cutoff + timedelta(seconds=10))
    old_cutoff = first_finance.sec.cutoff + timedelta(seconds=1)
    old_ready = read_current_us_technical(store, cutoff=old_cutoff, use_prepared_financial=True)
    assert old_ready is not None
    old = tmp_path / "old.sqlite"
    assert (
        seed_us_publication(
            old, previous=None, ready=old_ready, source_key=SPLIT_CURRENT_KEY, cutoff=old_cutoff
        )
        == "published"
    )
    original = sha256(old.read_bytes()).hexdigest()

    second = _admit_daily_split(store, _MON)
    second_cutoff = second.split_cutoff + timedelta(minutes=2)
    next_ready = read_current_us_technical(
        store,
        cutoff=second_cutoff,
        previous_sha256=first.split_sha256,
        previous_financial_reference=first_finance.reference,
        use_prepared_financial=True,
    )
    assert next_ready is not None
    assert next_ready.sha256 == second.split_sha256
    assert next_ready.technical.price_session == _MON
    assert next_ready.raw_sha256 == second.raw_day_sha256
    assert next_ready.financial is None
    current = tmp_path / "current.sqlite"
    assert (
        seed_us_publication(
            current,
            previous=old,
            ready=next_ready,
            source_key=SPLIT_CURRENT_KEY,
            cutoff=second_cutoff,
        )
        == "published"
    )
    saved = read_publication(path=current, market="US")
    assert saved is not None
    assert saved.generation.as_of == _MON
    assert "financial" not in saved.generation.inputs
    assert sha256(old.read_bytes()).hexdigest() == original

    second_finance = _after_freeze(store, second, second_cutoff + timedelta(minutes=2))
    close = second_finance.sec.cutoff + timedelta(seconds=1)
    updated = read_current_us_technical(
        store, cutoff=close, previous_sha256=second.split_sha256, use_prepared_financial=True
    )
    assert updated is not None
    assert updated.sha256 == second.split_sha256
    assert updated.financial == second_finance


def test_old_prepared_pair_cannot_block_next_current_after_technical_only_day():
    store = _Store()
    first = _admit_daily_split(store, _FRI)
    _after_freeze(store, first, first.split_cutoff + timedelta(seconds=10))
    second = _admit_daily_split(store, _MON)
    third = _admit_daily_split(store, _TUE)
    next_ready = read_current_us_technical(
        store,
        cutoff=third.split_cutoff + timedelta(minutes=2),
        previous_sha256=second.split_sha256,
        use_prepared_financial=True,
    )
    assert next_ready is not None
    assert next_ready.technical.price_session == _TUE
    assert next_ready.sha256 == third.split_sha256
    assert next_ready.financial is None


def test_new_same_session_split_publishes_without_finance_evaluated_before_it(tmp_path):
    store = _Store()
    pin = _admit_daily_split(store, _FRI)
    finance = _after_freeze(store, pin, pin.split_cutoff + timedelta(seconds=10))
    at = finance.sec.cutoff + timedelta(seconds=1)
    complete = read_current_us_technical(store, cutoff=at, use_prepared_financial=True)
    assert complete is not None
    prior = tmp_path / "complete.sqlite"
    assert (
        seed_us_publication(
            prior, previous=None, ready=complete, source_key=SPLIT_CURRENT_KEY, cutoff=at
        )
        == "published"
    )
    original = read_publication(path=prior, market="US")
    original_bytes = prior.read_bytes()
    later = at + timedelta(seconds=10)
    wire, _, _ = read_current_us_split_wire(store)
    raw = read_alpaca_sip_day(store, session=_FRI)
    assert (
        save_current_us_split(store, replace(source_from_wire(wire), cutoff_at=later), raw_day=raw)
        == "updated"
    )
    # A different split version has its own price basis; an old admitted
    # history proof must not gate even a daily-only replay.
    prior_history = Mock(return_value="1" * 64)
    current = read_current_us_technical(
        store,
        cutoff=later,
        previous_sha256=pin.split_sha256,
        previous_financial_reference=finance.reference,
        read_prior_admitted_history=prior_history,
        use_prepared_financial=True,
    )
    prior_history.assert_not_called()
    assert current is not None
    assert current.sha256 != pin.split_sha256
    assert current.raw_sha256 == pin.raw_day_sha256
    assert current.financial is None

    latest = tmp_path / "retry.sqlite"
    assert (
        seed_us_publication(
            latest, previous=prior, ready=current, source_key=SPLIT_CURRENT_KEY, cutoff=later
        )
        == "published"
    )
    saved = read_publication(path=latest, market="US")
    assert saved.generation.as_of == _FRI
    assert saved.generation.evaluation_time == later
    assert saved.generation.inputs["split"].descriptor["split_sha256"] == current.sha256
    assert "financial" not in saved.generation.inputs
    assert "financial" in original.generation.inputs
    assert prior.read_bytes() == original_bytes


@pytest.fixture
def jp_context_case(request, monkeypatch):
    # Freeze the SQLite seal as well as the joint job: no wall clock can admit future evidence.
    day = request.param
    received = datetime.combine(day, time(7), tzinfo=UTC)
    if day in {_MON, _TUE}:
        # Saturday/Sunday are closed; a later target must also see Monday's JP session.
        create_market = jp.market_store

        def market_with_weekend(*args, **kwargs):
            path = create_market(*args, **kwargs)
            first = _FRI + timedelta(days=1)
            entries = [(first.isoformat(), "0"), ((first + timedelta(days=1)).isoformat(), "0")]
            if day == _TUE:
                entries.append((_MON.isoformat(), "1"))
            with closing(sqlite3.connect(path)) as db, db:
                db.executemany(
                    "INSERT INTO jquants_market_calendar VALUES (?, ?)",
                    entries,
                )
                record_source_coverage(
                    db,
                    source="jquants_market_calendar",
                    coverage_key="weekend",
                    coverage_start=first.isoformat(),
                    coverage_end=entries[-1][0],
                    record_count=len(entries),
                )
            return path

        monkeypatch.setattr(jp, "market_store", market_with_weekend)

    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return datetime.combine(day, time(14, 30), tzinfo=UTC).astimezone(tz)

    monkeypatch.setattr(writer, "datetime", Clock)
    monkeypatch.setattr(jp, "_DAY", day)
    monkeypatch.setattr(jp, "_PRIOR", day - timedelta(days=7))
    monkeypatch.setattr(jp, "_RECEIVED", received)
    case = request.getfixturevalue("cli_case")
    jp._populate_listing(case.listing, day=day, received_at=received)
    return case


def _us_benchmark_roster(session):
    assets = (_asset(1, "BRK.B", "NYSE"), _asset(2, "SPY", "ARCA"), _asset(3, "SOXX"))
    preclose = datetime.combine(session, time(12 if session == _FRI else 15, 55), tzinfo=_NY)
    previous = prepare_alpaca_research_inventory(
        _receipt(*assets, received_at=preclose - timedelta(days=10))
    ).current
    current = prepare_alpaca_research_inventory(
        _receipt(*assets, received_at=preclose), previous=previous
    ).current
    return encode_current_listing_master({"US": current})


def _save_sec_recipe(store, pin, version, cutoff):
    reference = f"sec:fixed:v2:{'7' * 64}:recipe:native-fiscal-v{version}"
    evaluated = _with_finance_reference(_saved_finance(pin.target, cutoff), reference)
    packet = prepare_us_financial(pin, evaluated, prepared_at=cutoff)
    assert save_prepared_us_financial(store, packet, before_write=lambda: True) == "updated"
    return reference


@pytest.mark.parametrize(
    ("jp_context_case", "update"),
    [
        (_WED + timedelta(days=1), "finance"),
        (_WED + timedelta(days=1), "finance_rotation"),
        (_WED + timedelta(days=1), "prices"),
        (_MON, "retain"),
        (_MON, "retain_rotation"),
        (_MON, "finance"),
        (_MON, "finance_rotation"),
        (_MON, "prices"),
        (_TUE, "finance"),
        (_TUE, "prices"),
    ],
    indirect=["jp_context_case"],
)
def test_jp_uses_only_the_native_split_admitted_into_current_us(
    tmp_path, monkeypatch, jp_context_case, update
):
    store = jp_context_case.store
    session = _FRI if jp._DAY in {_MON, _TUE} else _WED
    pin = _admit_daily_split(store, session, listing_bytes=_us_benchmark_roster(session))
    first = pin.split_cutoff + timedelta(seconds=10)
    original = _save_sec_recipe(store, pin, 7, first)
    previous = read_current_us_technical(store, cutoff=first, use_prepared_financial=True)
    assert previous is not None
    assert previous.us_industry is not None
    observed = previous.us_industry
    assert (observed.previous_session, observed.latest_session) == (
        _DAYS[-2] if session == _FRI else _TUE,
        session,
    )
    name = "sec-finance-only"
    runs = tmp_path / f"{name}.sqlite"
    assert (
        seed_us_publication(
            runs, previous=None, ready=previous, source_key=SPLIT_CURRENT_KEY, cutoff=first
        )
        == "published"
    )
    before_id = read_publication(path=runs, market="US").generation.generation_id

    # A genuine prior pair, including a native US selection; not a mocked SHA.
    previous_release = LakeReleasePointer(
        release_id="previous-jp",
        manifest_key=release_manifest_key(release_id="previous-jp"),
        manifest_sha256="a" * 64,
    )
    publish_machine_generation(
        runs,
        release_id=previous_release.release_id,
        release_sha256=previous_release.manifest_sha256,
    )
    market = tmp_path / "market.sqlite"
    with closing(sqlite3.connect(market)) as db, db:
        write_lake_store_origin(
            db, LakeStoreOrigin(previous_release.release_id, previous_release.manifest_sha256)
        )
    seed_machine_current(
        store, previous_release, market=market.read_bytes(), runs=runs.read_bytes()
    )
    monkeypatch.setattr(integration, "read_machine_current", read_machine_current)

    second = first + timedelta(minutes=1)
    retained = update in {"retain", "retain_rotation"}
    updated = original if retained else _save_sec_recipe(store, pin, 8, second)
    current = _advance_split(pin) if update == "prices" else pin
    if update == "prices":
        # The latest verified wire changes, without manufacturing a new bar receipt.
        store.store_object(SPLIT_CURRENT_KEY, current.body)
    elif update in {"finance_rotation", "retain_rotation"}:
        # Acquisition may advance current after US admission, before JP generation.
        def advance_after_admission(*args, **kwargs):
            result = seed_us_publication(*args, **kwargs)
            store.store_object(SPLIT_CURRENT_KEY, _advance_split(pin).body)
            return result

        monkeypatch.setattr(integration, "seed_us_publication", advance_after_admission)
    reads_before = store.get_keys.count(SPLIT_CURRENT_KEY)
    status, notice = jp._run_cli(tmp_path, name, listing=jp_context_case.listing)
    assert status == 0
    assert notice["us_technical_publication"] == ("retained" if retained else "published")
    if retained:
        assert store.get_keys.count(SPLIT_CURRENT_KEY) - reads_before == 1
    us = read_publication(path=runs, market="US").generation
    assert (us.generation_id == before_id) == retained
    assert us.inputs["split"].descriptor["split_sha256"] == current.split_sha256
    assert us.inputs["financial"].reference == updated
    assert us.evaluation_time == (first if retained else second)
    generation = read_generation(notice["generation_id"], path=runs)
    assert generation.as_of == jp._DAY
    payload = generation.result("market_context", "market").payload
    if jp._DAY == _TUE:
        # Japan already had a Monday session to observe the Friday US close.
        assert "us_industry" not in payload
        assert "us_industry" not in generation.inputs
        return
    assert payload["us_industry"] == replace(observed, split_sha256=current.split_sha256).to_dict()
    us_context = read_generation(us.generation_id, path=runs, market="US").result(
        "market_context", "market"
    )
    assert payload["us_industry"] == us_context.payload["us_industry"]
    descriptor = generation.inputs["us_industry"].descriptor
    assert descriptor["split_sha256"] == current.split_sha256
    assert descriptor["received_at"] == observed.received_at.isoformat()
    assert observed.received_at < first < second <= generation.evaluation_time
