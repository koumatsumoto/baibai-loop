"""Independent daily price acquisition survives unrelated projection/publication failures."""

import gzip
import hashlib
import json
from datetime import UTC, date, datetime, timedelta

import pytest
import requests
from tests.helpers.jquants_receipts import Session, body
from tests.helpers.r2_store import MemoryR2Store

from baibai_engine.data_collection.providers.jquants.contracts import (
    JQuantsAcquisitionError,
    JQuantsPage,
)
from baibai_engine.data_collection.providers.jquants.http import JQuantsHTTP
from baibai_engine.data_collection.providers.jquants.price_native import (
    PREFIX,
    PriceAttempt,
    PriceL1,
)
from baibai_engine.machine_analysis.observations.prices.from_l1 import rebuild_price_days
from baibai_jobs.acquisition.jquants_price_native import acquire_price_native

DAY = date(2026, 11, 2)
AT = datetime(2026, 11, 3, tzinfo=UTC)


class Client:
    def __init__(self, at=AT, *, partial=False, no_pages=False):
        self.at, self.partial, self.no_pages = at, partial, no_pages
        self.calls = []

    def close(self):
        pass

    def pages(self, source, params):
        self.calls.append((source, params))
        if not self.no_pages:
            yield JQuantsPage(
                source,
                params,
                self.at,
                json.dumps(
                    {
                        "data": [{"Code": "13010", "Date": DAY.isoformat(), "C": 100}],
                        **({"pagination_key": "next"} if self.partial else {}),
                    }
                ).encode(),
            )
        if self.partial or self.no_pages:
            raise JQuantsAcquisitionError("provider interrupted")


