from __future__ import annotations

import gzip
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from httpx2 import ByteStream, MockTransport, Request, Response
from tests.helpers.us_research_admission import make_current_us, observe_alpaca_us
from tests.jobs.integration.test_us_daily_plan import (
    _CUTOFF,
    _ESTABLISHED,
    _FRI,
    _MON,
    _attach,
    _store,
)
from tests.jobs.integration.test_us_daily_prices import _CALENDAR_ROWS, _payload
from tests.tools.test_us_research_report import _draft, _write
from tools.experiments.us_research_mvp import _adjacent_loader, _fixed_alpaca_capture
from tools.experiments.us_research_report import _calendar_proof, _daily_close_proof
from tools.experiments.us_research_report import main as research_cli

from baibai_engine.data_collection.providers.alpaca_calendar import CALENDAR_URL
from baibai_engine.investment_judgment.us_proposal import sip_daily_close_fields
from baibai_engine.investment_judgment.us_research_admission import require_us_research_listing
from baibai_engine.machine_analysis.observations.prices.alpaca_normalization import (
    normalize_alpaca_daily_bars,
)
from baibai_engine.machine_analysis.observations.stocks.listing_master_file import (
    encode_current_listing_master,
    read_local_listing_master,
)
from baibai_engine.storage.paths import APPLICATION_DB_PATH
from baibai_engine.storage.sqlite.application.write import initialize_database
from baibai_jobs.integration import source_handoff, us_daily_handoff
from baibai_web.materialize import export_read_models

_PAPER_AUTH = ("fixture-paper-id", "fixture-paper-secret")
_ENV = {
    "APCA_API_KEY_ID": _PAPER_AUTH[0],
    "APCA_API_SECRET_KEY": _PAPER_AUTH[1],
}
_PRIVATE_HEADER = "test-only-unshareable-header"
_SATURDAY_SLOT = datetime(2026, 11, 28, 7, 43, tzinfo=UTC)  # 16:43 JST, 02:43 NY


def _whole(request, value, *, status=200, fields=None, reported_request=None):
    body = json.dumps(value, separators=(",", ":")).encode()
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "Content-Length": str(len(body)),
        "Set-Cookie": _PRIVATE_HEADER,
    } | (fields or {})
    return Response(
        status, request=reported_request or request, headers=headers, stream=ByteStream(body)
    )


