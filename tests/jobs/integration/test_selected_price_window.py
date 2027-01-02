"""Selected historical evidence through the actual native owners (synthetic receipts).

The ticker names and values below are fixture inputs, not recovered market history.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from tests.helpers.lake_release import market_store
from tests.helpers.model_generation import fixture_plan
from tests.helpers.r2_store import MemoryR2Store

from baibai_engine.data_collection.providers.jquants.calendar_native import (
    HEAD_KEY as CALENDAR_HEAD,
)
from baibai_engine.data_collection.providers.jquants.calendar_native import (
    PREFIX as CALENDAR_PREFIX,
)
from baibai_engine.data_collection.providers.jquants.calendar_native import (
    CalendarAttempt,
    CalendarL1,
)
from baibai_engine.data_collection.providers.jquants.contracts import JQuantsPage
from baibai_engine.data_collection.providers.jquants.price_native import (
    HEAD_KEY as PRICE_HEAD,
)
from baibai_engine.data_collection.providers.jquants.price_native import (
    PREFIX as PRICE_PREFIX,
)
from baibai_engine.data_collection.providers.jquants.price_native import PriceAttempt, PriceL1
from baibai_engine.machine_analysis.generation.contracts import (
    GenerationMetadata,
    InputSnapshot,
    ModelGenerationStream,
)
from baibai_engine.machine_analysis.generation.price_inputs import (
    read_price_input,
    retain_price_input,
)
from baibai_engine.machine_analysis.generation.store import ModelGenerationStore
from baibai_engine.primitives.json import canonical_json
from baibai_engine.storage.objects.r2 import LakePublishError
from baibai_jobs import cli as jobs_cli
from baibai_jobs.integration import price_native
from baibai_jobs.integration.calendar_native import fixed_input
from baibai_jobs.integration.price_native import model_input, selected_price_window

FIRST = date(2026, 12, 1)
END = date(2026, 12, 8)
ASOF = date(2026, 12, 10)
AT = datetime(2026, 12, 10, 9, tzinfo=UTC)
CALENDAR_AT = datetime(2026, 12, 1, tzinfo=UTC)
TICKERS = ("9414", "7792")


def _day(number):
    return FIRST.replace(day=number)


def _price_row(day, ticker, *, low=950, factor=1.0, **changes):
    return {
        "Code": ticker + "0",
        "Date": day.isoformat(),
        "O": 980,
        "H": 990,
        "L": low,
        "C": 982,
        "Vo": 100,
        "Va": 98200,
        "AdjFactor": factor,
        "ExRT": None,
        **changes,
    }


def _price_attempt(identity, day, rows, *, at=None, partial=False):
    at = at or datetime.combine(day, datetime.min.time(), UTC) + timedelta(hours=7)
    payload = {"data": rows, **({"pagination_key": "missing"} if partial else {})}
    return PriceAttempt(
        identity,
        day,
        at,
        (JQuantsPage("daily_bars", {"date": day.isoformat()}, at, json.dumps(payload).encode()),),
    )


def _calendar_attempt(identity, first, last, *, at=CALENDAR_AT, absent=()):
    days = tuple(first + timedelta(days=i) for i in range((last - first).days + 1))
    rows = [
        {"Date": day.isoformat(), "HolDiv": "0" if day.weekday() >= 5 else "1"}
        for day in days
        if day not in absent
    ]
    query = {"from": first.isoformat(), "to": last.isoformat()}
    return CalendarAttempt(
        identity,
        first,
        last,
        at,
        (JQuantsPage("market_calendar", query, at, json.dumps({"data": rows}).encode()),),
    )


def _no_trade(day, ticker):
    return _price_row(day, ticker, **dict.fromkeys(("O", "H", "L", "C", "Vo", "Va")))


@pytest.fixture
def fixed_window(tmp_path):
    store = MemoryR2Store()
    calendar = CalendarL1(store, tmp_path / "calendar-owner")
    calendar.initialize()
    outside = date(2026, 11, 27)
    calendar.commit([_calendar_attempt("calendar-outside-before", outside, outside)])
    calendar.commit([_calendar_attempt("calendar-window", FIRST, END, absent=(_day(6),))])
    # A later equal confirmation has its own identity and clock, not a replacement
    # raw adopted body. The selected read must preserve both.
    calendar.commit(
        [
            _calendar_attempt(
                "calendar-equal",
                FIRST,
                END,
                absent=(_day(6),),
                at=CALENDAR_AT + timedelta(minutes=1),
            )
        ]
    )
    calendar.commit([_calendar_attempt("calendar-outside-after", _day(9), ASOF)])
    calendar_head = calendar.fixed()
    calendar_saved = fixed_input(
        store,
        calendar_head,
        as_of=ASOF,
        evaluated_at=CALENDAR_AT + timedelta(minutes=2),
    )

    prices = PriceL1(store, tmp_path / "price-owner")
    prices.initialize()
    prices.commit([_price_attempt("price-outside-before", outside, [_price_row(outside, "9414")])])
    prices.commit(
        [
            _price_attempt(
                "price-valid",
                FIRST,
                [_price_row(FIRST, "9414"), _no_trade(FIRST, "7792")],
            ),
            _price_attempt(
                "price-split",
                _day(2),
                [
                    _price_row(_day(2), "9414", low=960, factor=0.5, ExRT="1"),
                    _price_row(_day(2), "7792", Vo=0, Va=0),
                ],
            ),
            _price_attempt(
                "price-invalid",
                _day(3),
                [
                    _price_row(_day(3), "9414", O="not-a-price"),
                    {
                        key: value
                        for key, value in _price_row(_day(3), "7792", ExRT="9").items()
                        if key != "AdjFactor"
                    },
                    # Missing five fields is not six explicit no-trade nulls.
                    {"Code": "43800", "Date": _day(3).isoformat(), "O": None},
                    # An excluded secondary issue is not primary ticker evidence.
                    {**_price_row(_day(3), "9414"), "Code": "94141"},
                ],
            ),
            _price_attempt(
                "price-before-close",
                _day(4),
                [_no_trade(_day(4), "9414")],
                at=datetime(2026, 12, 4, 3, tzinfo=UTC),
            ),
            _price_attempt(
                "price-prior-valid",
                _day(7),
                [_price_row(_day(7), "9414", ExRT="3", factor=0.9)],
            ),
            # One original outside the requested subjects/day shares this pack.
            _price_attempt("price-outside-same-pack", _day(9), [_price_row(_day(9), "9414")]),
        ]
    )
    prices.commit(
        [
            _price_attempt(
                "price-failed",
                _day(7),
                [],
                at=datetime(2026, 12, 7, 8, tzinfo=UTC),
                partial=True,
            )
        ]
    )
    prices.commit(
        [
            _price_attempt(
                "price-held",
                _day(2),
                [_price_row(_day(2), "9414", C=981)],
            )
        ]
    )
    prices.commit([_price_attempt("price-outside-after", ASOF, [_price_row(ASOF, "9414")])])
    price_head = prices.fixed()
    market = market_store(tmp_path / "fixture-market.sqlite")
    price_saved = model_input(
        store,
        price_head,
        as_of=ASOF,
        evaluated_at=AT,
        market=market,
        calendar_input=calendar_saved,
    )
    metadata = GenerationMetadata(
        schema_version=2,
        generation_id="synthetic-fixed-price-generation",
        as_of=ASOF,
        evaluation_time=AT,
        inputs={"price": price_saved, "calendar": calendar_saved},
        subject_plan=fixture_plan(stocks=TICKERS),
    )
    runs = tmp_path / "fixed-runs.sqlite"
    assert (
        ModelGenerationStore(runs)
        .publish_stream(ModelGenerationStream(metadata, TICKERS, ()))
        .created
    )
    expected_price = price_head.value()
    expected_calendar = calendar_head.value()
    # Current mutable head/subsequent correction must not be consulted.
    del store.values[PRICE_HEAD], store.values[CALENDAR_HEAD]
    store.get_keys.clear()
    store.put_keys.clear()
    store.delete_keys.clear()
    return store, metadata, runs, expected_price, expected_calendar


def _read(window, **overrides):
    store, metadata, *_ = window
    return selected_price_window(
        store,
        metadata,
        **{"tickers": TICKERS, "start": FIRST, "end": END, "known_at": AT, **overrides},
    )


def _pack(prefix, receipt):
    return prefix + "packs/" + receipt["pack"] + ".json.gz"


def _args(runs, metadata):
    return [
        "--generation-id",
        metadata.generation_id,
        "--runs-path",
        str(runs),
        "--ticker",
        "9414",
        "--ticker",
        "7792",
        "--start",
        FIRST.isoformat(),
        "--end",
        END.isoformat(),
        "--known-at",
        AT.isoformat(),
    ]


def _mirror_selected(store, mirror):
    # Preserve exactly what the fixed remote window read, including metadata.
    assert PRICE_HEAD not in store.get_keys
    assert CALENDAR_HEAD not in store.get_keys
    for key in set(store.get_keys):
        path = mirror / key
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(store.values[key].body)


def _forbid_r2(monkeypatch):
    def no_r2(**_):
        pytest.fail("local price window constructed R2")

    monkeypatch.setattr(price_native, "Boto3R2Store", no_r2)


def test_local_selected_cli_matches_fixed_remote_receipts_and_literal_prices(
    fixed_window, monkeypatch, tmp_path, capsys
):
    store, metadata, runs, *_ = fixed_window
    monkeypatch.setattr(price_native, "Boto3R2Store", lambda **_: store)
    before = hashlib.sha256(runs.read_bytes()).hexdigest()
    args = [
        "rebuild-price-native",
        *_args(runs, metadata),
        "--buy-limit",
        "9414=950",
        "--buy-limit",
        "7792=950",
    ]
    assert jobs_cli.main(args) == 0
    remote = capsys.readouterr().out
    mirror = tmp_path / "mirror"
    _mirror_selected(store, mirror)
    _forbid_r2(monkeypatch)
    operations = (store.get_keys[:], store.head_keys[:])
    assert jobs_cli.main([*args, "--native-mirror", str(mirror)]) == 0
    assert tuple(capsys.readouterr()) == (remote, "")
    assert operations == (store.get_keys, store.head_keys)
    assert not store.put_keys
    assert not store.delete_keys
    assert hashlib.sha256(runs.read_bytes()).hexdigest() == before


@pytest.mark.parametrize(
    ("family", "kind", "damage"),
    [
        ("price", "selections", "missing"),
        ("calendar", "months", "corrupt"),
        ("price", "packs", "corrupt"),
        ("calendar", "packs", "missing"),
        ("price", "packs", "outside"),
    ],
)
def test_local_selected_cli_does_not_replace_missing_or_corrupt_fixed_evidence(
    fixed_window, family, kind, damage, monkeypatch, tmp_path, capsys
):
    store, metadata, runs, *_ = fixed_window
    _read(fixed_window)
    mirror = tmp_path / "mirror"
    _mirror_selected(store, mirror)
    _forbid_r2(monkeypatch)
    if kind == "packs":
        prefix = (PRICE_PREFIX if family == "price" else CALENDAR_PREFIX) + "packs/"
    else:
        source = "price" if family == "price" else "market-calendar"
        prefix = f"fixed-inputs/jquants-{source}/v1/{kind}/"
    key = next(key for key in store.get_keys if key.startswith(prefix))
    path = mirror / key
    if damage == "missing":
        path.unlink()
    elif damage == "corrupt":
        body = path.read_bytes()
        path.write_bytes(body[:-1] + bytes([body[-1] ^ 1]))
    else:
        outside = tmp_path / "outside"
        path.rename(outside)
        path.symlink_to(outside)
    assert price_native.main([*_args(runs, metadata), "--native-mirror", str(mirror)]) == 1
    assert tuple(capsys.readouterr()) == ("", "price native rebuild failed: LakePublishError\n")
    assert not store.put_keys
    assert not store.delete_keys


def test_selected_cli_reads_exact_requested_packs_once_and_no_writes(
    fixed_window, monkeypatch, capsys
):
    store, metadata, runs, price_head, calendar_head = fixed_window
    monkeypatch.setattr(price_native, "Boto3R2Store", lambda **_: store)
    before = hashlib.sha256(runs.read_bytes()).hexdigest()
    decoded = []
    original = PriceAttempt.from_value

    def track(value):
        decoded.append(value["request_id"])
        return original(value)

    monkeypatch.setattr(PriceAttempt, "from_value", track)
    assert price_native.main(_args(runs, metadata)) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["generation_id"] == metadata.generation_id
    assert result["inputs"] == {
        name: identity.model_dump(mode="json") for name, identity in metadata.inputs.items()
    }
    assert result["evaluation_time"] == result["known_at"] == AT.isoformat()
    assert result["tickers"] == list(TICKERS)
    days = result["days"]
    assert [day["date"] for day in days] == [_day(i).isoformat() for i in range(1, 9)]
    assert [day["calendar"]["state"] for day in days] == [
        "open",
        "open",
        "open",
        "open",
        "closed",
        "unknown",
        "open",
        "open",
    ]
    assert [row["state"] for row in days[0]["price"]["rows"]] == ["priced", "no_trade"]
    assert days[0]["price"]["rows"][0]["reported_rows"] == [_price_row(FIRST, "9414")]
    assert days[0]["price"]["rows"][1]["reported_rows"] == [_no_trade(FIRST, "7792")]
    assert days[0]["price"]["complete"]
    assert days[1]["price"]["rows"][0]["reported_rows"][0]["AdjFactor"] == 0.5
    assert days[1]["price"]["rows"][0]["reported_rows"][0]["ExRT"] == "1"
    assert days[1]["price"]["rows"][1]["state"] == "invalid"
    assert not days[1]["price"]["complete"]  # same-time competing held receipt
    assert days[2]["price"]["rows"][0]["state"] == "invalid"
    assert days[2]["price"]["rows"][0]["reported_rows"][0]["O"] == "not-a-price"
    assert days[2]["price"]["rows"][1]["state"] == "priced"  # unrelated rejection
    assert "AdjFactor" not in days[2]["price"]["rows"][1]["reported_rows"][0]
    assert days[2]["price"]["rows"][1]["reported_rows"][0]["ExRT"] == "9"
    assert days[2]["price"]["projection_status"] == "partial"
    assert not days[2]["price"]["complete"]
    assert days[3]["price"]["projection_status"] == "provisional"
    assert all(row["state"] == "unavailable" for row in days[3]["price"]["rows"])
    assert days[3]["price"]["rows"][0]["reported_rows"] == [_no_trade(_day(4), "9414")]
    assert days[3]["price"]["rows"][1]["reported_rows"] == []
    assert all(not day["price"]["complete"] for day in (days[4], days[5], days[7]))
    assert days[6]["price"]["rows"][0]["state"] == "priced"
    assert days[6]["price"]["rows"][0]["reported_rows"][0]["ExRT"] == "3"
    assert days[6]["price"]["rows"][1]["state"] == "missing"
    assert not days[6]["price"]["complete"]  # later failed attempt retained
    assert result["price_receipts"]["price-valid"]["received_at"] == "2026-12-01T07:00:00+00:00"
    assert result["price_receipts"]["price-held"]["status"] == "held"
    assert not result["price_receipts"]["price-held"]["raw_verified"]
    assert result["price_receipts"]["price-failed"]["status"] == "incomplete"
    assert result["price_receipts"]["price-failed"]["received_at"] is None
    assert result["calendar_receipts"]["calendar-window"]["received_at"] == CALENDAR_AT.isoformat()
    assert days[0]["calendar"]["scope"]["confirmation_id"] == "calendar-equal"
    assert result["calendar_receipts"]["calendar-equal"]["received_at"] is None
    assert not result["calendar_receipts"]["calendar-equal"]["raw_verified"]
    expected_price_ids = {
        "price-valid",
        "price-split",
        "price-invalid",
        "price-before-close",
        "price-prior-valid",
        "price-failed",
    }
    expected_packs = {
        _pack(PRICE_PREFIX, price_head["receipts"][identity]) for identity in expected_price_ids
    } | {_pack(CALENDAR_PREFIX, calendar_head["receipts"]["calendar-window"])}
    assert Counter(key for key in store.get_keys if "/packs/" in key) == Counter(expected_packs)
    assert Counter(decoded) == Counter(expected_price_ids)
    assert PRICE_HEAD not in store.get_keys
    assert CALENDAR_HEAD not in store.get_keys
    assert not store.put_keys
    assert not store.delete_keys
    assert hashlib.sha256(runs.read_bytes()).hexdigest() == before


@pytest.mark.parametrize(
    "fault", ["price-digest", "calendar-digest", "cutoff", "outside", "duplicate"]
)
def test_invalid_selected_envelopes_stop_before_any_source_read(fixed_window, fault):
    store, metadata, *_ = fixed_window
    kwargs = {"tickers": TICKERS, "start": FIRST, "end": END, "known_at": AT}
    if fault.endswith("-digest"):
        name = fault.removesuffix("-digest")
        metadata = metadata.model_copy(
            update={
                "inputs": {
                    **metadata.inputs,
                    name: metadata.inputs[name].model_copy(update={"sha256": "0" * 64}),
                }
            }
        )
    elif fault == "cutoff":
        kwargs["known_at"] = AT - timedelta(microseconds=1)
    elif fault == "outside":
        kwargs["end"] = ASOF + timedelta(days=1)
    else:
        kwargs["tickers"] = ("9414", "9414")
    with pytest.raises(ValueError, match=r"digest|digest-verified|fixed JP|distinct tickers"):
        selected_price_window(store, metadata, **kwargs)
    assert store.get_keys == store.put_keys == []


@pytest.mark.parametrize("source", ["price", "calendar"])
@pytest.mark.parametrize("fault", ["missing", "corrupt"])
def test_selected_corrupt_original_is_not_an_unobserved_price_day(fixed_window, source, fault):
    store, _, _, price_head, calendar_head = fixed_window
    key = (
        _pack(PRICE_PREFIX, price_head["receipts"]["price-valid"])
        if source == "price"
        else _pack(CALENDAR_PREFIX, calendar_head["receipts"]["calendar-window"])
    )
    if fault == "missing":
        del store.values[key]
    else:
        body = store.values[key].body
        store.values[key] = replace(store.values[key], body=body[:-1] + bytes([body[-1] ^ 1]))
    with pytest.raises(LakePublishError, match=r"pack is unavailable|failed integrity"):
        _read(fixed_window)
    assert not store.put_keys
    assert not store.delete_keys


def test_missing_native_fields_are_invalid_not_no_trade(fixed_window):
    result = _read(fixed_window, tickers=("4380",), start=_day(3), end=_day(3))
    row = result["days"][0]["price"]["rows"][0]
    assert row == {
        "ticker": "4380",
        "state": "invalid",
        "reported_rows": [{"Code": "43800", "Date": _day(3).isoformat(), "O": None}],
    }


def test_selected_buy_limits_share_one_verified_read_and_keep_old_wire(
    fixed_window, monkeypatch, capsys
):
    store, metadata, runs, *_ = fixed_window
    monkeypatch.setattr(price_native, "Boto3R2Store", lambda **_: store)
    args = _args(runs, metadata)
    args[args.index("--end") + 1] = FIRST.isoformat()
    assert price_native.main(args) == 0
    previous = capsys.readouterr().out
    ids = list(store.get_keys)
    store.get_keys.clear()
    assert (
        price_native.main(
            [
                *args,
                "--buy-limit",
                "9414=951",
                "--buy-limit",
                "9414=950",
                "--buy-limit",
                "9414=949",
                "--buy-limit",
                "9414=980",
                "--buy-limit",
                "9414=981",
                "--buy-limit",
                "7792=950",
            ]
        )
        == 0
    )
    result = json.loads(capsys.readouterr().out)
    summaries = result.pop("buy_limit_comparisons")
    assert result == json.loads(previous)
    assert json.dumps(result, allow_nan=False) + "\n" == previous
    assert store.get_keys == ids
    assert not store.put_keys
    assert not store.delete_keys
    assert [(item["ticker"], item["limit_yen"]) for item in summaries] == [
        ("9414", "951"),
        ("9414", "950"),
        ("9414", "949"),
        ("9414", "980"),
        ("9414", "981"),
        ("7792", "950"),
    ]
    assert [item["reported_low_comparison"] for item in summaries] == [
        dict(below=1, equal=0, above=0, no_trade=0, open_sessions=1),
        dict(below=0, equal=1, above=0, no_trade=0, open_sessions=1),
        dict(below=0, equal=0, above=1, no_trade=0, open_sessions=1),
        dict(below=1, equal=0, above=0, no_trade=0, open_sessions=1),
        dict(below=1, equal=0, above=0, no_trade=0, open_sessions=1),
        dict(below=0, equal=0, above=0, no_trade=1, open_sessions=1),
    ]
    assert [item["reported_open_comparison"] for item in summaries] == [
        dict(below=0, equal=0, above=1, no_trade=0, open_sessions=1),
        dict(below=0, equal=0, above=1, no_trade=0, open_sessions=1),
        dict(below=0, equal=0, above=1, no_trade=0, open_sessions=1),
        dict(below=0, equal=1, above=0, no_trade=0, open_sessions=1),
        dict(below=1, equal=0, above=0, no_trade=0, open_sessions=1),
        dict(below=0, equal=0, above=0, no_trade=1, open_sessions=1),
    ]
    assert summaries[-1]["open_price_rows"]["no_trade"] == 1


def test_selected_buy_limit_distinguishes_actions_and_incomplete_rows(fixed_window):
    summaries = _read(
        fixed_window, buy_limits=(("9414", Decimal("950")), ("7792", Decimal("950")))
    )["buy_limit_comparisons"]
    first, second = summaries
    assert first["calendar_days"] == dict(open=6, closed=1, unknown=1)
    assert first["reported_share_action_dates"] == ["2026-12-02"]
    assert first["reported_rights_action_dates"] == ["2026-12-07"]
    assert first["incomplete_source_dates"] == [
        "2026-12-02",
        "2026-12-03",
        "2026-12-04",
        "2026-12-07",
        "2026-12-08",
    ]
    assert first["open_price_rows"] == dict(
        priced=3, no_trade=0, missing=0, mixed=0, invalid=1, unavailable=2
    )
    assert first["reported_low_comparison"] is None
    assert first["reported_open_comparison"] is None
    assert second["reported_share_action_dates"] == second["reported_rights_action_dates"] == []
    assert "2026-12-03" in second["unproved_comparison_dates"]  # missing factor / unknown ExRT
    assert second["open_price_rows"]["missing"] == 1
    assert second["open_price_rows"]["no_trade"] == 1
    assert second["open_price_rows"]["invalid"] == 1
    assert second["reported_low_comparison"] is None
    assert second["reported_open_comparison"] is None


def test_selected_buy_limit_never_counts_closed_days_as_missing_or_no_trade(fixed_window):
    result = _read(
        fixed_window, start=_day(5), end=_day(5), buy_limits=(("9414", Decimal("950")),)
    )["buy_limit_comparisons"][0]
    assert result["calendar_days"] == dict(open=0, closed=1, unknown=0)
    assert sum(result["open_price_rows"].values()) == 0
    assert result["reported_low_comparison"] is None
    assert result["reported_open_comparison"] is None


def test_distinct_literal_opens_do_not_erase_the_proved_low_comparison():
    raw = _price_row(FIRST, "9414")
    # Numeric normalization can represent both as the same float. The opening
    # comparison still requires a unique literal decimal, as the low does.
    repeated = {**raw, "O": "980.00000000000000001"}
    days = [
        {
            "date": FIRST.isoformat(),
            "calendar": {"state": "open"},
            "price": {
                "complete": True,
                "rows": [
                    {
                        "ticker": "9414",
                        "state": "priced",
                        "reported_rows": [raw, repeated],
                    }
                ],
            },
        }
    ]
    summary = price_native._selected_buy_limit_summaries(days, (("9414", Decimal(980)),))[0]
    assert summary["reported_low_comparison"] == dict(
        below=1, equal=0, above=0, no_trade=0, open_sessions=1
    )
    assert summary["reported_open_comparison"] is None


@pytest.mark.parametrize(
    ("fields", "share_actions", "rights", "unproved"),
    [
        ({"ExRT": "1", "AdjFactor": 0.5}, 1, 0, 0),
        ({"ExRT": "2", "AdjFactor": 2}, 1, 0, 0),
        ({"ExRT": "3", "AdjFactor": 0.9}, 0, 1, 0),
        ({"ExRT": "9", "AdjFactor": 1}, 0, 0, 1),
        ({"ExRT": None, "AdjFactor": 0.9}, 0, 0, 1),
        ({"ExRT": None, "AdjFactor": None}, 0, 0, 1),
        ({"ExRT": None, "AdjFactor": 0}, 0, 0, 1),
        ({"ExRT": None}, 0, 0, 1),
        ({"AdjFactor": 1}, 0, 0, 1),
    ],
)
def test_reported_action_or_unproved_basis_alone_prevents_comparison(
    fields, share_actions, rights, unproved
):
    # This isolates each condition from the simultaneous incomplete dates of the
    # native fixture, including an explicit no-trade row with an action.
    raw = {
        key: value
        for key, value in _no_trade(FIRST, "9414").items()
        if key not in {"ExRT", "AdjFactor"}
    }
    raw.update(fields)
    days = [
        {
            "date": FIRST.isoformat(),
            "calendar": {"state": "open"},
            "price": {
                "complete": True,
                "rows": [
                    {"ticker": "9414", "state": "no_trade", "reported_rows": [raw]},
                ],
            },
        }
    ]
    summary = price_native._selected_buy_limit_summaries(days, (("9414", Decimal(950)),))[0]
    assert summary["open_price_rows"]["no_trade"] == 1
    assert summary["incomplete_source_dates"] == []
    assert len(summary["reported_share_action_dates"]) == share_actions
    assert len(summary["reported_rights_action_dates"]) == rights
    assert len(summary["unproved_comparison_dates"]) == unproved
    assert summary["reported_low_comparison"] is None
    assert summary["reported_open_comparison"] is None


@pytest.mark.parametrize("state", ["missing", "mixed", "invalid", "unavailable"])
def test_an_unresolved_open_row_alone_does_not_shrink_denominator(state):
    raw = _price_row(FIRST, "9414", low=950.1)
    days = [
        {
            "date": FIRST.isoformat(),
            "calendar": {"state": "open"},
            "price": {
                "complete": True,
                "rows": [
                    {"ticker": "9414", "state": "priced", "reported_rows": [raw]},
                ],
            },
        },
        {
            "date": _day(2).isoformat(),
            "calendar": {"state": "open"},
            "price": {
                "complete": True,
                "rows": [
                    {"ticker": "9414", "state": state, "reported_rows": []},
                ],
            },
        },
    ]
    limit = (("9414", Decimal("950.10")),)
    summary = price_native._selected_buy_limit_summaries(days, limit)[0]
    assert summary["calendar_days"]["open"] == 2
    assert summary["open_price_rows"][state] == 1
    assert summary["reported_low_comparison"] is None
    assert summary["reported_open_comparison"] is None
    # An independently closed session is outside that denominator.
    days[1]["calendar"]["state"] = "closed"
    summary = price_native._selected_buy_limit_summaries(days, limit)[0]
    assert summary["reported_low_comparison"] == dict(
        below=0, equal=1, above=0, no_trade=0, open_sessions=1
    )
    assert summary["reported_open_comparison"] == dict(
        below=0, equal=0, above=1, no_trade=0, open_sessions=1
    )
    days[1]["calendar"]["state"] = "unknown"
    summary = price_native._selected_buy_limit_summaries(days, limit)[0]
    assert summary["calendar_days"]["unknown"] == 1
    assert summary["reported_low_comparison"] is None
    assert summary["reported_open_comparison"] is None


@pytest.mark.parametrize(
    "limits",
    [
        (("4380", Decimal("950")),),
        (("9414", Decimal("950")), ("9414", Decimal("950.0"))),
        (("9414", Decimal("NaN")),),
        (("9414", Decimal("sNaN")),),
        (("9414", Decimal("Infinity")),),
        (("9414", Decimal("0")),),
        (("9414", Decimal("-1")),),
    ],
)
def test_invalid_buy_limits_do_not_read_originals(fixed_window, limits):
    store, *_ = fixed_window
    with pytest.raises(ValueError, match="buy limits"):
        _read(fixed_window, buy_limits=limits)
    assert store.get_keys == store.put_keys == []


@pytest.mark.parametrize(
    "value", ["9414", "9414=zero", "9414=0", "9414=NaN", "9414=Infinity", "9414=-1"]
)
def test_invalid_buy_limit_argument(value):
    with pytest.raises(SystemExit):
        price_native.build_parser().parse_args(
            ["--start", FIRST.isoformat(), "--end", END.isoformat(), "--buy-limit", value]
        )


def test_later_saved_calendar_clock_stops_before_original_reads(fixed_window):
    store, metadata, *_ = fixed_window
    calendar = metadata.inputs["calendar"]
    descriptor = {
        **calendar.descriptor,
        "summary": {
            **calendar.descriptor["summary"],
            "evaluated_at": (AT + timedelta(seconds=1)).isoformat(),
        },
    }
    digest = hashlib.sha256(canonical_json(descriptor).encode()).hexdigest()
    saved = InputSnapshot(
        kind="native_l1",
        reference="fixture-calendar-" + digest,
        sha256=digest,
        descriptor=descriptor,
    )
    changed = metadata.model_copy(update={"inputs": {**metadata.inputs, "calendar": saved}})
    with pytest.raises(ValueError, match="calendar is later"):
        selected_price_window(store, changed, tickers=TICKERS, start=FIRST, end=END, known_at=AT)
    assert store.get_keys == store.put_keys == []


def test_late_actual_price_receipt_cannot_hide_behind_earlier_scope_clocks(fixed_window, tmp_path):
    store, metadata, *_ = fixed_window
    day = _day(7)
    price = metadata.inputs["price"]
    selected = read_price_input(store, price.descriptor, days=(day,))
    earlier = datetime(2026, 12, 7, 6, tzinfo=UTC)
    scope = selected["scopes"][day.isoformat()]
    # A valid digest does not make lying scope clock claims an actual receipt.
    for field in ("confirmed_at", "last_attempt_at", "changed_at"):
        scope[field] = earlier.isoformat()
    descriptor = retain_price_input(
        store,
        {
            **selected,
            "head_sha256": price.descriptor["head_sha256"],
            "as_of": ASOF.isoformat(),
            "summary": {
                **price.descriptor["summary"],
                "selection_start": day.isoformat(),
                "selection_end": day.isoformat(),
            },
        },
    )
    digest = hashlib.sha256(canonical_json(descriptor).encode()).hexdigest()
    saved = InputSnapshot(
        kind="native_l1", reference="fixture-price-" + digest, sha256=digest, descriptor=descriptor
    )
    bad = metadata.model_copy(
        update={
            "evaluation_time": earlier,
            "inputs": {**metadata.inputs, "price": saved},
        }
    )
    store.get_keys.clear()
    store.put_keys.clear()
    with pytest.raises(ValueError, match="price receipt is later"):
        selected_price_window(store, bad, tickers=TICKERS, start=day, end=day, known_at=AT)
    mirror = tmp_path / "mirror"
    _mirror_selected(store, mirror)
    with pytest.raises(ValueError, match="price receipt is later"):
        selected_price_window(mirror, bad, tickers=TICKERS, start=day, end=day, known_at=AT)
    assert not store.put_keys


def test_selected_cli_rejects_mixed_modes_before_opening_source(fixed_window, monkeypatch):
    _, metadata, runs, *_ = fixed_window

    def reject(**_):
        pytest.fail("invalid selected CLI must not open source")

    monkeypatch.setattr(price_native, "Boto3R2Store", reject)
    with pytest.raises(SystemExit) as error:
        price_native.main([*_args(runs, metadata), "--output", "unexpected"])
    assert error.value.code == 2
    with pytest.raises(SystemExit) as error:
        price_native.main(
            ["--start", FIRST.isoformat(), "--end", END.isoformat(), "--native-mirror", "mirror"]
        )
    assert error.value.code == 2