@pytest.mark.parametrize(
    ("ticker", "close", "volume"),
    [("9906", 3950, 3900), ("2436", 451, 29_200), ("2436", 451.5, 29_200.0)],
)
def test_named_close_observes_one_unadjusted_provider_row(
    monkeypatch, capsys, tmp_path, ticker, close, volume
):
    from baibai_jobs.acquisition import jquants_observe_close as price
    from baibai_jobs.acquisition import jquants_price_native as batch
    from baibai_jobs.cli import main

    # Known values in synthetic envelopes, not retained provider originals.
    day = "2026-12-22"
    at = datetime(2026, 12, 22, 10, 32, 21, 690000, tzinfo=UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return at.astimezone(tz)

    raw = body(
        [
            {
                "Date": day,
                "Code": ticker + "0",
                "C": close,
                "Vo": volume,
                "O": close - 2,
                "H": close + 10,
                "L": close - 10,
                "Va": close * volume + 100,
                "AdjFactor": 1,
                "AdjC": close / 2,
                "AdjH": close / 2 + 5,
                "AdjL": close / 2 - 5,
            }
        ]
    )
    session = Session(raw)
    monkeypatch.setenv("JQUANTS_API_KEY", "fixture-key")
    monkeypatch.setattr(price, "datetime", Clock)
    monkeypatch.setattr(requests, "Session", lambda: session)
    monkeypatch.setattr(
        batch, "Boto3R2Store", lambda **_: pytest.fail("named observation opened R2")
    )
    (tmp_path / "pyproject.toml").touch()
    (tmp_path / "engine/src/baibai_engine").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    assert main(["jquants-observe-close", "--ticker", ticker, "--session", day]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert json.loads(captured.out) == {
        "market": "JP",
        "ticker": ticker,
        "source_code": ticker + "0",
        "session": day,
        "close_yen": close,
        "volume": volume,
        "session_low_yen": close - 10,
        "session_high_yen": close + 10,
        "open_yen": close - 2,
        "turnover_value_yen": close * volume + 100,
        "adjustment_factor": 1,
        "provider_adjusted_close_yen": close / 2,
        "price_basis": "unadjusted_daily_close",
        "source": "jquants.daily_bars",
        "received_at_utc": at.isoformat(),
        "response_body_sha256": hashlib.sha256(raw).hexdigest(),
    }
    assert len(session.calls) == 1
    url, kwargs = session.calls[0]
    assert url == "https://api.jquants.com/v2/equities/bars/daily"
    assert kwargs["params"] == {"code": ticker, "date": day}
    assert kwargs["headers"] == {"x-api-key": "fixture-key"}
    assert kwargs["allow_redirects"] is False
    assert session.get_adapter(url).max_retries.total == 0
    assert {p.name for p in tmp_path.iterdir()} == {"pyproject.toml", "engine"}
    assert not list((tmp_path / "engine/src/baibai_engine").iterdir())


@pytest.mark.parametrize(
    ("status", "edits", "cursor", "row_mode", "message"),
    [
        (200, {"Date": "2026-12-21"}, None, "one", "exact requested row"),
        (200, {"Code": "24365"}, None, "one", "exact requested row"),
        (200, {"C": None, "Vo": None}, None, "one", "no usable close"),
        (200, {"Vo": 0}, None, "one", "no usable close"),
        (200, {"Vo": 29_200.5}, None, "one", "no usable close"),
        (200, {}, None, "empty", "no row"),
        (200, {}, None, "duplicate", "exact requested row"),
        (200, {}, "next-page", "one", "request is incomplete"),
        (302, {}, None, "one", "HTTP status 302"),
        (429, {}, None, "one", "HTTP 429"),
    ],
)
def test_named_close_never_falls_back_or_retries(
    monkeypatch, capsys, status, edits, cursor, row_mode, message
):
    from baibai_jobs.acquisition import jquants_price_native as batch
    from baibai_jobs.cli import main

    row = {"Date": DAY.isoformat(), "Code": "24360", "C": 451, "Vo": 29_200, **edits}
    rows = {"one": [row], "empty": [], "duplicate": [row, row]}[row_mode]

    class Wire(Session):
        def get(self, url, **kwargs):
            response = super().get(url, **kwargs)
            response.status_code = status
            return response

    session = Wire(body(rows, cursor=cursor))
    monkeypatch.setenv("JQUANTS_API_KEY", "fixture-key")
    monkeypatch.setattr(requests, "Session", lambda: session)
    monkeypatch.setattr(
        batch, "Boto3R2Store", lambda **_: pytest.fail("named observation opened R2")
    )
    assert (
        main(
            [
                "jquants-observe-close",
                "--ticker",
                "2436",
                "--session",
                DAY.isoformat(),
            ]
        )
        == 1
    )
    captured = capsys.readouterr()
    assert captured.out == ""
    assert message in captured.err
    assert "fixture-key" not in captured.err
    assert len(session.calls) == 1


def test_named_close_rejects_incomplete_session_before_network(monkeypatch, capsys):
    from baibai_jobs.acquisition import jquants_observe_close as price
    from baibai_jobs.cli import main

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 11, 2, 6, 29, 59, tzinfo=UTC).astimezone(tz)

    monkeypatch.setattr(price, "datetime", Clock)
    monkeypatch.setattr(
        requests, "Session", lambda: pytest.fail("pre-close observation opened HTTP")
    )
    with pytest.raises(SystemExit, match="2"):
        main(
            [
                "jquants-observe-close",
                "--ticker",
                "2436",
                "--session",
                DAY.isoformat(),
            ]
        )
    assert "not reached the scheduled close" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("case", "message"),
    [
        ("two-pages", None),
        ("later-page", None),
        ("one-page", None),
        ("midnight-row", None),
        ("hash", "retained attempt does not match its pinned SHA-256"),
        ("day", "successful full-day attempt for the requested session"),
        ("query", "successful full-day attempt for the requested session"),
        ("failed", "successful full-day attempt for the requested session"),
        ("pre-close", "crossed the cash-equity close"),
        ("partial", "request is incomplete"),
        ("duplicate", "exact requested row"),
        ("wrong-date", "date outside the requested day"),
        ("neighbor-wrong-date", "date outside the requested day"),
        ("midday-row", "exact requested row"),
        ("missing", "no row"),
        ("null", "no usable close"),
    ],
)
def test_named_close_reuses_pinned_native_attempt_without_io(
    monkeypatch, capsys, tmp_path, case, message
):
    from baibai_jobs.acquisition import jquants_price_native as batch
    from baibai_jobs.cli import main

    ticker = "9441"
    day = DAY.isoformat()
    when = datetime(2026, 11, 2, 13, 57, 2, 465368, tzinfo=UTC)
    start = when - timedelta(seconds=4)
    if case == "pre-close":
        start = datetime(2026, 11, 2, 6, 29, 59, tzinfo=UTC)
    q = {"date": DAY.strftime("%Y%m%d")}
    if case == "query":
        q["code"] = ticker
    row = {
        "Date": day,
        "Code": ticker + "0",
        "C": 3200,
        "Vo": 3600,
        "O": 3190,
        "Va": 11500000,
        "AdjFactor": 0.5,
        "AdjC": 800,
    }
    if case == "wrong-date":
        row["Date"] = "2026-11-01"
    elif case == "midnight-row":
        row["Date"] += "T00:00:00"
    elif case == "midday-row":
        row["Date"] += "T12:00:00"
    if case == "missing":
        row["Code"] = "94415"
    if case == "null":
        row.update(C=None, Vo=None)
    other = {"Date": day, "Code": "13010", "C": 100, "Vo": 100, "private_fixture": "not emitted"}
    if case == "one-page":
        a = body([other, row])
        pages = (JQuantsPage("daily_bars", q, when, a),)
        final = when
    else:
        a = body([other] if case == "later-page" else [other, row], cursor="next")
        final = when + timedelta(seconds=2)
        neighbor = {**other, "Date": "2026-11-01"} if case == "neighbor-wrong-date" else other
        b = body([row] if case in {"later-page", "duplicate"} else [neighbor])
        pages = (JQuantsPage("daily_bars", q, when, a),)
        if case != "partial":
            pages += (JQuantsPage("daily_bars", {**q, "pagination_key": "next"}, final, b),)
    attempt = PriceAttempt(
        "full-day-fixture",
        DAY - timedelta(days=1) if case == "day" else DAY,
        start,
        pages,
        "ProviderError" if case == "failed" else None,
    )
    blob = json.dumps(attempt.value()).encode()
    file = tmp_path / "attempt-full-day-fixture.json"
    file.write_bytes(blob)
    pin = hashlib.sha256(blob).hexdigest()
    monkeypatch.delenv("JQUANTS_API_KEY", raising=False)
    monkeypatch.setattr(
        requests, "Session", lambda: pytest.fail("retained observation opened HTTP")
    )
    monkeypatch.setattr(
        batch, "Boto3R2Store", lambda **_: pytest.fail("retained observation opened R2")
    )
    assert main(
        [
            "jquants-observe-close",
            "--ticker",
            ticker,
            "--session",
            day,
            "--retained-attempt",
            str(file),
            "0" * 64 if case == "hash" else pin,
        ]
    ) == (1 if message else 0)
    output = capsys.readouterr()
    assert "private_fixture" not in output.out + output.err
    assert file.read_bytes() == blob
    assert list(tmp_path.iterdir()) == [file]
    if message:
        assert output.out == ""
        assert message in output.err
    else:
        assert output.err == ""
        assert json.loads(output.out) == {
            "market": "JP",
            "ticker": ticker,
            "source_code": ticker + "0",
            "session": day,
            "close_yen": 3200,
            "volume": 3600,
            "open_yen": 3190,
            "turnover_value_yen": 11500000,
            "adjustment_factor": 0.5,
            "provider_adjusted_close_yen": 800,
            "price_basis": "unadjusted_daily_close",
            "source": "jquants.daily_bars",
            "received_at_utc": (final if case == "later-page" else when).isoformat(),
            "response_body_sha256": hashlib.sha256(b if case == "later-page" else a).hexdigest(),
            "retained_attempt_sha256": pin,
            "request_completed_at_utc": final.isoformat(),
        }


