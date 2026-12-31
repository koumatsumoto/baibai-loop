import gzip
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from hashlib import sha256
from itertools import count
from math import log
from urllib.parse import parse_qs, urlsplit
from uuid import UUID
from zoneinfo import ZoneInfo

import pytest
from httpx2 import MockTransport
from tests.engine.storage.test_r2_verified_read import Body, bind, make_store, response
from tests.helpers.alpaca_assets import SHORT_CLOSE as _CLOSE
from tests.helpers.alpaca_assets import asset as _asset
from tests.helpers.alpaca_assets import receipt as _receipt
from tests.helpers.r2_store import CheckedMemoryR2Store
from tests.jobs.integration.test_us_split_starter import _raw
from tests.jobs.integration.test_us_technical_handoff import _AUTH, _body, _provider
from tests.jobs.integration.test_us_technical_input import _CUTOFF, _DAYS

from baibai_engine.data_collection.providers.alpaca_http import AlpacaCredentials
from baibai_engine.machine_analysis.generation.query import read_research_model_inputs
from baibai_engine.machine_analysis.observations.stocks.alpaca_listing_input import (
    prepare_alpaca_research_inventory,
)
from baibai_engine.machine_analysis.observations.stocks.listing_master_file import (
    encode_current_listing_master,
)
from baibai_engine.machine_analysis.screening.selection_query import read_publication
from baibai_engine.primitives.json import encode_json
from baibai_engine.storage.objects.r2 import LakePublishError
from baibai_jobs.acquisition.us_history_boundaries import BOUNDARY_SOURCE_KEY
from baibai_jobs.integration.us_split_current import (
    SPLIT_CURRENT_KEY,
    _current,
    read_current_us_technical,
)
from baibai_jobs.integration.us_split_starter import acquire_us_split_starter
from baibai_jobs.integration.us_split_wire import encode_source
from baibai_jobs.integration.us_technical_publication import (
    read_admitted_us_industry,
    seed_us_publication,
)

NY = ZoneInfo("America/New_York")


@pytest.mark.parametrize(
    ("kind", "reads_body"),
    [("other_generation", False), ("no_etag", False), ("no_size", False), ("wrong_body", True)],
)
def test_split_recovery_read_checks_the_expected_digest_before_consuming_body(
    monkeypatch, kind, reads_body
):
    payload = b"other current generation"
    actual = sha256(payload).hexdigest()
    admitted = actual if kind in {"no_etag", "no_size"} else "0" * 64
    body = Body(payload)
    headers = response(
        body,
        ContentLength=len(payload),
        Metadata={"sha256": admitted if kind == "wrong_body" else actual},
    )
    if kind == "no_etag":
        del headers["ETag"]
    if kind == "no_size":
        del headers["ContentLength"]
    store = make_store()
    calls = bind(monkeypatch, store, headers)
    with pytest.raises(LakePublishError):
        _current(store, admitted_sha256=admitted)
    assert calls == [{"Bucket": "fixture", "Key": SPLIT_CURRENT_KEY}]
    assert body.reads == ([len(payload) + 1] if reads_body else [])
    assert body.closed


