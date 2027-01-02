"""Read retained SIP evidence without a separate report or selection."""

import json
import socket
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from uuid import UUID

import pytest
from tests.helpers.r2_store import CheckedMemoryR2Store
from tools.experiments import us_research_report
from tools.experiments.us_research_report import main

from baibai_engine.data_collection.providers.alpaca_sip_native import PREFIX
from baibai_engine.primitives.json import canonical_json
from baibai_engine.storage.objects.r2 import R2Error

_DAY = date(2026, 11, 27)
_PUBLISHED = datetime(2026, 11, 28, 13, tzinfo=UTC)


@pytest.fixture
def retained_sip():
    instrument = UUID(int=1)
    context = {
        "ticker": "GOOGL",
        "venue": "XNAS",
        "session_et": _DAY.isoformat(),
        "cutoff_at": "2026-11-28T14:00:00Z",
        "quote": {
            "origin": "alpaca_sip_daily_close",
            "basis": "retained_l1_daily_aggregate_unadjusted",
            "symbol": "GOOGL",
            "session_et": _DAY.isoformat(),
            "price_usd": "119.94",
            "observed_at": "2026-11-27T18:20:00Z",
            "native_response_sha256": "a" * 64,
            "venue": "XNAS",
            "instrument_id": f"us:alpaca:{instrument}",
        },
    }
    bar = {
        "asset_id": str(instrument),
        "mic": "XNAS",
        "symbol": "GOOGL",
        "open": "117",
        "high": "121",
        "low": "116",
        "close": "119.94",
        "volume": "200",
        "received_at": "2026-11-27T18:20:00Z",
        "receipt_sha256": "a" * 64,
    }
    day = {
        "session": _DAY.isoformat(),
        "closed_at": "2026-11-27T18:00:00Z",
        "scope_sha256": "b" * 64,
        "bars": [bar],
        "missing": [],
        "unverified": [],
    }
    return context, day, bar


def _read_retained_quote(context):
    return [
        "retained-close",
        "--session",
        context["session_et"],
        "--instrument-id",
        context["quote"]["instrument_id"],
        "--venue",
        context["venue"],
        "--ticker",
        context["ticker"],
        "--cutoff",
        context["cutoff_at"],
    ]


def test_current_native_sip_reads_without_querying_alpaca(capsys, monkeypatch, retained_sip):
    context, day, bar = retained_sip

    def no_network(*_args, **_kwargs):
        pytest.fail("using retained evidence attempted a provider connection")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    store = CheckedMemoryR2Store()
    monkeypatch.setattr(us_research_report, "Boto3R2Store", lambda *, bucket: store)
    key = f"{PREFIX}{_DAY}.json"
    day["bars"].append({**bar, "symbol": "GOOG", "asset_id": str(UUID(int=2))})
    store.store_object(key, canonical_json(day).encode())
    assert main(_read_retained_quote(context), now=_PUBLISHED + timedelta(days=1)) == 0
    projected = json.loads(capsys.readouterr().out)
    assert projected == context["quote"]

    # A late receipt for another instrument does not change GOOGL's source.
    day["bars"][1]["received_at"] = "2026-11-28T14:00:00.000001Z"
    store.store_object(key, canonical_json(day).encode())
    assert main(_read_retained_quote(context), now=_PUBLISHED + timedelta(days=1)) == 0
    assert json.loads(capsys.readouterr().out) == projected


@pytest.mark.parametrize(
    ("fault", "result"),
    [
        ("zero volume", "zero_volume"),
        ("not returned", "not_returned"),
        ("fetch failed", "capture_unverified"),
        ("wrong instrument", "outside_scope"),
        ("not saved", "not_saved"),
    ],
)
def test_native_daily_close_never_substitutes_for_a_missing_trade(
    capsys, monkeypatch, retained_sip, fault, result
):
    context, day, bar = retained_sip
    store = CheckedMemoryR2Store()
    monkeypatch.setattr(us_research_report, "Boto3R2Store", lambda *, bucket: store)
    day["bars"] = []
    if fault == "zero volume":
        day["zero_volume"] = [{**bar, "volume": "0"}]
    elif fault == "not returned":
        day["missing"] = [bar["asset_id"]]
    elif fault == "fetch failed":
        day["unverified"] = [bar["asset_id"]]
    elif fault == "wrong instrument":
        day["bars"] = [{**bar, "asset_id": str(UUID(int=2))}]
    if fault != "not saved":
        store.store_object(f"{PREFIX}{_DAY}.json", canonical_json(day).encode())
    assert main(_read_retained_quote(context), now=_PUBLISHED + timedelta(days=1)) == 2
    assert capsys.readouterr() == ("", f"FAIL US native daily close: {result}\n")