@pytest.mark.parametrize("case", ["valid", "duplicate", "invalid-date", "hash"])
def test_multiple_named_closes_share_one_verified_attempt(monkeypatch, capsys, tmp_path, case):
    from baibai_jobs.acquisition import jquants_observe_close as observe
    from baibai_jobs.cli import main

    day = DAY.isoformat()
    first = {
        "Date": day,
        "Code": "13010",
        "C": 100,
        "Vo": 200,
        "O": 101,
        "H": 106,
        "L": 98,
        "Va": 20100,
        "AdjFactor": 0.1,
        "AdjC": 50,
        "AdjH": 53,
        "AdjL": 49,
    }
    second = {"Date": day + "T00:00:00", "Code": "285A0", "C": 99.6, "Vo": 31.0}
    missing = {"Date": day, "Code": "34950", "C": None, "Vo": 0}
    if case == "invalid-date":
        second["Date"] = day + "T12:00:00"
    early = body([first, missing], cursor="next")
    late = body([second, first] if case == "duplicate" else [second])
    q = {"date": DAY.strftime("%Y%m%d")}
    attempt = PriceAttempt(
        "multi-close-fixture",
        DAY,
        AT - timedelta(seconds=4),
        (
            JQuantsPage("daily_bars", q, AT, early),
            JQuantsPage(
                "daily_bars", {**q, "pagination_key": "next"}, AT + timedelta(seconds=2), late
            ),
        ),
    )
    path = tmp_path / "attempt.json"
    data = json.dumps(attempt.value()).encode()
    path.write_bytes(data)
    pin = hashlib.sha256(data).hexdigest()
    reads = []
    read = observe._retained_rows

    def observed_read(*args):
        reads.append(args[0])
        return read(*args)

    monkeypatch.setattr(observe, "_retained_rows", observed_read)
    monkeypatch.setattr(requests, "Session", lambda: pytest.fail("retained batch opened HTTP"))
    args = [
        "jquants-observe-close",
        "--session",
        day,
        "--retained-attempt",
        str(path),
        "0" * 64 if case == "hash" else pin,
    ]
    requested = ["285a", "1301", "3495", "9999"]
    argv = [arg for ticker in requested for arg in ("--ticker", ticker)]
    assert main([*args, *argv]) == (0 if case == "valid" else 1)
    result = capsys.readouterr()
    assert reads == [path]
    assert path.read_bytes() == data
    if case != "valid":
        assert not result.out
        assert "exact requested row" in result.err or "pinned SHA-256" in result.err
        return
    assert result.err == ""
    batch = json.loads(result.out)
    assert batch["retained_attempt_sha256"] == pin
    assert batch["request_completed_at_utc"] == (AT + timedelta(seconds=2)).isoformat()
    items = batch["observations"]
    assert [item["ticker"] for item in items] == ["285A", "1301", "3495", "9999"]
    for item, page in zip(items[:2], (late, early), strict=True):
        assert item["quote"]["response_body_sha256"] == hashlib.sha256(page).hexdigest()
        assert main([*args, "--ticker", item["ticker"]]) == 0
        assert item["quote"] == json.loads(capsys.readouterr().out)
    assert "session_low_yen" not in items[0]["quote"]
    assert "session_high_yen" not in items[0]["quote"]
    assert items[1]["quote"]["session_low_yen"] == 98
    assert items[1]["quote"]["session_high_yen"] == 106
    assert items[1]["quote"]["open_yen"] == 101
    assert items[1]["quote"]["turnover_value_yen"] == 20100
    assert items[1]["quote"]["adjustment_factor"] == 0.1
    assert items[1]["quote"]["provider_adjusted_close_yen"] == 50
    assert items[2:] == [
        {"ticker": "3495", "quote": None, "reason": "no_usable_close_and_volume"},
        {"ticker": "9999", "quote": None, "reason": "no_requested_row"},
    ]


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"H": 100.5, "L": 99.5}, {"session_high_yen": 100.5, "session_low_yen": 99.5}),
        ({"H": 100, "L": 100}, {"session_high_yen": 100, "session_low_yen": 100}),
        ({}, {}),
        ({"H": 101}, {}),
        ({"H": 101, "L": None}, {}),
        ({"H": 99, "L": 98}, {}),
        ({"H": 101, "L": 102}, {}),
        ({"H": float("inf"), "L": 99}, {}),
        ({"H": 101, "L": float("nan")}, {}),
        ({"H": 101, "L": True}, {}),
        ({"H": 101, "L": 0}, {}),
        ({"H": "101", "L": 99}, {}),
        ({"AdjH": 51, "AdjL": 49}, {}),
    ],
)
def test_named_close_adds_only_usable_unadjusted_range(fields, expected):
    from baibai_jobs.acquisition.jquants_observe_close import _quote

    quote = _quote("1301", DAY.isoformat(), {"C": 100, "Vo": 200, **fields}, AT, "a" * 64, {})
    assert quote is not None
    assert quote["close_yen"] == 100
    assert quote["volume"] == 200
    assert {
        key: value for key, value in quote.items() if key in {"session_low_yen", "session_high_yen"}
    } == expected


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        (
            {"O": 99.5, "Va": 19_890, "AdjFactor": 0.1, "AdjC": 50.5},
            {
                "open_yen": 99.5,
                "turnover_value_yen": 19_890,
                "adjustment_factor": 0.1,
                "provider_adjusted_close_yen": 50.5,
            },
        ),
        ({"AdjFactor": 1, "AdjC": 50}, {"adjustment_factor": 1, "provider_adjusted_close_yen": 50}),
        ({"AdjFactor": 2}, {"adjustment_factor": 2}),
        ({"AdjC": 87}, {"provider_adjusted_close_yen": 87}),
        ({"Va": 19_890.5}, {"turnover_value_yen": 19_890.5}),
        ({"O": 100, "L": 99, "H": 101}, {"open_yen": 100}),
        ({"O": 98, "L": 99, "H": 101}, {}),
        ({"O": 102, "L": 99, "H": 101}, {}),
        ({"O": 98, "L": 99}, {}),
        ({"O": 102, "H": 101}, {}),
        ({"O": 100, "L": None, "H": "101"}, {"open_yen": 100}),
        ({"AdjO": 50, "AdjVo": 400, "MktCap": 1000000, "AdjustmentFactor": 0.5}, {}),
        ({}, {}),
        *[
            (dict.fromkeys(("O", "Va", "AdjFactor", "AdjC"), value), {})
            for value in (None, 0, -1, False, True, "101", float("inf"), float("nan"))
        ],
    ],
)
def test_named_close_adds_only_independently_reported_positive_facts(fields, expected):
    from baibai_jobs.acquisition.jquants_observe_close import _quote

    quote = _quote("1301", DAY.isoformat(), {"C": 100, "Vo": 200, **fields}, AT, "a" * 64, {})
    assert quote is not None
    assert quote["close_yen"] == 100
    assert quote["volume"] == 200
    assert quote["price_basis"] == "unadjusted_daily_close"
    assert {
        key: value
        for key, value in quote.items()
        if key
        in {"open_yen", "turnover_value_yen", "adjustment_factor", "provider_adjusted_close_yen"}
    } == expected
    assert "MktCap" not in quote
    assert "AdjO" not in quote
    # A newly contradictory opening cannot erase the old closing evidence or
    # independently close-consistent range.
    if fields.get("L") == 99 and fields.get("H") == 101:
        assert quote["session_low_yen"] == 99
        assert quote["session_high_yen"] == 101


def test_named_close_optional_facts_do_not_substitute_for_a_close_and_volume():
    from baibai_jobs.acquisition.jquants_observe_close import _quote

    assert (
        _quote(
            "1301",
            DAY.isoformat(),
            {"C": None, "Vo": None, "O": 100, "Va": 1000, "AdjFactor": 1, "AdjC": 100},
            AT,
            "a" * 64,
            {},
        )
        is None
    )