@pytest.fixture
def invoke(tmp_path, monkeypatch, capsys):
    for name, value in _ENV.items():
        monkeypatch.setenv(name, value)
    for name in ("APCA_PAPER_API_KEY_ID", "APCA_PAPER_API_SECRET_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("APCA_API_BASE_URL", "https://not-the-owner.invalid")
    monkeypatch.setenv("HTTPS_PROXY", "https://untrusted-proxy.invalid")
    pinned = tmp_path / "current.json"
    pinned.write_bytes(encode_current_listing_master({"US": _attach(_store())}))
    directory = tmp_path / "acquire-output"
    monkeypatch.setattr(us_daily_handoff, "_now", lambda: _CUTOFF)

    def run(handler, *, expected=_FRI, command="acquire", current=None):
        if current is not None:
            pinned.write_bytes(encode_current_listing_master({"US": current}))
        calls = []

        def checked(request):
            parts = urlsplit(str(request.url))
            assert request.method == "GET"
            assert request.headers["accept-encoding"] == "identity"
            assert (parts.scheme, parts.netloc, parts.path) in (
                ("https", "paper-api.alpaca.markets", "/v2/calendar"),
                ("https", "data.alpaca.markets", "/v2/stocks/bars"),
            )
            assert (
                request.headers["APCA-API-KEY-ID"],
                request.headers["APCA-API-SECRET-KEY"],
            ) == _PAPER_AUTH
            calls.append(request)
            return handler(request)

        def transport(*, trust_env, retries) -> MockTransport:
            assert (trust_env, retries) == (False, 0)
            return MockTransport(checked)

        monkeypatch.setattr(us_daily_handoff, "HTTPTransport", transport)
        result = source_handoff.main(
            [
                command,
                "--source",
                "alpaca-us-daily",
                *(["--asof", expected.isoformat()] if expected is not None else []),
                "--current-listing-master",
                str(pinned),
                "--directory",
                str(directory),
            ]
        )
        output = capsys.readouterr()
        assert all(t not in output.out + output.err for t in (*_ENV.values(), _PRIVATE_HEADER))
        assert "https://" not in (output.out + output.err)
        return result, output, calls, directory, pinned

    return run


def _calendar_only(request):
    assert urlsplit(str(request.url)).path == "/v2/calendar"
    return _whole(request, _CALENDAR_ROWS)


@pytest.mark.parametrize(("venue", "ticker"), [("XNYS", "BRK.B"), ("XNAS", "GOOG")])
def test_existing_handoff_entrypoint_replays_exact_one_date_terminal_native_packet(
    invoke, tmp_path, capsys, venue, ticker
):
    first_bar = True

    def get(request):
        nonlocal first_bar
        parts = urlsplit(str(request.url))
        query = parse_qs(parts.query)
        if parts.path == "/v2/calendar":
            assert query == {
                "start": [(_MON - timedelta(days=7)).isoformat()],
                "end": [_MON.isoformat()],
                "date_type": ["TRADING"],
            }
            return _calendar_only(request)
        assert query["start"] == query["end"] == [_FRI.isoformat()]
        assert (query["feed"], query["adjustment"], query["asof"], query["currency"]) == (
            ["sip"],
            ["raw"],
            ["-"],
            ["USD"],
        )
        symbols = query["symbols"][0].split(",")
        if first_bar:
            first_bar = False
            return _whole(request, _payload(symbols[:7], next_page="exact_cursor"))
        if "page_token" in query:
            assert query["page_token"] == ["exact_cursor"]
            return _whole(request, _payload(symbols[7:]))
        return _whole(request, _payload(symbols))

    assets = tuple(
        (("XNYS" if symbol == "BRK.B" else "XNAS", symbol), number)
        for number, symbol in enumerate(_ESTABLISHED, start=1)
    )
    prior = observe_alpaca_us(assets, at=_CUTOFF - timedelta(days=3))
    current = observe_alpaca_us(assets, at=_CUTOFF - timedelta(minutes=1), previous=prior)
    code, output, calls, directory, pinned = invoke(get, current=current)
    assert code == 0
    assert output.err == ""
    assert len(calls) == 5
    summary = json.loads(output.out)
    assert summary["status"] == "complete"
    assert summary["received"] == summary["expected"] == 42
    assert summary["listing_master_sha256"] == sha256(pinned.read_bytes()).hexdigest()
    assert not list(directory.rglob("*.sqlite*"))
    assert directory.stat().st_mode & 0o077 == 0
    report = json.loads((directory / "result.json").read_text())
    calendar = _calendar_proof(directory / report["calendar"])
    assert calendar.session(_FRI).shortened is True
    assert calendar.received_at == _CUTOFF
    for batch in report["batches"]:
        manifest = directory / batch["proof"]
        assert batch["proof_sha256"] == sha256(manifest.read_bytes()).hexdigest()
        spec = json.loads(manifest.read_text())
        assert spec["start"] == spec["end"] == _FRI.isoformat()
        for page in spec["pages"]:
            assert page["request_url"] == page["response_url"]
            assert page["headers"].keys() == {"content-length", "content-type"}
            assert (
                page["sha256"] == sha256((manifest.parent / page["file"]).read_bytes()).hexdigest()
            )
        assert (
            json.loads((manifest.parent / spec["pages"][-1]["file"]).read_bytes())[
                "next_page_token"
            ]
            is None
        )
        fixed = _fixed_alpaca_capture(
            spec,
            tuple(spec["symbols"]),
            _adjacent_loader(manifest),
            _CUTOFF,
            adjustment="raw",
            feed="sip",
        )
        assert not isinstance(fixed, str)
        assert len(normalize_alpaca_daily_bars(fixed)) == batch["expected"]
        if ticker in spec["symbols"]:
            _app_roundtrip(
                tmp_path, capsys, pinned, manifest, calendar, fixed, venue=venue, ticker=ticker
            )


@pytest.mark.parametrize("venue", ["XASE", "ARCX", "BATS", "TXSE"])
@pytest.mark.parametrize(
    ("acquired_at", "wire_end"),
    [
        (_CUTOFF, _FRI.isoformat()),
        (datetime(2026, 11, 27, 18, 16, tzinfo=UTC), "2026-11-27T18:00:00Z"),
    ],
    ids=("fully-aged-date", "short-session-same-day"),
)
def test_additional_primary_venue_requires_its_generated_daily_handoff(
    invoke, tmp_path, capsys, monkeypatch, venue, acquired_at, wire_end
):
    ticker = "SYNTH"
    assets = (((venue, ticker), 1),)
    prior = observe_alpaca_us(assets, at=acquired_at - timedelta(days=3))
    current = observe_alpaca_us(assets, at=acquired_at - timedelta(minutes=1), previous=prior)
    monkeypatch.setattr(us_daily_handoff, "_now", lambda: acquired_at)

    def receive(request):
        parts = urlsplit(str(request.url))
        query = parse_qs(parts.query)
        if parts.path == "/v2/calendar":
            return _whole(
                request, [row for row in _CALENDAR_ROWS if row["date"] <= query["end"][0]]
            )
        assert (query["symbols"], query["feed"], query["adjustment"], query["asof"]) == (
            [ticker],
            ["sip"],
            ["raw"],
            ["-"],
        )
        assert query["start"] == [_FRI.isoformat()]
        if query["end"] == [_FRI.isoformat()] and wire_end != _FRI.isoformat():
            return _whole(
                request,
                {"message": "subscription does not permit querying recent SIP data"},
                status=403,
            )
        assert query["end"] == [wire_end]
        return _whole(request, _payload((ticker,)))

    code, _, calls, directory, pinned = invoke(receive, current=current)
    assert code == 0
    assert len(calls) == 2
    manifest = directory / "batch-001/capture.json"
    calendar = _calendar_proof(directory / "calendar.json")
    spec = json.loads(manifest.read_bytes())
    assert spec["start"] == spec["end"] == _FRI.isoformat()
    wire_end_at = datetime.fromisoformat(wire_end) if "T" in wire_end else None
    assert spec.get("end_at") == (wire_end_at.isoformat() if wire_end_at is not None else None)
    fixed, committed = _daily_close_proof(
        SimpleNamespace(
            expected_session_et=_FRI,
            session_close_at=calendar.session(_FRI).close_at,
            cutoff_at=acquired_at,
        ),
        manifest,
    )
    assert fixed.query.end_at == wire_end_at
    assert committed
    _app_roundtrip(
        tmp_path,
        capsys,
        pinned,
        manifest,
        calendar,
        fixed,
        venue=venue,
        ticker=ticker,
        acquired_at=acquired_at,
    )


def test_direct_handoff_does_not_fetch_sip_before_the_verified_close_plus_delay(
    invoke, monkeypatch
):
    # The shortened session closed at 13:00 ET, not the ordinary 16:00.
    now = datetime(2026, 11, 27, 18, 15, 59, tzinfo=UTC)
    monkeypatch.setattr(us_daily_handoff, "_now", lambda: now)
    assets = ((("XNYS", "SYNTH"), 1),)
    current = observe_alpaca_us(assets, at=now - timedelta(hours=3))

    def receive(request):
        assert urlsplit(str(request.url)).path == "/v2/calendar"
        return _whole(request, _CALENDAR_ROWS[:1])

    code, output, calls, directory, _ = invoke(receive, current=current)
    assert code == 1
    assert len(calls) == 1
    assert json.loads(output.out)["status"] == "pending_historical_sip"
    assert not directory.exists()


def test_direct_handoff_freezes_end_after_receiving_the_calendar_and_across_pages(
    invoke, monkeypatch
):
    now = datetime(2026, 11, 30, 21, 16, 28, tzinfo=UTC)
    monkeypatch.setattr(us_daily_handoff, "_now", lambda: now)
    assets = ((("XNAS", "GOOGL"), 1), (("XNYS", "SYNTH"), 2))
    current = observe_alpaca_us(assets, at=now - timedelta(hours=3))
    ends = []

    def receive(request):
        nonlocal now
        parts = urlsplit(str(request.url))
        if parts.path == "/v2/calendar":
            now += timedelta(seconds=2)
            return _calendar_only(request)
        query = parse_qs(parts.query)
        assert query["start"] == [_MON.isoformat()]
        ends.extend(query["end"])
        now += timedelta(seconds=10)
        if "page_token" not in query:
            return _whole(request, _payload(("GOOGL",), day=_MON, next_page="page-2"))
        assert query["page_token"] == ["page-2"]
        return _whole(request, _payload(("SYNTH",), day=_MON))

    code, output, calls, directory, _ = invoke(receive, expected=_MON, current=current)
    assert code == 0
    assert len(calls) == 3
    assert ends == ["2026-11-30T21:00:30Z"] * 2
    assert json.loads(output.out)["asof"] == _MON.isoformat()
    assert json.loads(output.out)["received"] == 2
    manifest = directory / "batch-001/capture.json"
    spec = json.loads(manifest.read_bytes())
    assert spec["start"] == spec["end"] == _MON.isoformat()
    assert spec["end_at"] == "2026-11-30T21:00:30+00:00"


def _app_roundtrip(
    tmp_path, capsys, pinned, manifest, calendar, fixed, *, venue, ticker, acquired_at=_CUTOFF
):
    # Use the native files at the same real CLI stages as an operator.
    def when(minutes):
        return (acquired_at + timedelta(minutes=minutes)).isoformat()

    raw = _draft(ticker=ticker)
    raw.pop("iex_band")
    direct_close = raw.pop("official_close")
    raw.update(
        venue=venue,
        cutoff_at=when(0),
        prepared_at=when(1),
        calendar_source_url=CALENDAR_URL,
        daily_close=sip_daily_close_fields(
            fixed,
            ticker=ticker,
            session_et=_FRI,
            session_close_at=calendar.session(_FRI).close_at,
            cutoff_at=acquired_at,
        ),
    )
    daily_only = venue not in {"XNAS", "XNYS"}
    context = [
        "--current-listing-master",
        str(pinned),
        "--calendar-proof",
        str(manifest.parent.parent / "calendar.json"),
        "--daily-close-proof",
        str(manifest),
    ]
    draft = _write(tmp_path / "research-draft.json", raw)
    initial = ["draft-digest", draft, *context]
    at = acquired_at + timedelta(minutes=1)
    report = manifest.parent.parent / "result.json"
    original_result = report.read_bytes()
    if daily_only:
        assert research_cli(initial[:-2], now=at) == 2
        assert capsys.readouterr().err == "FAIL draft\n"
        old_close = {
            **raw,
            "daily_close": None,
            "official_close": {
                **direct_close,
                "source_url": "https://www.nyse.com/synthetic-close",
            },
        }
        unsupported = _write(tmp_path / "unsupported.json", old_close)
        assert research_cli(["draft-digest", unsupported, *context], now=at) == 2
        assert capsys.readouterr().err == "FAIL draft\n"
        wrong_calendar = _write(
            tmp_path / "unsupported.json",
            {**raw, "calendar_source_url": "https://www.nyse.com/synthetic-calendar"},
        )
        assert research_cli(["draft-digest", wrong_calendar, *context], now=at) == 2
        assert capsys.readouterr().err == "FAIL draft\n"
    report.unlink()
    assert research_cli(initial, now=at) == 2
    assert capsys.readouterr().err == "FAIL draft\n"
    report.write_bytes(original_result)
    original_proof = manifest.read_bytes()
    manifest.write_bytes(original_proof + b"\n")
    assert research_cli(initial, now=at) == 2
    assert capsys.readouterr().err == "FAIL draft\n"
    manifest.write_bytes(original_proof)
    assert research_cli(initial, now=at) == 0
    binding = json.loads(capsys.readouterr().out)
    replacement = tmp_path / "different-instrument.json"
    another = (((venue, "OTHER"), 999),)
    prior = observe_alpaca_us(another, at=acquired_at - timedelta(days=3))
    current = observe_alpaca_us(another, at=acquired_at, previous=prior)
    replacement.write_bytes(encode_current_listing_master({"US": current}))
    wrong_context = [context[0], str(replacement), *context[2:]]
    assert (
        research_cli(
            ["draft-digest", draft, *wrong_context], now=acquired_at + timedelta(minutes=1)
        )
        == 2
    )
    assert capsys.readouterr().err == "FAIL draft\n"
    analysis_review = _write(
        tmp_path / "analysis-review.json",
        {
            **binding,
            "reviewer_identity": "synthetic analyst peer",
            "reviewed_at": when(2),
            "conclusion": "pass",
            "notes": "合成の出典・値を確認。",
        },
    )
    analysis_path = tmp_path / "analysis.json"
    analysis = str(analysis_path)
    assert (
        research_cli(
            ["save", draft, analysis_review, "--output", analysis, *wrong_context],
            now=acquired_at + timedelta(minutes=3),
        )
        == 2
    )
    assert capsys.readouterr().err == "FAIL draft\n"
    assert not analysis_path.exists()
    assert (
        research_cli(
            ["save", draft, analysis_review, "--output", analysis, *context],
            now=acquired_at + timedelta(minutes=3),
        )
        == 0
    )
    decision = _write(
        tmp_path / "decision.json",
        {
            "proposal_id": "us-proposal-synthetic-local-handoff",
            "author_identity": "synthetic decision author",
            "prepared_at": when(4),
            "action": "no_action",
            "reason": "合成の比較で見送り。",
            "revisit_when": "根拠更新時。",
        },
    )
    # A listing refresh does not modify the committed price receipt or the reviewed target.
    repin = tmp_path / "same-instruments-refreshed.json"
    listings = read_local_listing_master(pinned)
    listings["US"] = replace(
        listings["US"], received_at=listings["US"].received_at + timedelta(seconds=1)
    )
    repin.write_bytes(encode_current_listing_master(listings))
    assert repin.read_bytes() != pinned.read_bytes()
    formal_context = [context[0], str(repin), *context[2:]]
    assert research_cli(["draft-digest", draft, *formal_context], now=at) == 0
    assert json.loads(capsys.readouterr().out) == binding
    # New batch commit markers need not record the old request-list digest.
    result = json.loads(original_result)
    result.pop("listing_master_sha256")
    report.write_text(json.dumps(result))
    assert research_cli(["draft-digest", draft, *formal_context], now=at) == 0
    assert json.loads(capsys.readouterr().out) == binding
    report.write_bytes(original_result)
    if daily_only:
        spec = json.loads(original_proof)
        spec.pop("source_handoff")
        spec["request_id"] = "synthetic-standalone"
        manifest.write_text(json.dumps(spec))
        assert research_cli(initial, now=at) == 2
        assert capsys.readouterr().err == "FAIL draft\n"
        assert (
            research_cli(
                ["proposal-digest", analysis, decision, *formal_context],
                now=acquired_at + timedelta(minutes=4),
            )
            == 2
        )
        assert capsys.readouterr().err == "FAIL US proposal draft\n"
        manifest.write_bytes(original_proof)
        assert (
            research_cli(
                ["proposal-digest", analysis, decision, *wrong_context],
                now=acquired_at + timedelta(minutes=4),
            )
            == 2
        )
        assert capsys.readouterr().err == "FAIL US proposal draft\n"
    # A formal author with only the batch still has its fixed pages, but not
    # the generated handoff that the analytical author actually verified.
    report.unlink()
    assert (
        research_cli(
            ["proposal-digest", analysis, decision, *formal_context],
            now=acquired_at + timedelta(minutes=4),
        )
        == 2
    )
    assert capsys.readouterr().err == "FAIL US proposal draft\n"
    report.write_bytes(original_result)
    assert (
        research_cli(
            ["proposal-digest", analysis, decision, *formal_context],
            now=acquired_at + timedelta(minutes=4),
        )
        == 0
    )
    proposal_binding = json.loads(capsys.readouterr().out)
    decision_review = _write(
        tmp_path / "decision-review.json",
        {
            **proposal_binding,
            "reviewer_identity": "synthetic judgment peer",
            "reviewed_at": when(5),
            "conclusion": "pass",
            "notes": "合成の判断を独立確認。",
        },
    )
    db = tmp_path / APPLICATION_DB_PATH
    initialize_database(db)
    publication = [
        "proposal-save",
        analysis,
        decision,
        decision_review,
        "--db",
        str(db),
        *formal_context,
    ]
    before = db.read_bytes()
    report.unlink()
    assert research_cli(publication, now=acquired_at + timedelta(minutes=6)) == 2
    assert capsys.readouterr().err == "FAIL US proposal draft\n"
    assert db.read_bytes() == before
    report.write_bytes(original_result)
    assert research_cli(publication, now=acquired_at + timedelta(minutes=6)) == 0
    assert json.loads(capsys.readouterr().out) == proposal_binding
    manifest.unlink()
    assert (
        research_cli(
            ["proposal-show", "--db", str(db), "--proposal-id", proposal_binding["proposal_id"]]
        )
        == 0
    )
    output = capsys.readouterr()
    saved = json.loads(output.out)
    assert output.err == ""
    assert saved["review"]["draft_sha256"] == proposal_binding["draft_sha256"]
    assert saved["analysis"]["draft"]["daily_close"] == raw["daily_close"]
    assert saved["analysis"]["draft"]["calendar_source_url"] == CALENDAR_URL
    assert "next_page_token" not in output.out
    assert all(token not in output.out for token in (*_ENV.values(), _PRIVATE_HEADER))
    views = tmp_path / "serving"
    export_read_models(tmp_path, views)
    served = json.loads((views / "views/latest-us-proposal.json").read_bytes())["proposal"]
    assert served["proposal_id"] == proposal_binding["proposal_id"]
    assert served["draft_sha256"] == proposal_binding["draft_sha256"]
    assert (served["venue"], served["ticker"]) == (venue, ticker)
    assert served["comparison_price"]["origin"] == "alpaca_sip_daily_close"
    assert served["reason"] == saved["decision"]["reason"]


@pytest.mark.parametrize(
    ("clock", "master_day", "admitted"),
    [
        (_SATURDAY_SLOT, _FRI, True),  # Saturday after a shortened Friday.
        (_SATURDAY_SLOT, _FRI - timedelta(days=2), False),
        (_CUTOFF, _FRI, False),  # Open Monday before the close needs Monday's universe.
    ],
)
def test_raw_daily_uses_the_calendar_to_select_the_listing_session(
    invoke, monkeypatch, clock, master_day, admitted
):
    monkeypatch.setattr(us_daily_handoff, "_now", lambda: clock)
    current = make_current_us(
        venue="XNYS", ticker="BRK.B", day=master_day, identity_since=master_day
    )

    def receive(request):
        parts = urlsplit(str(request.url))
        query = parse_qs(parts.query)
        if parts.path == "/v2/calendar":
            return _whole(
                request, [row for row in _CALENDAR_ROWS if row["date"] <= query["end"][0]]
            )
        assert admitted
        assert (query["start"], query["end"], query["adjustment"], query["symbols"]) == (
            [_FRI.isoformat()],
            [_FRI.isoformat()],
            ["raw"],
            ["BRK.B"],
        )
        return _whole(request, _payload(["BRK.B"]))

    code, output, calls, directory, _ = invoke(receive, current=current)
    assert len(calls) == 1 + int(admitted)  # The calendar, then (only for an exact scope) SIP.
    if not admitted:
        assert code == 1
        assert not directory.exists()
        return
    assert code == 0
    result = json.loads(output.out)
    assert (result["asof"], result["listing_session"]) == (_FRI.isoformat(), _FRI.isoformat())
    assert result["status"] == "complete"
    assert result["received"] == result["expected"] == 1
    calendar = _calendar_proof(directory / "calendar.json")
    assert calendar.is_open(_FRI + timedelta(days=1)) is False
    assert calendar.session(_FRI).shortened is True
    assert (directory / "batch-001" / "capture.json").is_file()


@pytest.mark.parametrize("age", [0, 2, 3], ids=["D", "P-before-holiday", "older-than-P"])
def test_explicit_raw_handoff_retains_eligible_alpaca_master_through_research(invoke, caplog, age):
    # Open Monday before its close; Friday closed early and Thursday was a holiday.
    key = ("ARCX", "SYNTH")
    observed = datetime(2026, 11, 27, 14, tzinfo=UTC) - timedelta(days=age)
    current = observe_alpaca_us(((key, 1),), at=observed)
    wed = {"date": "2026-11-25", "open": "09:30", "close": "16:00"}

    def receive(request):
        if urlsplit(str(request.url)).path == "/v2/calendar":
            return _whole(request, [wed, *_CALENDAR_ROWS])
        query = parse_qs(urlsplit(str(request.url)).query)
        assert query["symbols"] == [key[1]]
        assert query["start"] == query["end"] == [_FRI.isoformat()]
        return _whole(request, _payload((key[1],)))

    code, _, calls, directory, pinned = invoke(receive, current=current)
    assert code == 0
    assert len(calls) == 2
    result = json.loads((directory / "result.json").read_bytes())
    assert (result["asof"], result["listing_session"]) == (str(_FRI), str(observed.date()))
    assert str(observed.date()) in caplog.text
    assert str(_FRI) in caplog.text
    calendar = _calendar_proof(directory / "calendar.json")
    close = calendar.session(_FRI).close_at
    fixed, committed = _daily_close_proof(
        SimpleNamespace(expected_session_et=_FRI, session_close_at=close, cutoff_at=_CUTOFF),
        directory / result["batches"][0]["proof"],
    )
    assert committed
    assert sip_daily_close_fields(
        fixed, ticker=key[1], session_et=_FRI, session_close_at=close, cutoff_at=_CUTOFF
    )["session_et"] == str(_FRI)
    listing = read_local_listing_master(pinned)["US"]
    basis = require_us_research_listing(
        listing,
        calendar,
        key=key,
        cutoff=_CUTOFF,
        checked_at=_CUTOFF,
        price_session=_FRI,
        session_close_at=close,
    )
    assert basis.instrument_id == current.slice.rows[0].instrument_id
    assert basis.listing_session_et == _MON


@pytest.mark.parametrize(
    ("receipt", "explicit"),
    [
        ("2026-11-25T15:00Z", False),
        ("2026-11-25T15:00Z", True),
        ("2026-11-27T18:01Z", True),
        ("2026-11-30T14:19Z", True),
    ],
)
def test_raw_handoff_uses_current_targets_without_preclose_or_previous_day(
    invoke, receipt, explicit
):
    seen = datetime.fromisoformat(receipt)
    current = observe_alpaca_us(((("ARCX", "SYNTH"), 1),), at=seen)

    def receive(request):
        parts = urlsplit(str(request.url))
        if parts.path == "/v2/calendar":
            return _whole(request, _CALENDAR_ROWS)  # Contains D, not the preceding session P.
        query = parse_qs(parts.query)
        assert query["start"] == query["end"] == [_FRI.isoformat()]
        assert query["adjustment"] == ["raw"]
        assert query["symbols"] == ["SYNTH"]
        return _whole(request, _payload(["SYNTH"]))

    code, output, calls, directory, _ = invoke(
        receive, current=current, expected=_FRI if explicit else None
    )
    assert code == 0
    assert len(calls) == 2
    result = json.loads(output.out)
    assert result["asof"] == str(_FRI)
    assert result["listing_session"] == current.slice.session.isoformat()
    manifest = json.loads((directory / "result.json").read_bytes())
    assert (directory / manifest["batches"][0]["proof"]).is_file()


def test_explicit_nonlatest_date_fails_before_sip_call_and_no_packet(invoke):
    code, output, calls, directory, _ = invoke(_calendar_only, expected=_MON)
    assert code == 1
    assert json.loads(output.out)["status"] == "session_or_scope_unavailable"
    assert len(calls) == 1
    assert not directory.exists()


def test_paper_calendar_denial_stops_before_sip_and_no_packet(invoke):
    code, output, calls, directory, _ = invoke(
        lambda request: _whole(request, {"denial": _PRIVATE_HEADER}, status=403)
    )
    assert code == 1
    assert len(calls) == 1
    assert json.loads(output.out)["status"] == "calendar_unavailable"
    assert json.loads(output.out)["http_status"] == 403
    assert not directory.exists()


@pytest.mark.parametrize(
    "missing",
    [
        ("APCA_API_KEY_ID",),
        ("APCA_API_SECRET_KEY",),
        ("APCA_API_KEY_ID", "APCA_API_SECRET_KEY"),
    ],
)
def test_missing_or_partial_pair_is_refused_before_network_without_alias_fallback(
    invoke, monkeypatch, missing
):
    monkeypatch.setenv("APCA_PAPER_API_KEY_ID", "unused-fixture-id")
    monkeypatch.setenv("APCA_PAPER_API_SECRET_KEY", "unused-fixture-secret")
    for name in missing:
        monkeypatch.delenv(name)
    code, output, calls, directory, _ = invoke(lambda _: pytest.fail("unexpected GET"))
    assert code == 1
    assert calls == []
    assert output.out == ""
    assert output.err == "source handoff failed: ValueError\n"
    assert not directory.exists()


@pytest.mark.parametrize(
    "kind", ["redirect", "wrong_url", "truncated", "compressed", "no_terminal"]
)
def test_non_whole_or_nonterminal_wire_never_produces_valid_handoff(invoke, kind):
    def get(request):
        if urlsplit(str(request.url)).path == "/v2/calendar":
            return _calendar_only(request)
        symbols = parse_qs(urlsplit(str(request.url)).query)["symbols"][0].split(",")
        data = _payload(symbols)
        if kind == "redirect":
            return _whole(
                request, {}, status=302, fields={"Location": "https://not-allowed.invalid"}
            )
        if kind == "wrong_url":
            return _whole(
                request,
                data,
                reported_request=Request("GET", "https://not-allowed.invalid"),
            )
        if kind == "truncated":
            return _whole(request, data, fields={"Content-Length": "1"})
        if kind == "compressed":
            compressed = gzip.compress(json.dumps(data).encode())
            return Response(
                200,
                request=request,
                headers={"Content-Encoding": "gzip"},
                stream=ByteStream(compressed),
            )
        data.pop("next_page_token")
        return _whole(request, data)

    code, output, calls, directory, _ = invoke(get)
    assert code == 1
    assert json.loads(output.out)["status"] == "unavailable"
    assert len(calls) == 4
    assert not directory.exists()


def test_zero_volume_only_keeps_proof_without_reporting_usable_prices(invoke):
    def get(request):
        if urlsplit(str(request.url)).path == "/v2/calendar":
            return _calendar_only(request)
        symbols = parse_qs(urlsplit(str(request.url)).query)["symbols"][0].split(",")
        data = _payload(symbols)
        for symbol in symbols:
            data["bars"][symbol] = [{**data["bars"][symbol][0], "v": 0}]
        return _whole(request, data)

    code, output, _, directory, _ = invoke(get)
    assert code == 1
    report = json.loads(output.out)
    assert report["expected"] > 0
    assert report["zero_volume"] == report["expected"]
    assert report["received"] == report["missing"] == report["unverified"] == 0
    packet = json.loads((directory / "result.json").read_text())
    assert all(batch["proof"] and batch["zero_volume"] for batch in packet["batches"])


def test_partial_with_valid_terminal_pages_is_not_full_and_does_not_revive_sql_stage(invoke):
    def get(request):
        if urlsplit(str(request.url)).path == "/v2/calendar":
            return _calendar_only(request)
        symbols = parse_qs(urlsplit(str(request.url)).query)["symbols"][0].split(",")
        return _whole(request, _payload(symbols[:-1]))

    code, output, calls, directory, _ = invoke(get)
    assert code == 1
    assert len(calls) == 4
    assert json.loads(output.out)["missing"] == 3
    assert json.loads(output.out)["status"] == "partial"
    assert (directory / "result.json").exists()
    assert not list(directory.rglob("*.sqlite*"))
    stage, stage_output, attempted, _, _ = invoke(
        lambda _: pytest.fail("local packet must not be staged through market SQL"),
        command="stage",
    )
    assert stage == 1
    assert stage_output.err
    assert attempted == []