@pytest.mark.parametrize(
    "case",
    [
        "complete",
        "previous_roster",
        "older_known_current_symbol_id_changed",
        "zero",
        "missing_prior",
        "missing_current",
        "unsupported",
        "current_symbol_id_changed",
        "raw_zero",
        "raw_missing",
        "unrelated_raw_missing",
    ],
)
def test_real_closed_split_replay_exposes_opt_in_context(case, monkeypatch, tmp_path):
    prior = [_asset(1, "AAPL"), _asset(2, "SPY", "ARCA"), _asset(3, "SOXX")]
    listings = prior[:]
    if case == "unsupported":
        listings[1] = _asset(2, "SPY", "OTC")
    if case in {"current_symbol_id_changed", "older_known_current_symbol_id_changed"}:
        listings[1] = _asset(7, "SPY", "ARCA")
    previous_session = (
        _DAYS[-2] if case in {"previous_roster", "older_known_current_symbol_id_changed"} else None
    )
    observed = (
        datetime.combine(previous_session, time(17), NY)
        if previous_session is not None
        else _CLOSE - timedelta(minutes=10)
    )
    saved = prepare_alpaca_research_inventory(
        _receipt(*prior, received_at=datetime.combine(_DAYS[0], time(9), NY))
    ).current
    current = prepare_alpaca_research_inventory(
        _receipt(*listings, received_at=observed), previous=saved
    ).current
    pin = encode_current_listing_master({"US": current})
    raw = _raw(
        pin,
        zero_volume="SPY" if case == "raw_zero" else None,
        missing={"raw_missing": "SOXX", "unrelated_raw_missing": "AAPL"}.get(case),
        previous_session=previous_session,
    )
    assert not raw.day.unverified
    assert [bar.asset_id for bar in raw.day.zero_volume] == (
        [UUID(int=2)] if case == "raw_zero" else []
    )
    missing_ids = {"raw_missing": (UUID(int=3),), "unrelated_raw_missing": (UUID(int=1),)}
    assert raw.day.missing == missing_ids.get(case, ())
    synthetic = _provider([], [], [])

    def get(request):
        part = urlsplit(str(request.url))
        if part.path == "/v2/calendar":
            return synthetic.handle_request(request)
        assert part.path == "/v2/stocks/bars"
        query = parse_qs(part.query)
        assert query["feed"] == ["sip"]
        assert query["adjustment"] == ["split"]
        first, last = map(date.fromisoformat, (query["start"][0], query["end"][0]))
        groups = {}
        for symbol in query["symbols"][0].split(","):
            for day in _DAYS:
                if not first <= day <= last:
                    continue
                if symbol == "SPY" and (
                    (case == "missing_prior" and day == _DAYS[-2])
                    or (case == "missing_current" and day == _DAYS[-1])
                ):
                    continue
                price = {"SPY": 105, "SOXX": 113}.get(symbol, 100) if day == last else 100
                volume = 0 if case == "zero" and symbol == "SOXX" and day == last else 100
                groups.setdefault(symbol, []).append(
                    {
                        "t": datetime.combine(day, time.min, NY).astimezone(UTC).isoformat(),
                        "o": price,
                        "h": price,
                        "l": price,
                        "c": price,
                        "v": volume,
                    }
                )
        return _body(request, {"bars": groups, "next_page_token": None})

    step = count()
    with synthetic, MockTransport(get) as transport:
        source = acquire_us_split_starter(
            listing_bytes=pin,
            raw_day=raw,
            credentials=AlpacaCredentials(*_AUTH),
            transport=transport,
            clock=lambda: _CUTOFF + timedelta(seconds=next(step)),
            wait=lambda _: None,
        )
    assert source is not None
    wire = encode_source(source, raw=raw)
    digest = sha256(wire).hexdigest()
    store = CheckedMemoryR2Store()
    store.store_object(SPLIT_CURRENT_KEY, wire)
    result = read_current_us_technical(store, cutoff=source.cutoff_at)
    assert result is not None
    assert result.sha256 == digest
    assert result.technical.listing_session == current.slice.session
    assert not store.put_keys
    assert store.get_keys == [BOUNDARY_SOURCE_KEY, SPLIT_CURRENT_KEY]
    assert read_current_us_technical(store, cutoff=source.cutoff_at, previous_sha256=digest) is None
    assert (
        read_current_us_technical(store, cutoff=source.cutoff_at - timedelta(microseconds=1))
        is None
    )

    # The actual native publisher is the source of both readers, not another R2 read.
    def publish_and_read(name, ready, expected):
        path = tmp_path / f"{name}.sqlite"
        assert (
            seed_us_publication(
                path,
                previous=None,
                ready=ready,
                source_key=SPLIT_CURRENT_KEY,
                cutoff=source.cutoff_at,
            )
            == "published"
        )
        published = read_publication(path=path, market="US")
        assert published is not None
        context = read_research_model_inputs(
            published.generation.generation_id,
            targets=(f"us:alpaca:{UUID(int=1)}",),
            path=path,
            market="US",
        )
        assert context is not None
        assert (
            read_admitted_us_industry(path, source_key=SPLIT_CURRENT_KEY, cutoff=source.cutoff_at)
            == expected
        )
        return published.selection, context

    selection, ctx = publish_and_read("native", result, result.us_industry)
    row = ctx.result("market_context", "market")
    if result.us_industry is None:
        assert row is None
        assert "market" not in ctx.subject_plan
    else:
        observed = result.us_industry
        assert row is not None
        assert row.payload == {"us_industry": observed.to_dict()}
        assert ctx.subject_plan["market"].scope == "market"
        if case == "complete":
            for name, invalid in (
                ("unavailable", None),
                ("another-source", replace(observed, split_sha256="0" * 64)),
                ("another-session", replace(observed, latest_session=observed.previous_session)),
                (
                    "late-receipt",
                    replace(observed, received_at=source.cutoff_at + timedelta(seconds=1)),
                ),
            ):
                plain, without = publish_and_read(name, replace(result, us_industry=invalid), None)
                assert without.result("market_context", "market") is None
                assert plain.result == selection.result
                assert plain.universe_tickers == selection.universe_tickers
                assert plain.generation_id != selection.generation_id
            path = tmp_path / "native.sqlite"
            assert (
                read_admitted_us_industry(
                    path,
                    source_key=SPLIT_CURRENT_KEY,
                    cutoff=source.cutoff_at - timedelta(microseconds=1),
                )
                is None
            )
            assert (
                read_admitted_us_industry(path, source_key="wrong-source", cutoff=source.cutoff_at)
                is None
            )
            before = tuple(store.get_keys)
            store.store_object(SPLIT_CURRENT_KEY, b"broken")
            assert (
                read_admitted_us_industry(
                    path, source_key=SPLIT_CURRENT_KEY, cutoff=source.cutoff_at
                )
                == observed
            )
            # A well-formed stored market row from a different split is not this generation's evidence.
            other = replace(observed, split_sha256="0" * 64).to_dict()
            with closing(sqlite3.connect(path)) as connection, connection:
                connection.execute(
                    "UPDATE generated_model SET payload_gzip=? WHERE generation_id=? AND model_id=? AND subject=?",
                    (
                        gzip.compress(encode_json({"us_industry": other}).encode(), mtime=0),
                        ctx.generation_id,
                        "market_context",
                        "market",
                    ),
                )
            assert (
                read_admitted_us_industry(
                    path, source_key=SPLIT_CURRENT_KEY, cutoff=source.cutoff_at
                )
                is None
            )
            assert tuple(store.get_keys) == before
            assert not store.put_keys
    if case in {"raw_zero", "raw_missing", "unrelated_raw_missing"}:
        assert {model.payload["ticker"] for model in result.technical.models} == {
            "AAPL",
            "SPY",
            "SOXX",
        }
    if case in {"older_known_current_symbol_id_changed", "current_symbol_id_changed"}:
        # The current ticker routes the actual SIP records, not proof of an old identifier.
        assert any(
            row.target.instrument_id == f"us:alpaca:{UUID(int=7)}" and not row.missing_current
            for row in result.technical.rows
        )
    if case not in {
        "complete",
        "previous_roster",
        "current_symbol_id_changed",
        "older_known_current_symbol_id_changed",
        "unrelated_raw_missing",
    }:
        assert result.us_industry is None
        assert result.technical.models
        return
    proof = result.us_industry
    assert proof is not None
    assert (proof.previous_session, proof.latest_session) == _DAYS[-2:]
    assert proof.us_session_close_at == _CLOSE
    assert proof.received_at == max(
        page.response.received_at for cap in source.captures for page in cap.pages
    )
    assert _CLOSE <= proof.received_at < source.cutoff_at
    assert proof.split_sha256 == digest
    assert proof.spy_log_return_pct == pytest.approx(log(1.05) * 100)
    assert proof.soxx_log_return_pct == pytest.approx(log(1.13) * 100)
    assert proof.soxx_minus_spy_log_pp == pytest.approx(log(1.13 / 1.05) * 100)
    assert not proof.to_dict()["jp_preopen_proven"]