@pytest.mark.parametrize(
    ("tickers", "message"),
    [
        (["285a", "285A"], "duplicate observation ticker"),
        (["1301", "285A"], "multiple tickers require --retained-attempt"),
    ],
)
def test_multiple_named_live_closes_never_open_network(monkeypatch, capsys, tickers, message):
    from baibai_jobs.cli import main

    monkeypatch.setattr(requests, "Session", lambda: pytest.fail("multi-live opened HTTP"))
    args = [arg for ticker in tickers for arg in ("--ticker", ticker)]
    with pytest.raises(SystemExit, match="2"):
        main(["jquants-observe-close", "--session", DAY.isoformat(), *args])
    assert message in capsys.readouterr().err


def test_native_batch_plan_still_requires_a_directory(capsys):
    from baibai_jobs.cli import main

    with pytest.raises(SystemExit, match="2"):
        main(["jquants-price-native", "plan", "--start", DAY.isoformat(), "--end", DAY.isoformat()])
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "the following arguments are required: --directory" in captured.err


def test_price_acquires_and_reads_confirmations_corrections_and_withdrawal(tmp_path):
    store = MemoryR2Store()
    PriceL1(store, tmp_path / "init").initialize()
    snapshots = []
    cycles = ((100, "changed", 1), (100, "equal", 1), (110, "changed", 2), (None, "changed", 3))
    for count, (close, status, pack_count) in enumerate(cycles):
        at = AT + timedelta(hours=count)

        def clock(at=at):
            return at

        owner = PriceL1(store, tmp_path / str(count))
        rows = [] if close is None else [{"Code": "13010", "Date": DAY.isoformat(), "C": close}]
        report = acquire_price_native(
            owner,
            start=DAY,
            end=DAY,
            revision_overlap_days=7,
            client=JQuantsHTTP("synthetic", session=Session(body(rows)), clock=clock),
            clock=clock,
            current_target_first=True,
        )
        assert report[status] == 1
        assert sum(key.startswith(PREFIX + "packs/") for key in store.values) == pack_count
        snapshots.append(owner.fixed())
    first, equal, corrected, withdrawn = (
        next(snapshot.requests(store, days=[DAY])) for snapshot in snapshots
    )
    assert equal.request_id == first.request_id
    assert first.request.records()[0]["C"] == 100
    assert corrected.request.records()[0]["C"] == 110
    assert withdrawn.request.records() == []


@pytest.mark.parametrize("no_pages", [False, True])
def test_price_partial_or_no_page_failure_is_durable_and_recoverable(tmp_path, no_pages):
    store = MemoryR2Store()
    owner = PriceL1(store, tmp_path / "work")
    owner.initialize()
    report = acquire_price_native(
        owner,
        start=DAY,
        end=DAY,
        revision_overlap_days=0,
        client=Client(partial=not no_pages, no_pages=no_pages),
        clock=lambda: AT,
    )
    assert report["failed"] == 1
    (path,) = owner.directory.glob("attempt-*.json")
    saved = PriceAttempt.from_value(json.loads(path.read_bytes()))
    assert saved.failure == "JQuantsAcquisitionError"
    assert len(saved.pages) == (0 if no_pages else 1)
    failed = owner.fixed()
    assert next(failed.requests(store, days=[DAY])).error is not None
    fresh = PriceL1(store, tmp_path / "next")
    later = AT + timedelta(hours=1)
    assert (
        acquire_price_native(
            fresh,
            start=DAY,
            end=DAY,
            revision_overlap_days=0,
            client=Client(later),
            clock=lambda: later,
        )["changed"]
        == 1
    )
    assert failed.value()["scopes"][DAY.isoformat()]["failure"]
    assert fresh.fixed().value()["scopes"][DAY.isoformat()]["failure"] is None


def test_ambiguous_price_wire_retains_evidence_without_replacing_confirmed_day(tmp_path):
    store = MemoryR2Store()
    owner = PriceL1(store, tmp_path / "normal")
    owner.initialize()
    assert (
        acquire_price_native(
            owner, start=DAY, end=DAY, revision_overlap_days=0, client=Client(), clock=lambda: AT
        )["changed"]
        == 1
    )
    previous_scope = owner.fixed().value()["scopes"][DAY.isoformat()]
    received_at = AT + timedelta(seconds=3)
    native_price = {"Code": "13010", "Date": DAY.isoformat(), "C": 190}
    raw_body = body([native_price])[:-1] + b', "data": []}'
    session = Session(raw_body)
    suspect = PriceL1(store, tmp_path / "suspect")
    report = acquire_price_native(
        suspect,
        start=DAY,
        end=DAY,
        revision_overlap_days=0,
        client=JQuantsHTTP("synthetic", session=session, clock=lambda: received_at),
        clock=lambda: AT + timedelta(seconds=1),
    )
    assert report["failed"] == 1
    assert report["changed"] == 0
    assert len(session.calls) == 1
    fixed = suspect.fixed()
    head = fixed.value()
    scope = head["scopes"][DAY.isoformat()]
    assert scope["adopted"] == previous_scope["adopted"]
    assert scope["confirmed_at"] == previous_scope["confirmed_at"]
    assert scope["last_attempt_at"] == received_at.isoformat()
    pack = head["receipts"][scope["failure"]]["pack"]
    [stored] = json.loads(gzip.decompress(store.values[PREFIX + f"packs/{pack}.json.gz"].body))
    retained_attempt = PriceAttempt.from_value(stored)
    assert len(retained_attempt.pages) == 1
    assert retained_attempt.pages[0].body == raw_body
    assert retained_attempt.pages[0].received_at == received_at
    projected = rebuild_price_days(tuple(fixed.requests(store, days=[DAY])), days=[DAY])[DAY]
    assert projected.request_id == previous_scope["adopted"]
    assert projected.incomplete_requests == 1
    assert projected.rows[0][5] == 100


