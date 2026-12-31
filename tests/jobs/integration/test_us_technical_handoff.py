"""Exercise both private split SIP commands through a single injected read-only transport."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, time, timedelta
from hashlib import sha256
from itertools import pairwise
from urllib.parse import parse_qs, urlsplit
from uuid import UUID
from zoneinfo import ZoneInfo

import pytest
from httpx2 import ByteStream, MockTransport, Response
from tests.helpers.alpaca_assets import SHORT_CLOSE as _CLOSE
from tests.helpers.alpaca_assets import asset as _asset
from tests.helpers.alpaca_assets import receipt as _receipt
from tests.jobs.integration.test_us_technical_input import _CUTOFF, _DAYS, _FRI, _MON, _listing
from tools.experiments.us_technical_check import check_packet
from tools.experiments.us_technical_check import main as check

from baibai_engine.data_collection.providers.alpaca_calendar import CALENDAR_WINDOW_MAX_DAYS
from baibai_engine.data_collection.providers.alpaca_http import BARS_BODY_MAX_BYTES
from baibai_engine.machine_analysis.observations.stocks.alpaca_listing_input import (
    prepare_alpaca_research_inventory,
)
from baibai_engine.machine_analysis.observations.stocks.listing_master_file import (
    decode_current_listing_master,
    encode_current_listing_master,
)
from baibai_jobs.integration import source_handoff, us_daily_handoff, us_technical_handoff
from baibai_jobs.integration.us_technical_handoff import (
    TECHNICAL_CALENDAR_CHUNKS,
    TECHNICAL_PAGE_LIMIT,
    acquire_us_technical,
)

_NY = ZoneInfo("America/New_York")
_AUTH = ("fixture-paper-id", "fixture-paper-secret")
_DAILY_OPEN = (*_DAYS, _MON)


def _mixed_listing(*, listing_day=_MON):
    current = prepare_alpaca_research_inventory(
        _receipt(
            _asset(1, "BRK.B", "NYSE"),
            _asset(2, "GOOGL"),
            _asset(3, "EXT"),
            received_at=datetime.combine(listing_day, time(9), tzinfo=_NY),
        )
    ).current
    return encode_current_listing_master({"US": current})


def _body(request, data, *, status=200):
    raw = (json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n").encode()
    assert len(raw) <= BARS_BODY_MAX_BYTES
    return Response(
        status,
        request=request,
        headers={"Content-Type": "application/json", "Content-Length": str(len(raw))},
        stream=ByteStream(raw),
    )


def _provider(
    calendar_requests,
    bars_requests,
    data_pages,
    *,
    failure=None,
    no_calendar=False,
    after_bar=lambda: None,
):
    def get(request):
        parts = urlsplit(str(request.url))
        assert request.method == "GET"
        assert parts.scheme == "https"
        assert (request.headers["apca-api-key-id"], request.headers["apca-api-secret-key"]) == _AUTH
        assert request.headers["accept-encoding"] == "identity"
        opts = parse_qs(parts.query, strict_parsing=True)
        start, end = [date.fromisoformat(opts[name][0]) for name in ("start", "end")]
        if parts.path == "/v2/calendar":
            assert parts.netloc == "paper-api.alpaca.markets"
            assert opts["date_type"] == ["TRADING"]
            assert (end - start).days + 1 == CALENDAR_WINDOW_MAX_DAYS
            calendar_requests.append((start, end))
            if failure == "calendar_denied":
                return _body(request, {}, status=403)
            rows = [
                {
                    "date": day.isoformat(),
                    "open": "09:30",
                    "close": "13:00" if day == _FRI else "16:00",
                }
                for day in _DAILY_OPEN
                if start <= day <= end and not no_calendar
            ]
            return _body(request, rows)
        assert (parts.netloc, parts.path) == ("data.alpaca.markets", "/v2/stocks/bars")
        assert opts["feed"] == ["sip"]
        assert opts["adjustment"] == ["split"]
        assert opts["currency"] == ["USD"]
        assert opts["timeframe"] == ["1Day"]
        assert opts["asof"] == ["-"]
        assert opts["limit"] == [str(TECHNICAL_PAGE_LIMIT)]
        symbols = tuple(opts["symbols"][0].split(","))
        first = "page_token" not in opts
        if not first:
            assert opts["page_token"] == ["more"]
        bars_requests.append((symbols, start, end, first))
        if failure == "bars_denied":
            return _body(request, {}, status=403)
        if failure == "later_group_rate_limited" and symbols == ("GOOGL",):
            return _body(request, {}, status=429)
        expected = [
            (symbol, day)
            for symbol in symbols
            for day in _DAILY_OPEN
            if start <= day <= end
            and not (failure == "missing_last" and day == end)
            and not (
                failure == "mixed_missing"
                and (symbol == "EXT" or (symbol == "BRK.B" and day == end))
            )
        ]
        count = TECHNICAL_PAGE_LIMIT + int(failure == "oversized_page")
        values = expected[:count] if first else expected[TECHNICAL_PAGE_LIMIT:]
        by_symbol = {}
        for symbol, day in values:
            record = {
                "t": datetime.combine(day, time.min, tzinfo=_NY).astimezone(UTC).isoformat(),
                "o": 140,
                "h": 151,
                "l": 135,
                "c": 141 + day.day / 10,
                "v": 210,
            }
            by_symbol.setdefault(symbol, []).append(record)
        payload = {"bars": by_symbol, "currency": "USD"}
        if failure != "missing_terminal":
            payload["next_page_token"] = (
                "more" if first and len(expected) > TECHNICAL_PAGE_LIMIT else None
            )
        assert parts.query
        data_pages.append((symbols, len(values)))
        after_bar()
        return _body(request, payload)

    return MockTransport(get)


@pytest.fixture
def run(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("APCA_API_KEY_ID", _AUTH[0])
    monkeypatch.setenv("APCA_API_SECRET_KEY", _AUTH[1])
    monkeypatch.setenv("APCA_API_BASE_URL", "https://not-a-service.invalid")
    monkeypatch.setenv("HTTPS_PROXY", "https://not-a-proxy.invalid")
    # Small batches exercise later-group failures without a large synthetic roster.
    monkeypatch.setattr(us_technical_handoff, "MAX_SYMBOLS", 2)
    listing = tmp_path / "pin.json"
    listing.write_bytes(_mixed_listing())
    directory = tmp_path / "receipt"

    def invoke(
        *,
        expected=_FRI,
        command="acquire",
        pinned=True,
        pin_bytes=None,
        cutoff=_CUTOFF,
        sample=None,
        closed_session_pin=False,
        source="alpaca-us-technical",
        **options,
    ):
        if pin_bytes is not None:
            listing.write_bytes(pin_bytes)
        monkeypatch.setattr(us_technical_handoff, "_now", lambda: cutoff)
        calendars, bars, parts = [], [], []

        def transport(*, trust_env, retries):
            assert (trust_env, retries) == (False, 0)
            return _provider(calendars, bars, parts, **options)

        monkeypatch.setattr(us_technical_handoff, "HTTPTransport", transport)
        args = [
            command,
            "--source",
            source,
            "--directory",
            str(directory),
        ]
        if expected is not None:
            args += ["--asof", expected.isoformat()]
        if closed_session_pin:
            args += ["--closed-session-pin"]
        if pinned:
            args += ["--current-listing-master", str(listing)]
        if sample is not None:
            for selector in (sample,) if isinstance(sample, str) else sample:
                args += ["--technical-sample", selector]
        if command in {"stage", "download"}:
            args += ["--stage-id", "us-technical-private-test"]
        if command == "export":
            args += ["--since", _CUTOFF.isoformat()]
        status = source_handoff.main(args)
        output = capsys.readouterr()
        assert all(value not in output.out + output.err for value in _AUTH)
        assert "https://" not in (output.out + output.err)
        return status, output, directory, listing, calendars, bars, parts

    return invoke


def test_real_private_acquire_then_offline_check_with_calendar_chunks_and_exact_split_ranges(
    run, capsys
):
    exit_code, output, directory, listing, calendars, bars, parts = run()
    assert exit_code == 0
    assert len(calendars) < TECHNICAL_CALENDAR_CHUNKS
    assert len(calendars) > 1
    assert calendars[0][1] == _MON
    assert all(
        older_end + timedelta(days=1) == newer_start
        for (newer_start, _), (_, older_end) in pairwise(calendars)
    )
    assert bars == [
        (("BRK.B", "EXT"), _DAYS[0], _FRI, True),
        (("BRK.B", "EXT"), _DAYS[0], _FRI, False),
        (("GOOGL",), _DAYS[0], _FRI, True),
    ]
    assert [rows for _, rows in parts] == [TECHNICAL_PAGE_LIMIT, 6, len(_DAYS)]
    assert json.loads(output.out) == {
        "asof": _FRI.isoformat(),
        "batches": 2,
        "source": "alpaca-us-technical",
        "status": "complete",
        "targets": 3,
    }
    assert directory.stat().st_mode & 0o077 == 0
    assert not list(directory.rglob("*.sqlite*"))
    assert not list(directory.parent.glob(".us-tech-*"))
    assert all(
        path.stat().st_size <= BARS_BODY_MAX_BYTES for path in directory.rglob("page-*.json")
    )
    assert check(["--packet", str(directory), "--current-listing-master", str(listing)]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "listing_session": _MON.isoformat(),
        "models": 3,
        "technical_discovery": {"matched": 3, "not_matched": 0, "unavailable": 0},
        "price_session": _FRI.isoformat(),
        "status": "admitted",
    }


def _alpaca_research_pin(*, with_old_history=True):
    late = _CLOSE + timedelta(minutes=10)
    latest = (_asset(1, "AAPL"), _asset(3, "REUSE", "NYSE", tradable=False))
    previous = None
    if with_old_history:
        previous = prepare_alpaca_research_inventory(
            _receipt(
                _asset(1, "AAPL"),
                _asset(2, "REUSE", "NYSE"),
                received_at=datetime.combine(_DAYS[0], time(11), tzinfo=_NY),
            )
        ).current
    changed = prepare_alpaca_research_inventory(
        _receipt(*latest, received_at=late), previous=previous
    ).current
    monday = prepare_alpaca_research_inventory(
        _receipt(*latest, received_at=_CUTOFF - timedelta(minutes=1)), previous=changed
    ).current
    assert monday.rakuten is monday.nasdaq_directories is None
    return encode_current_listing_master({"US": monday})


@pytest.mark.parametrize("after_next_close", [False, True])
def test_current_alpaca_pin_reaches_existing_split_and_offline_l2(run, capsys, after_next_close):
    price_session = _MON if after_next_close else _FRI
    cutoff = datetime(2026, 11, 30, 21, 30, tzinfo=UTC) if after_next_close else _CUTOFF
    exit_code, output, packet, listing, _, bars, _ = run(
        pin_bytes=_alpaca_research_pin(), expected=price_session, cutoff=cutoff
    )
    assert exit_code == 0
    assert json.loads(output.out)["status"] == "complete"
    expected_start = _DAYS[1] if after_next_close else _DAYS[0]
    expected_queries = [
        (("AAPL", "REUSE"), expected_start, price_session, True),
        (("AAPL", "REUSE"), expected_start, price_session, False),
    ]
    assert bars == expected_queries
    assert check(["--packet", str(packet), "--current-listing-master", str(listing)]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "listing_session": _MON.isoformat(),
        "models": 2,
        "technical_discovery": (
            {"matched": 0, "not_matched": 2, "unavailable": 0}
            if after_next_close
            else {"matched": 2, "not_matched": 0, "unavailable": 0}
        ),
        "price_session": price_session.isoformat(),
        "status": "admitted",
    }
    observed = check_packet(packet, listing)
    assert observed is not None
    if after_next_close:
        assert observed.candidate_targets() == ()  # The verified universe has no matches.
    else:
        assert {target.listing_key[1] for target in observed.candidate_targets()} == {
            "AAPL",
            "REUSE",
        }
    stable = observed.models[0]
    assert stable.subject == f"us:alpaca:{UUID(int=1)}"
    assert stable.payload["history_scope_start"] == expected_start.isoformat()
    assert stable.payload["price_source"] == "alpaca_sip_daily_split"
    if after_next_close:
        new = observed.models[1]
        assert new.subject == f"us:alpaca:{UUID(int=3)}"
        assert new.payload["ticker"] == "REUSE"
        assert new.payload["primary_mic"] == "XNYS"
        # SIP series is by literal ticker, not evidence that earlier bars belong
        # to the current issuer or to the current asset UUID.
        assert new.payload["bar_count"] == len(_DAYS)
        assert new.payload["history_scope_start"] == expected_start.isoformat()
        assert new.payload["moving_averages"]["sma_20bar"]["status"] == "available"


@pytest.mark.parametrize(
    ("mic", "number", "session", "from_day", "class_counts"),
    [
        ("XNAS", 1, _FRI, _DAYS[0], {"matched": 1, "not_matched": 0, "unavailable": 0}),
        ("XNYS", 3, _MON, _DAYS[1], {"matched": 0, "not_matched": 1, "unavailable": 0}),
        ("XNYS", 3, _FRI, _DAYS[0], {"matched": 1, "not_matched": 0, "unavailable": 0}),
    ],
)
def test_actual_trial_preserves_full_pin_and_never_admits_as_full(
    run, capsys, mic, number, session, from_day, class_counts
):
    original = _alpaca_research_pin()
    selector = f"{mic}={UUID(int=number)}"
    status, output, packet, listing, _, bars, _ = run(
        pin_bytes=original,
        cutoff=_CUTOFF if session == _FRI else datetime(2026, 11, 30, 21, 30, tzinfo=UTC),
        expected=session,
        sample=selector,
    )
    assert status == 0
    assert json.loads(output.out) == {
        "source": "alpaca-us-technical",
        "status": "trial_complete",
        "asof": session.isoformat(),
        "targets": 1,
        "batches": 1,
    }
    symbol = "AAPL" if number == 1 else "REUSE"
    assert bars == [((symbol,), from_day, session, True)]
    assert listing.read_bytes() == original
    assert len(decode_current_listing_master(original)["US"].slice.rows) == 2
    receipt = packet / "result.json"
    manifest = json.loads(receipt.read_bytes())
    assert manifest["technical_sample"] == selector
    assert manifest["listing_master_sha256"] == sha256(original).hexdigest()
    paths = {path: path.read_bytes() for path in packet.rglob("*") if path.is_file()}
    args = ["--packet", str(packet), "--current-listing-master", str(listing)]
    with pytest.raises(ValueError, match="packet fields"):
        check_packet(packet, listing)
    assert check(args) == 2
    assert check([*args, "--technical-sample", f"XASE={UUID(int=number)}"]) == 2
    assert check([*args, "--technical-sample", selector, "--technical-sample", selector]) == 2
    capsys.readouterr()
    assert check([*args, "--technical-sample", selector]) == 0
    checked = capsys.readouterr()
    assert json.loads(checked.out) == {
        "listing_session": _MON.isoformat(),
        "price_session": session.isoformat(),
        "status": "trial_admitted",
        "models": 1,
        "technical_discovery": class_counts,
    }
    assert symbol not in checked.out
    assert str(UUID(int=number)) not in checked.out
    assert paths == {path: path.read_bytes() for path in packet.rglob("*") if path.is_file()}
    # A one-symbol trial cannot be promoted to full admission by editing its flag.
    del manifest["technical_sample"]
    receipt.write_text(json.dumps(manifest), encoding="utf8")
    assert check(args) == 2


@pytest.mark.parametrize(
    ("sample", "source", "code"),
    [
        (f"XNYS={UUID(int=1)}", "alpaca-us-technical", 1),
        (f"XNAS={UUID(int=999)}", "alpaca-us-technical", 1),
        ("XNAS=not-a-uuid", "alpaca-us-technical", 1),
        ((f"XNAS={UUID(int=1)}",) * 2, "alpaca-us-technical", 1),
        (f"XNAS={UUID(int=1)}", "alpaca-us-daily", 1),
    ],
)
def test_trial_rejects_wrong_scope_or_source_before_any_bars(run, sample, source, code):
    status, _, packet, listing, _, bars, _ = run(
        pin_bytes=_alpaca_research_pin(), sample=sample, source=source
    )
    assert status == code
    assert not bars
    assert not packet.exists()
    assert listing.read_bytes() == _alpaca_research_pin()


def test_postclose_target_snapshot_can_request_literal_split_history(run):
    exit_code, output, packet, listing, _, bars, _ = run(
        pin_bytes=_alpaca_research_pin(with_old_history=False),
    )
    assert exit_code == 0
    assert json.loads(output.out)["status"] == "complete"
    assert [query[0] for query in bars] == [("AAPL", "REUSE"), ("AAPL", "REUSE")]
    result = check_packet(packet, listing)
    assert result is not None
    assert result.price_session == _FRI
    assert result.listing_session == _MON
    assert [row.target.listing_key[1] for row in result.rows] == ["AAPL", "REUSE"]


@pytest.mark.parametrize(
    "failure",
    ["calendar_denied", "bars_denied", "missing_latest", "missing_terminal", "oversized_page"],
)
def test_no_packet_when_an_authoritative_chain_is_not_complete(run, failure):
    exit_code, output, directory, _, calendars, bars, _ = run(
        failure="missing_last" if failure == "missing_latest" else failure
    )
    assert exit_code == 1
    assert not directory.exists()
    assert not list(directory.parent.glob(".us-tech-*"))
    if failure == "calendar_denied":
        assert len(calendars) == 1
        assert not bars
        assert json.loads(output.out)["status"] == "calendar_unavailable"
    elif failure == "missing_latest":
        assert len(bars) == 3  # An empty first group cannot decide whether another group has bars.
        assert json.loads(output.out) == {
            "source": "alpaca-us-technical",
            "status": "no_current_prices",
            "asof": _FRI.isoformat(),
            "missing_current": 3,
        }
    else:
        assert len(bars) == 1
        assert json.loads(output.out)["status"] == "incomplete"


def test_full_split_admits_observed_peer_not_old_or_absent_prices(run, capsys):
    status, output, packet, listing, _, _, _ = run(failure="mixed_missing")
    assert status == 0
    assert json.loads(output.out)["missing_current"] == 2
    result = check_packet(packet, listing)
    assert result is not None
    assert [model.payload["ticker"] for model in result.models] == ["GOOGL"]
    assert {(target.listing_key, target.instrument_id) for target in result.missing_current} == {
        (("XNYS", "BRK.B"), f"us:alpaca:{UUID(int=1)}"),
        (("XNAS", "EXT"), f"us:alpaca:{UUID(int=3)}"),
    }
    assert check(["--packet", str(packet), "--current-listing-master", str(listing)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["models"] == 1
    assert report["missing_current"] == 2
    assert report["technical_discovery"] == {"matched": 1, "not_matched": 0, "unavailable": 2}


def _preclose_test_roster(pinned_at):
    assets = (_asset(1, "AAPL"), _asset(2, "BRK.B", "NYSE"), _asset(3, "EXT"))
    prior = prepare_alpaca_research_inventory(
        _receipt(*assets, received_at=datetime.combine(_DAYS[0], time(9), tzinfo=_NY))
    ).current
    current = prepare_alpaca_research_inventory(
        _receipt(*assets, received_at=pinned_at), previous=prior
    ).current
    return encode_current_listing_master({"US": current})


@pytest.mark.parametrize("pin_minutes", [-5, 0, 5])
def test_full_packet_produces_candidates_for_actual_prices_independent_of_roster_clock(
    run, capsys, pin_minutes
):
    pinned_at = _CLOSE + timedelta(minutes=pin_minutes)
    pin_bytes = _preclose_test_roster(pinned_at)
    cutoff = datetime.combine(_FRI + timedelta(days=1), time(14), tzinfo=UTC)
    status, _, packet, listing, _, _, _ = run(
        pin_bytes=pin_bytes, cutoff=cutoff, failure="mixed_missing"
    )
    assert status == 0
    result = check_packet(packet, listing)
    assert result is not None
    assert result.closed_at == _CLOSE
    assert result.cutoff_at == cutoff
    assert result.listing_received_at == pinned_at
    assert result.listing_sha256 == sha256(pin_bytes).hexdigest()
    assert result.price_session == result.listing_session == _FRI
    (target,) = result.candidate_targets()
    assert target.listing_key == ("XNAS", "AAPL")
    assert target.instrument_id == f"us:alpaca:{UUID(int=1)}"
    assert [
        (row.target.instrument_id, row.technical.state, row.missing_current) for row in result.rows
    ] == [
        (f"us:alpaca:{UUID(int=1)}", "matched", False),
        (f"us:alpaca:{UUID(int=2)}", "unavailable", True),
        (f"us:alpaca:{UUID(int=3)}", "unavailable", True),
    ]
    assert check(["--packet", str(packet), "--current-listing-master", str(listing)]) == 0
    reply = capsys.readouterr().out
    assert json.loads(reply)["technical_discovery"] == {
        "matched": 1,
        "not_matched": 0,
        "unavailable": 2,
    }
    assert str(UUID(int=1)) not in reply
    assert "AAPL" not in reply


@pytest.mark.parametrize("weekday", [False, True])
def test_closed_session_packet_replay_still_requires_its_original_request_mode(
    run, capsys, weekday
):
    cutoff = (
        _CUTOFF if weekday else datetime.combine(_FRI + timedelta(days=1), time(14), tzinfo=UTC)
    )
    pin_bytes = _preclose_test_roster(_CLOSE - timedelta(minutes=5))
    status, _, packet, listing, _, bars, _ = run(
        pin_bytes=pin_bytes, cutoff=cutoff, closed_session_pin=True, failure="mixed_missing"
    )
    assert status == 0
    assert all(end == _FRI for _, _, end, _ in bars)
    result = check_packet(packet, listing, closed_session_pin=True)
    assert result is not None
    (candidate,) = result.candidate_targets()
    assert candidate.listing_key == ("XNAS", "AAPL")
    assert candidate.instrument_id == f"us:alpaca:{UUID(int=1)}"
    assert result.closed_at == _CLOSE
    command = ["--packet", str(packet), "--current-listing-master", str(listing)]
    assert check([*command, "--closed-session-pin"]) == 0
    report = capsys.readouterr()
    assert "AAPL" not in report.out + report.err
    assert check(command) == 2
    capsys.readouterr()

    receipt = packet / "result.json"
    manifest = json.loads(receipt.read_bytes())
    assert manifest.pop("closed_session_pin") is True
    receipt.write_text(json.dumps(manifest), encoding="utf8")
    if not weekday:
        # Saturday's ordinary scope is also valid; the cached request still
        # belongs to its original mode.
        with pytest.raises(ValueError, match="fixed technical attempt"):
            check_packet(packet, listing)


@pytest.mark.parametrize(
    ("pinned_at", "asof", "success"),
    [
        (_CLOSE, _FRI, True),
        (_CLOSE + timedelta(minutes=5), _FRI, True),
        (_CUTOFF - timedelta(minutes=1), _FRI, True),
        (_CLOSE - timedelta(minutes=5), _MON, False),
    ],
)
def test_explicit_closed_session_does_not_require_preclose_targets(run, pinned_at, asof, success):
    status, output, packet, listing, _, bars, _ = run(
        pin_bytes=_preclose_test_roster(pinned_at), expected=asof, closed_session_pin=True
    )
    assert status == int(not success)
    assert json.loads(output.out)["status"] == ("complete" if success else "session_unavailable")
    if success:
        assert {query[2] for query in bars} == {_FRI}
        result = check_packet(packet, listing, closed_session_pin=True)
        assert result is not None
        assert result.closed_at == _CLOSE
        assert result.listing_received_at == pinned_at
    else:
        assert not bars
        assert not packet.exists()


@pytest.mark.parametrize(
    "kwargs",
    [{"expected": None}, {"sample": f"XNAS={UUID(int=1)}"}, {"source": "alpaca-us-daily"}],
)
def test_closed_session_cannot_retarget_another_acquisition(run, kwargs):
    status, _, packet, _, calendars, bars, _ = run(closed_session_pin=True, **kwargs)
    assert status == 1
    assert not calendars
    assert not bars
    assert not packet.exists()


def test_trial_without_current_price_still_has_no_packet(run):
    selector = f"XNAS={UUID(int=1)}"
    status, output, packet, _, _, _, _ = run(
        pin_bytes=_alpaca_research_pin(), sample=selector, failure="missing_last"
    )
    assert status == 1
    assert json.loads(output.out)["status"] == "incomplete"
    assert not packet.exists()


def test_later_group_rate_limit_does_not_publish_earlier_completed_group(run):
    status, output, directory, listing, _, bars, _ = run(failure="later_group_rate_limited")
    assert [(symbols, first_page) for symbols, _, _, first_page in bars] == [
        (("BRK.B", "EXT"), True),
        (("BRK.B", "EXT"), False),
        (("GOOGL",), True),
    ]
    assert status == 1
    assert json.loads(output.out)["status"] == "incomplete"
    assert set(directory.parent.iterdir()) == {listing}


def test_mismatched_session_and_known_insufficient_calendar_never_request_prices(run):
    exit_code, output, directory, _, _, bars, _ = run(expected=_MON)
    assert exit_code == 1
    assert json.loads(output.out)["status"] == "session_unavailable"
    assert not directory.exists()
    assert not bars
    exit_code, output, directory, _, calendars, bars, _ = run(no_calendar=True)
    assert exit_code == 1
    assert json.loads(output.out)["status"] == "calendar_unavailable"
    assert len(calendars) == TECHNICAL_CALENDAR_CHUNKS
    assert not bars
    assert not directory.exists()


@pytest.mark.parametrize(
    ("command", "pinned"),
    [
        ("stage", True),
        ("export", True),
        ("download", True),
        ("replay-copy", True),
        ("acquire", False),
    ],
)
def test_split_packet_is_only_reachable_by_pinned_acquire(
    run, command, pinned, tmp_path, monkeypatch
):
    def unexpected_io(*args, **kwargs):
        pytest.fail("private technical acquisition must not touch a handoff store or database")

    monkeypatch.setattr(source_handoff, "Boto3R2Store", unexpected_io)
    monkeypatch.setattr(source_handoff, "replay_jpx_handoff", unexpected_io)
    monkeypatch.setattr(source_handoff, "_export", unexpected_io)
    actions_out = tmp_path / "actions-output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(actions_out))
    exit_code, output, directory, _, calendars, bars, _ = run(command=command, pinned=pinned)
    assert exit_code == 1
    assert output.err == "source handoff failed: ValueError\n"
    assert not directory.exists()
    assert not actions_out.exists()
    assert not calendars
    assert not bars


def test_acquisition_crossing_new_york_close_cannot_relabel_an_older_series(tmp_path):
    listing, directory = tmp_path / "pin.json", tmp_path / "receipt"
    listing.write_bytes(_mixed_listing())
    now = datetime.combine(_MON, time(20, 59), tzinfo=UTC)
    calendars, bars, parts = [], [], []

    def after_bar():
        nonlocal now
        now += timedelta(minutes=1)

    summary = acquire_us_technical(
        listing_master=listing,
        directory=directory,
        expected_session=_FRI,
        credentials=us_technical_handoff.AlpacaCredentials(*_AUTH),
        transport=_provider(calendars, bars, parts, after_bar=after_bar),
        clock=lambda: now,
    )
    assert summary["status"] == "session_changed"
    assert all(end == _FRI for _, _, end, _ in bars)
    assert not directory.exists()
    assert not list(directory.parent.glob(".us-tech-*"))


def test_weekend_receives_previous_confirmed_short_session_without_a_weekend_bar(tmp_path):
    listing, directory = tmp_path / "pin.json", tmp_path / "receipt"
    listing.write_bytes(_mixed_listing(listing_day=_FRI))
    saturday = _FRI + timedelta(days=1)
    now = datetime.combine(saturday, time(14), tzinfo=UTC)
    calendars, bars, parts = [], [], []
    summary = acquire_us_technical(
        listing_master=listing,
        directory=directory,
        expected_session=_FRI,
        credentials=us_technical_handoff.AlpacaCredentials(*_AUTH),
        transport=_provider(calendars, bars, parts),
        clock=lambda: now,
    )
    assert summary["status"] == "complete"
    assert calendars[0][1] == saturday
    assert all(end == _FRI for _, _, end, _ in bars)
    assert check(["--packet", str(directory), "--current-listing-master", str(listing)]) == 0


@pytest.mark.parametrize(
    ("acquire", "source"),
    [
        (us_daily_handoff.acquire_us_daily, "alpaca-us-daily"),
        (acquire_us_technical, "alpaca-us-technical"),
    ],
)
def test_old_broker_pin_is_only_for_saved_evidence_not_new_acquisition(tmp_path, acquire, source):
    listing, directory = tmp_path / "pin.json", tmp_path / "receipt"
    old = _listing(second=True)
    listing.write_bytes(old)

    def unexpected(request):
        pytest.fail("a legacy private pin must not request even the live calendar")

    with MockTransport(unexpected) as transport:
        result = acquire(
            listing_master=listing,
            directory=directory,
            expected_session=_FRI,
            credentials=us_technical_handoff.AlpacaCredentials(*_AUTH),
            transport=transport,
            clock=lambda: _CUTOFF,
        )
    assert result == {"source": source, "status": "scope_unavailable"}
    assert not directory.exists()
    assert listing.read_bytes() == old