def test_retained_close_batch_shares_one_day_and_preserves_single_quote_and_missing_reason(
    tmp_path, capsys, monkeypatch, retained_sip
):
    context, day, bar = retained_sip
    day["bars"].append(
        {
            **bar,
            "asset_id": str(UUID(int=2)),
            "symbol": "GOOG",
            "close": "119.9",
            "open": "120",
            "high": "120.1",
            "low": "118.0001",
            "volume": "305.5",
        }
    )
    day["zero_volume"] = [{**bar, "asset_id": str(UUID(int=3)), "symbol": "ZERO", "volume": "0"}]
    day["missing"] = [str(UUID(int=4))]
    day["unverified"] = [str(UUID(int=5))]
    body = canonical_json(day).encode()
    digest = sha256(body).hexdigest()
    key = f"{PREFIX}{_DAY}.json"
    store = CheckedMemoryR2Store()
    store.store_object(key, body)
    monkeypatch.setattr(us_research_report, "Boto3R2Store", lambda *, bucket: store)
    now = _PUBLISHED + timedelta(days=1)
    base = ["retained-close", "--session", _DAY.isoformat(), "--cutoff", context["cutoff_at"]]
    cases = [(1, "GOOGL"), (2, "GOOG"), (3, "ZERO"), (4, "MISS"), (5, "UNVER"), (6, "OUT")]
    singles = []
    for number, ticker in cases:
        instrument = f"us:alpaca:{UUID(int=number)}"
        status = main(
            [*base, "--instrument-id", instrument, "--venue", "XNAS", "--ticker", ticker], now=now
        )
        output = capsys.readouterr()
        value = {"instrument_id": instrument, "venue": "XNAS", "ticker": ticker}
        if status == 0:
            singles.append(
                {
                    **value,
                    "quote": json.loads(output.out),
                    "reported_daily_aggregate": {
                        "open_usd": "117" if number == 1 else "120",
                        "low_usd": "116" if number == 1 else "118.0001",
                        "high_usd": "121" if number == 1 else "120.1",
                        "volume_shares": "200" if number == 1 else "305.5",
                    },
                }
            )
        else:
            assert status == 2
            singles.append({**value, "quote": None, "reason": output.err.strip().split(": ")[-1]})
    assert store.get_keys == [key] * len(cases)
    store.get_keys.clear()
    args = [*base]
    for number, ticker in cases:
        args.extend(["--listing", f"us:alpaca:{UUID(int=number)}", "XNAS", ticker])
    assert main(args, now=now) == 0
    batch = json.loads(capsys.readouterr().out)
    assert batch == {
        "session_et": _DAY.isoformat(),
        "retained_day_sha256": digest,
        "observations": singles,
    }
    assert [s["reason"] for s in singles if s["quote"] is None] == [
        "zero_volume",
        "not_returned",
        "capture_unverified",
        "outside_scope",
    ]
    assert store.get_keys == [key]
    # Fixed saved bytes have the same semantics with no second R2 read.
    local = tmp_path / "retained-day.json"
    local.write_bytes(body)
    store.get_keys.clear()
    local_flags = ["--retained-day", str(local), digest]
    assert main([*args, *local_flags], now=now) == 0
    assert json.loads(capsys.readouterr().out) == batch
    assert (
        main(
            [
                *base,
                "--instrument-id",
                f"us:alpaca:{UUID(int=1)}",
                "--venue",
                "XNAS",
                "--ticker",
                "GOOGL",
                *local_flags,
            ],
            now=now,
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out) == singles[0]["quote"]
    assert not store.get_keys
    assert local.read_bytes() == body


def test_retained_close_comparison_keeps_close_when_reported_range_is_inconsistent(
    tmp_path, capsys, monkeypatch, retained_sip
):
    context, day, bar = retained_sip
    bar["open"] = (
        "122"  # Deliberately inconsistent stored aggregate; not an observed provider defect.
    )
    body = canonical_json(day).encode()
    digest = sha256(body).hexdigest()
    local = tmp_path / "retained-day.json"
    local.write_bytes(body)
    monkeypatch.setattr(us_research_report, "Boto3R2Store", lambda **_: pytest.fail("R2 read"))
    args = [
        "retained-close",
        "--session",
        _DAY.isoformat(),
        "--cutoff",
        context["cutoff_at"],
        "--listing",
        context["quote"]["instrument_id"],
        context["venue"],
        context["ticker"],
        "--retained-day",
        str(local),
        digest,
    ]
    assert main(args, now=_PUBLISHED + timedelta(days=1)) == 0
    (row,) = json.loads(capsys.readouterr().out)["observations"]
    assert row["quote"] == context["quote"]
    assert row["reported_daily_aggregate"] == {
        "open_usd": None,
        "low_usd": None,
        "high_usd": None,
        "volume_shares": "200",
    }
    assert local.read_bytes() == body


def test_retained_close_batch_refuses_ambiguous_listing_and_unconfirmed_local_input(
    tmp_path, capsys, monkeypatch, retained_sip
):
    context, day, _ = retained_sip
    body = canonical_json(day).encode()
    digest = sha256(body).hexdigest()
    local = tmp_path / "retained-day.json"
    local.write_bytes(body)
    monkeypatch.setattr(us_research_report, "Boto3R2Store", lambda **_: pytest.fail("R2 read"))
    now = _PUBLISHED + timedelta(days=1)
    base = ["retained-close", "--session", _DAY.isoformat(), "--cutoff", context["cutoff_at"]]
    target = ["--listing", f"us:alpaca:{UUID(int=1)}", "XNAS", "GOOGL"]
    for flags in ([*target, *target], [*target, "--ticker", "GOOGL"]):
        with pytest.raises(SystemExit) as error:
            main([*base, *flags], now=now)
        assert error.value.code == 2
    capsys.readouterr()
    assert main([*base, *target, "--retained-day", str(local), "f" * 64], now=now) == 2
    assert capsys.readouterr().out == ""
    wrong = ["--listing", f"us:alpaca:{UUID(int=1)}", "XNYS", "GOOGL"]
    assert main([*base, *wrong, "--retained-day", str(local), digest], now=now) == 2
    assert capsys.readouterr().out == ""
    late = ["retained-close", "--session", _DAY.isoformat(), "--cutoff", "2026-11-27T18:10:00Z"]
    assert main([*late, *target, "--retained-day", str(local), digest], now=now) == 2
    assert capsys.readouterr().out == ""
    assert (
        main(
            [
                "retained-close",
                "--session",
                "2026-11-26",
                "--cutoff",
                context["cutoff_at"],
                *target,
                "--retained-day",
                str(local),
                digest,
            ],
            now=now,
        )
        == 2
    )
    assert capsys.readouterr().out == ""
    assert local.read_bytes() == body


def test_native_close_distinguishes_unavailable_storage(capsys, monkeypatch, retained_sip):
    context, _, _ = retained_sip
    args = _read_retained_quote(context)
    monkeypatch.delenv("R2_ACCOUNT_ID", raising=False)
    assert main(args, now=_PUBLISHED + timedelta(days=1)) == 2
    assert capsys.readouterr() == ("", "FAIL US native daily close storage\n")

    class ReadDenied(CheckedMemoryR2Store):
        def get_checked_object(self, key, *, max_bytes):
            self.get_keys.append(key)
            raise R2Error("private R2 response", http_status=403)

    store = ReadDenied()
    monkeypatch.setattr(us_research_report, "Boto3R2Store", lambda *, bucket: store)
    assert main(args, now=_PUBLISHED + timedelta(days=1)) == 2
    assert capsys.readouterr() == ("", "FAIL US native daily close storage\n")
    assert store.get_keys == [f"{PREFIX}{_DAY}.json"]
    assert not store.put_keys


@pytest.mark.parametrize("fault", ["wrong ticker", "wrong venue", "wrong SHA"])
def test_native_daily_close_requires_the_exact_observed_listing_and_verified_day(
    capsys, monkeypatch, retained_sip, fault
):
    context, day, bar = retained_sip
    if fault == "wrong ticker":
        bar["symbol"] = "GOOG"
    elif fault == "wrong venue":
        bar["mic"] = "XNYS"
    store = CheckedMemoryR2Store()
    monkeypatch.setattr(us_research_report, "Boto3R2Store", lambda *, bucket: store)
    store.store_object(
        f"{PREFIX}{_DAY}.json",
        canonical_json(day).encode(),
        sha256="c" * 64 if fault == "wrong SHA" else None,
    )
    assert main(_read_retained_quote(context), now=_PUBLISHED + timedelta(days=1)) == 2
    assert capsys.readouterr().out == ""


def test_read_retained_quote_requires_available_at_actual_cutoff(capsys, monkeypatch, retained_sip):
    context, day, _ = retained_sip
    store = CheckedMemoryR2Store()
    monkeypatch.setattr(us_research_report, "Boto3R2Store", lambda *, bucket: store)
    key = f"{PREFIX}{_DAY}.json"
    store.store_object(key, canonical_json(day).encode())
    context["cutoff_at"] = "2026-11-27T18:19:59Z"  # The actual bar arrived one second later.
    assert main(_read_retained_quote(context), now=_PUBLISHED) == 2
    assert capsys.readouterr() == ("", "FAIL US native daily close\n")
    context["cutoff_at"] = "2026-11-29T00:00:00Z"  # Do not even read at a future cutoff.
    assert main(_read_retained_quote(context), now=_PUBLISHED) == 2
    assert capsys.readouterr() == ("", "FAIL US native daily close\n")
    assert store.get_keys == [key]
    assert not store.put_keys
    # A completed response without this listing is not a known absence before the close.
    day["missing"] = [day["bars"].pop()["asset_id"]]
    store.store_object(key, canonical_json(day).encode())
    context["cutoff_at"] = "2026-11-27T17:30:00Z"  # Still trading; early close is 18:00Z.
    assert main(_read_retained_quote(context), now=_PUBLISHED) == 2
    assert capsys.readouterr() == ("", "FAIL US native daily close\n")