@pytest.mark.parametrize(
    ("other_code", "time_suffix"), [("13010", ""), ("13011", ""), ("13010", "T00:00:00")]
)
def test_price_wrong_date_on_later_page_is_retained_but_never_adopted(
    tmp_path, other_code, time_suffix
):
    store = MemoryR2Store()
    owner = PriceL1(store, tmp_path / "first")
    owner.initialize()
    first = acquire_price_native(
        owner, start=DAY, end=DAY, revision_overlap_days=0, client=Client(), clock=lambda: AT
    )
    assert first["changed"] == 1
    normal = owner.fixed()
    good_id = normal.value()["scopes"][DAY.isoformat()]["adopted"]

    second_at = AT + timedelta(hours=1)
    request_day = DAY.strftime("%Y%m%d")
    source_day = DAY.isoformat()
    no_trade = dict.fromkeys(("O", "H", "L", "C", "Vo", "Va"))
    first_body = body([{"Code": "13010", "Date": source_day, **no_trade}], cursor="next")
    wrong_day = (DAY - timedelta(days=1)).isoformat() + time_suffix
    second_body = body([{"Code": other_code, "Date": wrong_day, "C": 777}])
    session = Session(first_body, second_body)
    client = JQuantsHTTP("synthetic", session=session, clock=lambda: second_at)
    next_owner = PriceL1(store, tmp_path / "wrong")
    report = acquire_price_native(
        next_owner,
        start=DAY,
        end=DAY,
        revision_overlap_days=0,
        client=client,
        clock=lambda: second_at,
    )
    assert [meta["params"] for _, meta in session.calls] == [
        {"date": request_day},
        {"date": request_day, "pagination_key": "next"},
    ]
    assert report["failed"] == 1
    assert report["changed"] == report["equal"] == report["halted"] == 0

    fixed = next_owner.fixed()
    head = fixed.value()
    scope = head["scopes"][source_day]
    assert scope["adopted"] == good_id
    assert scope["confirmed_at"] == normal.value()["scopes"][source_day]["confirmed_at"]
    failed_id = scope["failure"]
    assert failed_id
    assert DAY in fixed.plan(start=DAY, end=DAY + timedelta(days=8), revision_overlap_days=7)

    pack = head["receipts"][failed_id]["pack"]
    [saved] = json.loads(gzip.decompress(store.values[PREFIX + f"packs/{pack}.json.gz"].body))
    attempt = PriceAttempt.from_value(saved)
    assert attempt.request_id == failed_id
    assert next_owner.commit([attempt])["retried"] == [failed_id]
    assert next_owner.fixed().payload == fixed.payload
    assert [page.body for page in attempt.pages] == [first_body, second_body]
    assert all(page.received_at == second_at for page in attempt.pages)
    retained = tuple(fixed.requests(store, days=[DAY]))
    bad = next(item for item in retained if item.request_id == failed_id)
    assert bad.request is None
    assert bad.error is not None
    projected = rebuild_price_days(retained, days=[DAY])[DAY]
    assert projected.incomplete_requests == 1
    assert projected.request_id == good_id
    assert projected.rows[0][5] == 100
    assert next(normal.requests(store, days=[DAY])).request_id == good_id

    third_at = second_at + timedelta(hours=1)
    recovered = PriceL1(store, tmp_path / "recovered")
    corrected = Session(body([{"Code": "13010", "Date": source_day, "C": 105}]))
    report = acquire_price_native(
        recovered,
        start=DAY,
        end=DAY,
        revision_overlap_days=0,
        client=JQuantsHTTP("synthetic", session=corrected, clock=lambda: third_at),
        clock=lambda: third_at,
    )
    assert report["changed"] == 1
    assert recovered.fixed().value()["scopes"][source_day]["failure"] is None
    assert DAY not in recovered.fixed().plan(
        start=DAY, end=DAY + timedelta(days=8), revision_overlap_days=7
    )
    assert json.loads(gzip.decompress(store.values[PREFIX + f"packs/{pack}.json.gz"].body)) == [
        saved
    ]


def test_same_day_null_and_nonprimary_issue_do_not_fail_l1_scope(tmp_path):
    store = MemoryR2Store()
    owner = PriceL1(store, tmp_path)
    owner.initialize()
    data = [
        {
            "Code": "13010",
            "Date": DAY.isoformat(),
            **dict.fromkeys(("O", "H", "L", "C", "Vo", "Va")),
        },
        {"Code": "13011", "Date": DAY.isoformat(), "C": 100},
    ]
    client = JQuantsHTTP("synthetic", session=Session(body(data)), clock=lambda: AT)
    report = acquire_price_native(
        owner, start=DAY, end=DAY, revision_overlap_days=0, client=client, clock=lambda: AT
    )
    assert report["changed"] == 1
    assert report["failed"] == 0
    [retained] = owner.fixed().requests(store, days=[DAY])
    assert retained.request.records() == data
    projected = rebuild_price_days([retained], days=[DAY])[DAY]
    assert projected.status == "ok"
    assert projected.excluded_count == 1
    assert len(projected.rows) == 1
    assert projected.rows[0][2:8] == (None,) * 6


def native_market_dependencies(store, tmp_path, monkeypatch):
    from tests.helpers.margin_interest_native import calendar

    from baibai_jobs.acquisition import jquants_calendar_native, jquants_master_native

    calendar(store, tmp_path / "calendar", DAY, DAY)
    monkeypatch.setattr(jquants_calendar_native, "calendar_window", lambda *a: (DAY, DAY))
    report = {"failed": 0, "held": 0, "incomplete": 0}
    monkeypatch.setattr(
        jquants_master_native,
        "acquire_master_native",
        lambda *a, **kw: jquants_master_native.MasterNativeAcquisition(report),
    )


