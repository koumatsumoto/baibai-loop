"""Production-shaped independently scheduled daily US/JP readers, with a slow SEC replay."""

from datetime import UTC, date, datetime, time, timedelta
from json import dumps
from urllib.parse import parse_qs, urlsplit
from uuid import UUID
from zoneinfo import ZoneInfo

from httpx2 import MockTransport
from tests.jobs.integration.test_listing_master_current import _Store
from tests.jobs.integration.test_us_sec_daily_wiring import _saved_finance, _with_finance_reference
from tests.jobs.integration.test_us_technical_handoff import _AUTH, _body, _preclose_test_roster
from tests.jobs.integration.test_us_technical_input import _DAYS, _FRI, _MON, _calendars

from baibai_engine.data_collection.providers.alpaca import BarsResponse
from baibai_engine.data_collection.providers.alpaca_http import AlpacaCredentials
from baibai_engine.data_collection.providers.alpaca_sip_native import save_alpaca_sip_day
from baibai_engine.machine_analysis.observations.stocks.listing_master_file import (
    decode_current_listing_master,
)
from baibai_engine.machine_analysis.screening.selection_query import read_publication
from baibai_jobs.integration.us_daily_native import prepare_alpaca_sip_day
from baibai_jobs.integration.us_daily_prices import collect_current_us_daily_prices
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
from baibai_jobs.integration.us_technical_publication import seed_us_publication

_NY = ZoneInfo("America/New_York")
_TUE = _MON + timedelta(days=1)
_WED = _TUE + timedelta(days=1)
_OPEN = {*_DAYS, _MON, _TUE, _WED}


def _admit_daily_split(store, session):
    close = datetime.combine(session, time(13 if session == _FRI else 16), tzinfo=_NY)
    cutoff = datetime.combine(session + timedelta(days=1), time(8, 43), tzinfo=_NY)
    if session == _FRI:
        cutoff += timedelta(days=2)  # Monday morning admission, actual previous Friday close.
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

    raw_receipts = collect_current_us_daily_prices(
        listing,
        _calendars(
            start=session, end=cutoff.astimezone(_NY).date(), cutoff=cutoff, open_days=tuple(_OPEN)
        )[0],
        attempt_id=UUID(int=10),
        clock=lambda: cutoff,
        transport=raw_reply,
        expected_price_session=session,
        closed_session_pin=True,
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


def test_late_prior_daily_bundle_is_still_eligible_after_latest_split_rotates(tmp_path):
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
    assert (
        read_current_us_technical(
            store,
            cutoff=second_freeze,
            previous_sha256=first.split_sha256,
            previous_financial_reference=baseline_finance.reference,
            use_prepared_financial=True,
        )
        is None
    )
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
    assert ready.technical.price_session == _MON
    assert ready.financial == second_finance
    assert ready.sha256 == second.split_sha256
    assert ready.raw_sha256 == second.raw_day_sha256
    assert store.get_keys == [CURRENT_PREPARED_US_FINANCIAL_KEY]
    result = tmp_path / "next.sqlite"
    assert (
        seed_us_publication(
            result, previous=runs, ready=ready, source_key=SPLIT_CURRENT_KEY, cutoff=third_freeze
        )
        == "published"
    )
    saved = read_publication(path=result, market="US")
    assert saved.generation.as_of == _MON
    assert saved.generation.inputs["financial"].reference == second_finance.reference
