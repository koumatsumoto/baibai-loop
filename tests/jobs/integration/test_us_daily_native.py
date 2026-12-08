"""Exercise the native day through the actual typed collector."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from hashlib import sha256
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import pytest
from tests.helpers.alpaca_assets import SATURDAY as _SAT
from tests.helpers.alpaca_assets import SHORT_CLOSE as _CLOSE
from tests.helpers.alpaca_assets import SHORT_SESSION as _FRI
from tests.helpers.alpaca_assets import asset as _asset
from tests.helpers.alpaca_assets import receipt as _receipt
from tests.helpers.r2_store import MemoryR2Store
from tests.jobs.integration.test_us_daily_prices import (
    _CALENDAR_ROWS,
    _calendar,
    _payload,
    _response,
)

from baibai_engine.data_collection.providers.alpaca import MAX_SYMBOLS
from baibai_engine.data_collection.providers.alpaca_sip_native import (
    PREFIX,
    AlpacaSIPDay,
    read_alpaca_sip_day,
    save_alpaca_sip_day,
)
from baibai_engine.machine_analysis.observations.stocks.alpaca_listing_input import (
    prepare_alpaca_research_inventory,
)
from baibai_engine.storage.objects.r2 import LakeCASConflict, LakePublishError
from baibai_jobs.integration.us_daily_native import prepare_alpaca_sip_day
from baibai_jobs.integration.us_daily_prices import collect_current_us_daily_prices

_KEY = f"{PREFIX}{_FRI}.json"
_ATTEMPT = UUID(int=1)


def _collect(*, failure=None, missing="", cutoff=None, scope=None, price=10.5):
    cutoff = cutoff or _CLOSE + timedelta(minutes=20)
    if scope is None:
        scope = prepare_alpaca_research_inventory(
            _receipt(*(_asset(n + 1, f"S{n:02d}") for n in range(MAX_SYMBOLS * 2 + 1)))
        ).current

    def request(url):
        query = parse_qs(urlsplit(url).query)
        assert query["feed"] == ["sip"]
        assert query["adjustment"] == ["raw"]
        assert query["start"] == query["end"] == [_FRI.isoformat()]
        symbols = query["symbols"][0].split(",")
        if failure and (failure == "all" or symbols[0] == "S20"):
            return _response({}, status=403 if failure == "all" else 503, arrived=cutoff)
        body = _payload(symbol for symbol in symbols if symbol != missing)
        for rows in body["bars"].values():
            rows[0] = {**rows[0], "c": price}
        return _response(body, arrived=cutoff)

    result = collect_current_us_daily_prices(
        scope,
        _calendar(arrived=cutoff, rows=_CALENDAR_ROWS[:1], end=_FRI),
        attempt_id=_ATTEMPT,
        clock=lambda: cutoff,
        transport=request,
        expected_price_session=_FRI,
    )
    assert result is not None
    return result


def _save_capture(store, collection):
    return save_alpaca_sip_day(store, prepare_alpaca_sip_day(collection))


def test_native_session_retains_real_short_close_and_partial_retry_never_erases_rows():
    store = MemoryR2Store()
    initial = _collect(failure="batch", missing="S00")
    saved = _save_capture(store, initial)
    assert saved is not None
    assert saved.day.closed_at == _CLOSE
    assert saved.day.session == _FRI
    assert saved.day.expected == 2 * MAX_SYMBOLS + 1
    assert len(saved.day.bars) == MAX_SYMBOLS
    assert saved.day.missing == (UUID(int=1),)
    assert saved.day.unverified == tuple(UUID(int=n) for n in range(21, 41))
    bar = saved.day.bars[0]
    assert bar.instrument_id == f"us:alpaca:{UUID(int=2)}"
    assert (bar.symbol, bar.mic, bar.close, bar.volume) == ("S01", "XNAS", Decimal("10.5"), 42)
    assert (saved.day.feed, saved.day.adjustment, saved.day.price_unit) == (
        "sip",
        "raw",
        "USD_per_share",
    )
    assert saved.sha256 == sha256(store.values[_KEY].body).hexdigest()
    assert read_alpaca_sip_day(store, session=_FRI) == saved
    assert read_alpaca_sip_day(store, session=_SAT) is None
    assert _save_capture(store, initial) == saved
    assert _save_capture(store, _collect(failure="all")) == saved
    assert store.put_keys == [_KEY]

    retry = _collect(missing="S40", cutoff=_CLOSE + timedelta(minutes=25), price=10.8)
    merged = _save_capture(store, retry)
    assert merged is not None
    assert merged.day.expected == len(merged.day.bars) == MAX_SYMBOLS * 2 + 1
    assert not merged.day.missing
    assert not merged.day.unverified
    assert merged.day.bars[-1] == saved.day.bars[-1]  # Not returned on retry, kept.
    assert merged.day.bars[0].close == Decimal("10.8")
    assert merged.sha256 != saved.sha256
    assert store.put_keys == [_KEY, _KEY]
    assert tuple(store.values) == (_KEY,)
    assert _save_capture(store, initial) == merged  # Old prices cannot replace new ones.


def test_all_unverified_or_different_listing_evidence_does_not_replace_day():
    store = MemoryR2Store()
    assert _save_capture(store, _collect(failure="all")) is None
    assert not store.put_keys
    initial = _collect()
    saved = _save_capture(store, initial)
    scope = prepare_alpaca_research_inventory(_receipt(_asset(1, "NEW"))).current
    with pytest.raises(ValueError, match="different close or asset scope"):
        _save_capture(store, _collect(scope=scope))
    with pytest.raises(ValueError, match="different close or asset scope"):
        _save_capture(store, _collect(scope=scope, failure="all"))
    assert read_alpaca_sip_day(store, session=_FRI) == saved
    assert store.put_keys == [_KEY]
    before_close = replace(initial, session_close_at=_CLOSE + timedelta(hours=1))
    with pytest.raises(ValueError, match="post-close receipts"):
        _save_capture(store, before_close)


@pytest.mark.parametrize("lost_ack", [False, True])
def test_matching_native_readback_uses_the_verified_day_and_exact_stored_digest(
    lost_ack, monkeypatch
):
    class WriteReceipt(MemoryR2Store):
        def put_file(self, *args, **options):
            result = super().put_file(*args, **options)
            if lost_ack:
                raise LakePublishError("fixture connection closed after the write")
            return result

    decoded = []
    parse = AlpacaSIPDay.model_validate_json

    def read(raw):
        decoded.append(len(raw))
        return parse(raw)

    monkeypatch.setattr(AlpacaSIPDay, "model_validate_json", read)
    store = WriteReceipt()
    day = prepare_alpaca_sip_day(_collect(failure="batch", missing="S00"))
    saved = save_alpaca_sip_day(store, day)
    assert saved is not None
    assert saved.day == day
    payload = store.values[_KEY].body
    assert saved.sha256 == sha256(payload).hexdigest()
    assert not decoded
    assert store.put_keys == [_KEY]
    assert store.get_keys == [_KEY]
    assert read_alpaca_sip_day(store, session=_FRI) == saved
    assert decoded == [len(payload)]


def test_conditional_publish_does_not_replace_concurrent_change():
    source = _collect()
    conflicting = MemoryR2Store()
    competing = _collect(cutoff=_CLOSE + timedelta(hours=1), price=10.9)
    opponent = _save_capture(conflicting, competing)
    competitor_body = conflicting.values[_KEY].body

    class Competitor(MemoryR2Store):
        def put_file(self, key, *args, **kwargs):
            self.store_object(key, competitor_body)
            return super().put_file(key, *args, **kwargs)

    replacing = Competitor()
    with pytest.raises(LakeCASConflict):
        _save_capture(replacing, source)
    assert read_alpaca_sip_day(replacing, session=_FRI) == opponent
    assert replacing.put_keys == [_KEY]