@pytest.mark.parametrize("provider_stops", [False, True])
def test_price_commits_before_an_independent_source_failure(
    tmp_path, monkeypatch, capsys, provider_stops
):
    import baibai_engine.data_collection.providers.jquants.http as http
    import baibai_engine.storage.snapshots.objects as objects
    import baibai_jobs.integration.source_handoff as handoff
    from baibai_engine.data_collection.providers.jquants.contracts import JQuantsRateLimitError
    from baibai_jobs.acquisition import (
        jquants_calendar_native,
        jquants_margin_alerts_native,
        jquants_master_native,
    )

    store = MemoryR2Store()
    PriceL1(store, tmp_path / "init").initialize()
    native_market_dependencies(store, tmp_path, monkeypatch)
    monkeypatch.setattr(handoff, "FINANCIAL_HISTORY_DAYS", 0)

    def native_store(*, bucket, verify_put_with_head):
        assert verify_put_with_head is False
        return store

    monkeypatch.setattr(handoff, "Boto3R2Store", native_store)

    class SessionClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.combine(DAY, datetime.min.time(), tzinfo=UTC).astimezone(tz)

    monkeypatch.setattr(handoff, "datetime", SessionClock)
    order = []
    calendar = jquants_calendar_native.acquire_calendar_native
    master = jquants_master_native.acquire_master_native

    class TracedClient(Client):
        def pages(self, source, params):
            order.append(source)
            if provider_stops:
                raise JQuantsRateLimitError("fixture quota exhausted")
            yield from super().pages(source, params)

    def acquire_calendar(*args, **kwargs):
        order.append("calendar")
        return calendar(*args, **kwargs)

    def acquire_master(*args, **kwargs):
        order.append("master")
        fixed = PriceL1(store, tmp_path / "before-master").fixed()
        assert next(fixed.requests(store, days=[DAY])).request.records()[0]["C"] == 100
        return master(*args, **kwargs)

    def fail_source(*args, **kwargs):
        order.append("margin_alerts")
        raise ValueError("independent source unavailable")

    monkeypatch.setattr(http, "JQuantsHTTP", lambda _: TracedClient())
    monkeypatch.setattr(jquants_calendar_native, "acquire_calendar_native", acquire_calendar)
    monkeypatch.setattr(jquants_master_native, "acquire_master_native", acquire_master)

    monkeypatch.setattr(jquants_margin_alerts_native, "acquire_margin_alerts_native", fail_source)
    monkeypatch.setattr(objects, "open_lake", lambda **_: pytest.fail("legacy lake was opened"))
    if provider_stops:
        assert handoff._acquire_market_l1(DAY, tmp_path / "acquire") is False
        assert order == ["calendar", "daily_bars"]
        fixed = PriceL1(store, tmp_path / "cold-reader").fixed()
        assert next(fixed.requests(store, days=[DAY])).error == "JQuantsRateLimitError"
        assert json.loads((tmp_path / "acquire" / "master-native-result.json").read_bytes()) == {
            "halted": 1,
            "status": "provider_halted",
        }
        return
    with pytest.raises(ValueError, match="independent source unavailable"):
        handoff._acquire_market_l1(DAY, tmp_path / "acquire")
    assert order == ["calendar", "daily_bars", "master", "margin_alerts"]
    assert json.loads(capsys.readouterr().out)["received_raw_rows"] == 1
    fixed = PriceL1(store, tmp_path / "cold-reader").fixed()
    assert next(fixed.requests(store, days=[DAY])).request.records()[0]["C"] == 100
    assert (
        json.loads((tmp_path / "acquire" / "price-native-result.json").read_bytes())["changed"] == 1
    )


@pytest.mark.parametrize(
    ("case", "status", "rows", "code"),
    [
        ("new", "changed", 2, 0),
        ("equal", "equal", 2, 0),
        ("empty", "changed", 0, 0),
        ("wrong_day", "failed", None, 1),
        ("partial", "failed", None, 1),
        ("held", "held", None, 1),
        ("historical_failure", "changed", 2, 1),
        ("historical_quota_stop", "changed", 2, 1),
        ("calendar_halted", "unattempted", None, 1),
    ],
)
def test_market_handoff_separates_target_price_receipt_and_acquisition_summary(
    tmp_path, monkeypatch, capsys, case, status, rows, code
):
    from baibai_engine.data_collection.providers.jquants import http
    from baibai_jobs.acquisition import (
        jquants_calendar_native,
        jquants_margin_alerts_native,
        jquants_margin_interest_native,
        jquants_short_sale_reports_native,
    )
    from baibai_jobs.integration import source_handoff

    store = MemoryR2Store()
    owner = PriceL1(store, tmp_path / "seed")
    owner.initialize()
    native_market_dependencies(store, tmp_path, monkeypatch)
    monkeypatch.setattr(source_handoff, "Boto3R2Store", lambda **_: store)
    monkeypatch.setattr(source_handoff, "FINANCIAL_HISTORY_DAYS", 2)
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    if case == "calendar_halted":
        monkeypatch.setattr(
            jquants_calendar_native,
            "acquire_calendar_native",
            lambda owner, **_: (
                {"failed": 1, "held": 0, "incomplete": 0, "halted": 1},
                owner.fixed(),
            ),
        )
    ready = {
        "failed": 0,
        "held": 0,
        "incomplete": 0,
        "remaining": {"unknown_calendar_days": [], "unknown_incomplete_requests": []},
    }
    monkeypatch.setattr(
        jquants_margin_alerts_native, "acquire_margin_alerts_native", lambda *_, **__: ready
    )
    monkeypatch.setattr(
        jquants_short_sale_reports_native,
        "acquire_short_sale_reports_native",
        lambda *_, **__: ready,
    )
    monkeypatch.setattr(
        jquants_margin_interest_native, "acquire_margin_interest_native", lambda *_, **__: ready
    )
    prior = DAY - timedelta(days=1)
    accepted_rows = [
        {"Code": "13010", "Date": DAY.isoformat(), "C": 100},
        {"Code": "13011", "Date": DAY.isoformat()},
    ]
    if case in {"equal", "held", "partial", "wrong_day"}:
        page = JQuantsPage("daily_bars", {"date": DAY.isoformat()}, AT, body(accepted_rows))
        owner.commit([PriceAttempt("previous-accepted", DAY, AT, (page,))])
    requested = []

    class MarketClient:
        def close(self):
            pass

        def pages(self, source, params):
            assert source == "daily_bars"
            day = date.fromisoformat(params["date"])
            requested.append(day)
            if day == prior and case in {"historical_failure", "historical_quota_stop"}:
                assert owner.fixed().value()["scopes"][DAY.isoformat()]["adopted"]
                if case == "historical_quota_stop":
                    from baibai_engine.data_collection.providers.jquants.contracts import (
                        JQuantsRateLimitError,
                    )

                    raise JQuantsRateLimitError("private source detail")
                raise JQuantsAcquisitionError("private source detail")
            if day != DAY:
                data = [{"Code": "13010", "Date": day.isoformat(), "C": 50}]
            elif case == "empty":
                data = []
            elif case == "wrong_day":
                data = [{"Code": "13010", "Date": prior.isoformat(), "C": 50}]
            else:
                data = accepted_rows
            at = AT + timedelta(hours=-1 if case == "held" else 1)
            if day == DAY and case not in {"empty", "wrong_day"}:
                yield JQuantsPage(source, params, at, body(data[:1], cursor="next"))
                if case == "partial":
                    raise JQuantsAcquisitionError("private source detail")
                params = {**params, "pagination_key": "next"}
                data = data[1:]
            yield JQuantsPage(source, params, at, body(data))

    monkeypatch.setattr(http, "JQuantsHTTP", lambda *_: MarketClient())
    assert (
        source_handoff.main(
            [
                "acquire",
                "--source",
                "jquants-market",
                "--asof",
                DAY.isoformat(),
                "--directory",
                str(tmp_path / "handoff"),
            ]
        )
        == code
    )
    captured = capsys.readouterr()
    expected = {"source": "daily_bars", "asof": DAY.isoformat(), "target_receipt": status}
    if rows is not None:
        expected["received_raw_rows"] = rows
    target, overall = (json.loads(line) for line in captured.out.splitlines())
    assert target == expected
    assert overall["source"] == "jquants-market"
    assert overall["asof"] == DAY.isoformat()
    report = json.loads((tmp_path / "handoff" / "result.json").read_bytes())
    assert overall["independent_l1"]["daily_bars"] == report["independent_l1"]["daily_bars"]
    assert "received_raw_rows" not in overall["independent_l1"]["daily_bars"]
    assert "private source detail" not in captured.err + captured.out
    historical = [DAY - timedelta(days=2), prior]
    if case == "calendar_halted":
        assert not requested
    elif case == "partial":
        assert requested == [DAY]
    else:
        assert requested == [DAY, *historical]
    if case in {"historical_failure", "historical_quota_stop"}:
        head = owner.fixed().value()["scopes"]
        assert head[DAY.isoformat()]["adopted"]
        assert not head[DAY.isoformat()]["failure"]
        assert head[prior.isoformat()]["failure"]
    # The native writer already reads back each pack it writes. Logging reads no more.
    assert [key for key in store.get_keys if key.startswith(PREFIX + "packs/")] == [
        key for key in store.put_keys if key.startswith(PREFIX + "packs/")
    ]


@pytest.mark.parametrize(
    "case",
    [
        "missing",
        "already",
        "already_no_trade",
        "empty",
        "provisional",
        "partial",
        "failed",
        "held",
        "unreadable",
        "misbound",
        "new_empty",
        "new_failure",
    ],
)
def test_manual_price_only_repairs_one_unconfirmed_day_without_other_sources(
    tmp_path, monkeypatch, capsys, case
):
    from baibai_engine.data_collection.providers.jquants import http
    from baibai_engine.storage.snapshots import objects
    from baibai_jobs.integration import source_handoff

    store = MemoryR2Store()
    owner = PriceL1(store, tmp_path / "seed")
    owner.initialize()
    prior = DAY - timedelta(days=1)
    accepted_rows = [{"Code": "13010", "Date": DAY.isoformat(), "C": 100, "Vo": 350}]
    older = [{"Code": "13010", "Date": prior.isoformat(), "C": 98}]
    page = JQuantsPage("daily_bars", {"date": prior.isoformat()}, AT, body(older))
    owner.commit([PriceAttempt("older-day", prior, AT, (page,))])
    if case not in {"missing", "new_empty", "new_failure"}:
        at = datetime(2026, 11, 2, 5, tzinfo=UTC) if case == "provisional" else AT
        rows = [] if case == "empty" else list(accepted_rows)
        if case == "already_no_trade":
            rows = [
                {
                    "Code": "13010",
                    "Date": DAY.isoformat(),
                    **dict.fromkeys(("O", "H", "L", "C", "Vo", "Va")),
                }
            ]
        if case == "partial":
            rows.append({"Code": "72030", "Date": DAY.isoformat(), "C": True})
        page = JQuantsPage(
            "daily_bars",
            {"date": DAY.isoformat()},
            at,
            body(rows, cursor="next" if case == "failed" else None),
        )
        owner.commit(
            [
                PriceAttempt(
                    "target-receipt",
                    DAY,
                    at,
                    (page,),
                    "partial response" if case == "failed" else None,
                )
            ]
        )
        if case == "held":
            other = JQuantsPage("daily_bars", {"date": DAY.isoformat()}, AT, body([]))
            owner.commit([PriceAttempt("competing-receipt", DAY, AT, (other,))])
        if case == "unreadable":
            digest = owner.fixed().value()["receipts"]["target-receipt"]["pack"]
            del store.values[PREFIX + "packs/" + digest + ".json.gz"]
        if case == "misbound":
            head = owner.fixed().value()
            head["scopes"][DAY.isoformat()] = head["scopes"][prior.isoformat()]
            store.store_object(PREFIX + "head.json", json.dumps(head).encode())
    before = owner.fixed().value()
    store.put_keys.clear()
    store.get_keys.clear()
    created = []
    requests = []

    class PriceClient:
        def close(self):
            pass

        def pages(self, source, params):
            assert source == "daily_bars"
            assert params == {"date": DAY.strftime("%Y%m%d")}
            requests.append(params)
            yield JQuantsPage(
                source,
                params,
                AT + timedelta(hours=1),
                body(
                    [] if case == "new_empty" else accepted_rows,
                    cursor="next" if case == "new_failure" else None,
                ),
            )
            if case == "new_failure":
                raise JQuantsAcquisitionError("private example response")

    def client(*_):
        created.append(True)
        return PriceClient()

    output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setattr(source_handoff, "Boto3R2Store", lambda **_: store)
    monkeypatch.setattr(http, "JQuantsHTTP", client)
    monkeypatch.setattr(
        objects, "open_lake", lambda **_: pytest.fail("attempted downstream restore")
    )
    monkeypatch.setattr(
        source_handoff, "save_handoff", lambda *_, **__: pytest.fail("attempted private stage")
    )
    work = tmp_path / "route"
    code = source_handoff.main(
        [
            "acquire",
            "--source",
            "jquants-price",
            "--asof",
            DAY.isoformat(),
            "--directory",
            str(work),
        ]
    )
    captured = capsys.readouterr()
    assert "private example response" not in captured.out + captured.err
    after = owner.fixed().value()
    assert after["scopes"][prior.isoformat()] == before["scopes"][prior.isoformat()]
    if case in {"already", "already_no_trade", "unreadable", "misbound"}:
        assert created == requests == store.put_keys == []
        assert after == before
        if case in {"unreadable", "misbound"}:
            assert code == 1
            assert not captured.out
            assert not output.exists()
            return
        assert code == 0
        assert json.loads(captured.out) == {
            "source": "daily_bars",
            "asof": DAY.isoformat(),
            "target_receipt": "already_retained",
        }
    else:
        assert len(created) == len(requests) == 1
        status = "failed" if case == "new_failure" else "equal" if case == "held" else "changed"
        assert code == int(status == "failed")
        receipt = json.loads(captured.out)
        assert receipt["target_receipt"] == status
        assert receipt["asof"] == DAY.isoformat()
        if status == "failed":
            assert "received_raw_rows" not in receipt
            assert after["scopes"][DAY.isoformat()]["failure"]
        else:
            assert receipt["received_raw_rows"] == (0 if case == "new_empty" else 1)
            assert after["scopes"][DAY.isoformat()]["adopted"]
            assert not after["scopes"][DAY.isoformat()]["failure"]
            assert not after["scopes"][DAY.isoformat()]["held"]
    assert output.read_text().splitlines() == ["stage_ready=false", "native_l1=true"]
    assert not (work / "receipts.sqlite").exists()
    assert all(key.startswith(PREFIX) for key in store.put_keys)


@pytest.mark.parametrize(
    ("command", "asof"),
    [
        ("acquire", None),
        ("acquire", DAY.isoformat()),
        ("acquire", (DAY + timedelta(days=1)).isoformat()),
        ("stage", DAY.isoformat()),
    ],
)
def test_manual_price_only_rejects_nonexplicit_preclose_future_or_stage(
    tmp_path, monkeypatch, capsys, command, asof
):
    from baibai_engine.data_collection.providers.jquants import http
    from baibai_jobs.integration import source_handoff

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 11, 2, 6, tzinfo=UTC).astimezone(tz)

    monkeypatch.setattr(source_handoff, "datetime", Clock)
    monkeypatch.setattr(
        source_handoff, "Boto3R2Store", lambda **_: pytest.fail("unneeded source store")
    )
    monkeypatch.setattr(http, "JQuantsHTTP", lambda *_: pytest.fail("unneeded provider client"))
    argv = [command, "--source", "jquants-price", "--directory", str(tmp_path / "route")]
    if asof is not None:
        argv.extend(("--asof", asof))
    assert source_handoff.main(argv) == 1
    assert not (tmp_path / "route").exists()
    captured = capsys.readouterr()
    assert not captured.out
    assert (
        "requires acquire with explicit --asof"
        if command != "acquire" or asof is None
        else "requires a day after its scheduled close"
    ) in captured.err


def test_current_price_is_committed_and_reported_before_interrupted_revision(tmp_path, capsys):
    store = MemoryR2Store()
    owner = PriceL1(store, tmp_path / "live")
    owner.initialize()
    prior = DAY - timedelta(days=1)

    class InterruptedClient(Client):
        def pages(self, source, params):
            if date.fromisoformat(params["date"]) == prior:
                assert json.loads(capsys.readouterr().out) == {
                    "asof": DAY.isoformat(),
                    "source": "daily_bars",
                    "target_receipt": "changed",
                    "received_raw_rows": 1,
                }
                raise KeyboardInterrupt
            yield from super().pages(source, params)

    with pytest.raises(KeyboardInterrupt):
        acquire_price_native(
            owner,
            start=prior,
            end=DAY,
            revision_overlap_days=7,
            client=InterruptedClient(),
            clock=lambda: AT,
            current_target_first=True,
        )
    fixed = owner.fixed()
    assert set(fixed.value()["scopes"]) == {DAY.isoformat()}
    assert next(fixed.requests(store, days=[DAY])).request.records()[0]["C"] == 100


def test_final_rate_limit_halts_shared_quota_after_preserving_price_failure(tmp_path):
    from baibai_engine.data_collection.providers.jquants.contracts import JQuantsRateLimitError

    class LimitedClient(Client):
        def pages(self, source, params):
            raise JQuantsRateLimitError("quota exhausted")
            yield

    store = MemoryR2Store()
    owner = PriceL1(store, tmp_path)
    owner.initialize()
    report = acquire_price_native(
        owner, start=DAY, end=DAY, revision_overlap_days=0, client=LimitedClient(), clock=lambda: AT
    )
    assert report["failed"] == report["halted"] == 1
    assert next(owner.fixed().requests(store, days=[DAY])).error == "JQuantsRateLimitError"


def test_price_cli_acquisition_replay_and_fixed_head_rebuild(tmp_path, monkeypatch, mocker):
    import pyarrow.parquet as pq

    from baibai_jobs import cli
    from baibai_jobs.acquisition import jquants_full_day_native
    from baibai_jobs.acquisition import jquants_price_native as acquisition
    from baibai_jobs.integration import price_native as integration

    store = MemoryR2Store()
    monkeypatch.setattr(acquisition, "Boto3R2Store", lambda **_: store)
    monkeypatch.setattr(integration, "Boto3R2Store", lambda **_: store)
    monkeypatch.setattr(acquisition, "JQuantsHTTP", lambda _: Client())
    work = str(tmp_path / "work")
    writes = mocker.spy(jquants_full_day_native, "write_json_atomic")
    assert cli.main(["jquants-price-native", "initialize", "--directory", work]) == 0
    assert (
        cli.main(
            [
                "jquants-price-native",
                "acquire",
                "--directory",
                work,
                "--start",
                DAY.isoformat(),
                "--end",
                DAY.isoformat(),
            ]
        )
        == 0
    )
    assert [len(call.args[1]["pages"]) for call in writes.call_args_list] == [0, 1]
    assert cli.main(["jquants-price-native", "commit-work", "--directory", work]) == 0
    assert (
        cli.main(
            [
                "rebuild-price-native",
                "--work-directory",
                str(tmp_path / "read"),
                "--start",
                DAY.isoformat(),
                "--end",
                DAY.isoformat(),
                "--output",
                str(tmp_path / "output"),
            ]
        )
        == 0
    )
    assert pq.read_table(tmp_path / "output" / "daily_bars.parquet").to_pylist()[0]["close"] == 100
    assert (tmp_path / "output" / "head.json").read_bytes() == PriceL1(
        store, tmp_path / "cold"
    ).fixed().payload


@pytest.mark.parametrize("conflict", [False, True])
def test_native_storage_or_writer_failure_stops_before_other_sources(
    tmp_path, monkeypatch, conflict
):
    import baibai_engine.data_collection.providers.jquants.http as http
    import baibai_engine.storage.snapshots.objects as objects
    import baibai_jobs.acquisition.jquants_price_native as acquisition
    import baibai_jobs.integration.source_handoff as handoff
    from baibai_engine.storage.objects.r2 import LakeCASConflict, R2Error

    store = MemoryR2Store()
    native_market_dependencies(store, tmp_path, monkeypatch)
    monkeypatch.setattr(handoff, "Boto3R2Store", lambda **_: store)
    monkeypatch.setattr(http, "JQuantsHTTP", lambda _: Client())
    failure = LakeCASConflict if conflict else R2Error

    def failed(*args, **kwargs):
        raise failure("storage failed")

    monkeypatch.setattr(acquisition, "acquire_price_native", failed)
    from baibai_jobs.acquisition import jquants_master_native

    monkeypatch.setattr(
        jquants_master_native,
        "acquire_master_native",
        lambda *a, **kw: pytest.fail("another source started after global storage failure"),
    )
    monkeypatch.setattr(
        objects, "open_lake", lambda **_: pytest.fail("legacy started after global storage failure")
    )
    with pytest.raises(failure, match="storage failed"):
        handoff._acquire_market_l1(DAY, tmp_path / "work")
