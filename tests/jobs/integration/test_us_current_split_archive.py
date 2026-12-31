"""Current ticker enrichment from normalized SIP archives, without provider requests."""

from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import timedelta
from functools import partial
from hashlib import sha256

import pytest
from tests.helpers.r2_store import CheckedMemoryR2Store
from tests.jobs.integration.test_us_split_starter import capture as capture
from tests.jobs.integration.test_us_technical_input import _DAYS, _capture

from baibai_engine.data_collection.providers.alpaca import capture_daily_bars
from baibai_engine.machine_analysis.generation.query import read_model_inputs
from baibai_engine.machine_analysis.observations.prices.alpaca_normalization import (
    normalize_alpaca_daily_bars,
)
from baibai_engine.machine_analysis.screening.selection_query import read_publication
from baibai_engine.storage.sqlite.read import connect_read_only
from baibai_jobs.integration.us_history_current import CurrentSplitArchive
from baibai_jobs.integration.us_history_projection import (
    _activity,
    read_archive_marks,
)
from baibai_jobs.integration.us_history_seed import _write_projection
from baibai_jobs.integration.us_split_current import (
    SPLIT_CURRENT_KEY,
    read_current_us_technical,
    save_current_us_split,
)
from baibai_jobs.integration.us_technical_input import _admit_models
from baibai_jobs.integration.us_technical_publication import seed_us_publication


def _previous_prices(*, count=253, until=-2, fields=None):
    days = _DAYS[-count:until]
    controls = {
        day: {"o": 140, "h": 151, "l": 135, "c": 141 + day.day / 10, "v": 210}
        | (fields or {}).get(day, {})
        for day in days
    }
    return normalize_alpaca_daily_bars(
        _capture(days=days, symbols=("AAPL",), daily_fields=controls)
    )


def _admit(capture, *, read_archive=None, override_captures=None):
    listing, _, source, _, _ = capture
    return _admit_models(
        listing_bytes=listing,
        captured_listing_sha256=sha256(listing).hexdigest(),
        calendars=[reading for reading, _ in source.calendars],
        captures=source.captures if override_captures is None else override_captures,
        cutoff=source.cutoff_at,
        closed_session_pin=True,
        starter=True,
        expected_price_session=source.session,
        read_archive=read_archive,
    )


@pytest.fixture
def project(tmp_path):
    def build(rows):
        target = tmp_path / "history.sqlite"
        periods = [
            (
                2026,
                "a" * 64,
                (
                    (
                        row.returned_symbol,
                        row.trade_date,
                        row.close,
                        _activity(row.volume, row.trade_count),
                    )
                    for row in rows
                ),
            )
        ]
        _write_projection(target, periods)
        return target

    return build


def _read(capture, project, rows, *, override_captures=None):
    with closing(connect_read_only(project(rows))) as db:
        queries = []

        def get(symbol, first, last):
            queries.append((symbol, first, last))
            return read_archive_marks(db, symbol, start=first, end=last)

        ready = _admit(capture, read_archive=get, override_captures=override_captures)
    return ready, queries


@pytest.mark.parametrize("size", [21, 61, 200, 253])
def test_uses_archive_only_for_current_model_longer_windows(capture, project, size):
    ordinary = _admit(capture)
    with_history, queries = _read(capture, project, _previous_prices(count=size))
    assert queries == [("AAPL", _DAYS[0], _DAYS[-1])]
    (plain_model,) = ordinary.models
    (model,) = with_history.models
    assert model.subject == plain_model.subject
    assert model.payload["as_of"] == plain_model.payload["as_of"]
    assert model.payload["bar_count"] == size
    stats = model.payload["price_path"]["observations"]["G60"]["path_statistics"]
    assert stats["status"] == ("available" if size >= 61 else "incomplete_price_window")
    assert stats["turnover_comparison"] is None
    assert model.payload.get("older_price_basis") == (
        "alpaca_sip_split_current_literal_ticker" if size > 21 else None
    )
    assert model.payload["history_start_date"] == _DAYS[-size].isoformat()
    assert (
        model.payload["price_path"]["current_price"]
        == plain_model.payload["price_path"]["current_price"]
    )
    assert {target.listing_key[1] for target in with_history.missing_current} == {"BRK.B", "EXT"}
    assert (
        model.payload["price_path"]["observations"]["R20"]
        == plain_model.payload["price_path"]["observations"]["R20"]
    )
    assert (model.payload["price_path"]["observations"]["G60"]["window_return"] is not None) == (
        size >= 61
    )
    assert (model.payload["moving_averages"]["sma_200bar"]["status"] == "available") == (
        size >= 200
    )
    assert (model.payload["price_momentum"]["status"] == "available") == (size == 253)
    assert capture[-1] == [(("AAPL", "BRK.B", "EXT"), _DAYS[-21], _DAYS[-1], True)]


def _rising_series(capture):
    fields = {
        day: dict.fromkeys(("o", "h", "l", "c"), 100 + offset) for offset, day in enumerate(_DAYS)
    }
    split = _capture(
        days=_DAYS[-21:],
        symbols=("AAPL", "BRK.B", "EXT"),
        daily_fields=fields,
        request_id=capture[2].captures[0].request_id,
    )
    return fields, split


def test_admitted_price_history_binds_model_and_selection_identity(capture, project, tmp_path):
    # The saved source must replay the exact producer's closed-session request, including limit.
    fields, split = _rising_series(capture)
    _, raw, source, *_ = capture
    responses = iter(page.response for page in split.pages)
    original = source.captures[0]
    fixed = capture_daily_bars(
        original.query,
        request_id=original.request_id,
        transport=lambda _url: next(responses),
    )
    store = CheckedMemoryR2Store()
    assert (
        save_current_us_split(store, replace(source, captures=(fixed,)), raw_day=raw) == "updated"
    )
    cutoff = source.cutoff_at

    @contextmanager
    def archive(rows):
        with closing(connect_read_only(project(rows))) as db:
            yield CurrentSplitArchive(partial(read_archive_marks, db), True)

    def ready(rows):
        result = read_current_us_technical(store, cutoff=cutoff, open_archive=lambda: archive(rows))
        assert result is not None
        return result

    def publish(name, admitted, previous=None):
        path = tmp_path / f"{name}.sqlite"
        disposition = seed_us_publication(
            path, previous=previous, ready=admitted, source_key=SPLIT_CURRENT_KEY, cutoff=cutoff
        )
        saved = read_publication(path=path, market="US")
        assert saved is not None
        assert read_publication(path=path, market="JP") is None
        (row,) = (r for r in saved.selection.result.rows if r.symbol == "AAPL")
        models = read_model_inputs(
            saved.generation.generation_id, subjects=(row.instrument_id,), path=path, market="US"
        )
        assert models is not None
        (model,) = models.models
        assert model.payload["price_path"]["current_price"] == 352
        assert model.payload["moving_averages"]["sma_20bar"]["value"] == 342.5
        descriptor = saved.generation.inputs["split"].descriptor
        assert descriptor is not None
        assert (
            descriptor["split_sha256"] == sha256(store.values[SPLIT_CURRENT_KEY].body).hexdigest()
        )
        assert descriptor["raw_day_sha256"] == raw.sha256
        return (
            path,
            disposition,
            saved,
            model.payload["price_momentum"]["value"],
            row.technical_state,
        )

    rows = _previous_prices(fields=fields)
    base = ready(rows)
    prior, status, saved, momentum, state = publish("base", base)
    assert (status, momentum, state) == ("published", 2.31, "matched")

    # Changing just the oldest admitted price flips the real candidate membership.
    changed = ready(
        _previous_prices(fields={**fields, _DAYS[0]: dict.fromkeys(("o", "h", "l", "c"), 400)})
    )
    _, status, different, momentum, state = publish("changed", changed)
    assert (status, momentum, state) == ("published", -0.1725, "not_matched")
    assert different.generation.generation_id != saved.generation.generation_id
    assert different.selection_id != saved.selection_id
    assert (
        different.generation.inputs["split"].descriptor["admitted_history_sha256"]
        != saved.generation.inputs["split"].descriptor["admitted_history_sha256"]
    )

    # A later correction in overlap is tolerated but that period belongs to the fixed daily
    # request, not the archive. A future price, unrelated symbol and storage row order
    # do not enter this generation's actual history.
    overlap = _DAYS[-3]
    overlap_values = dict.fromkeys(("o", "h", "l", "c"), fields[overlap]["c"] + 1)
    ignored = _previous_prices(fields={**fields, overlap: overlap_values})
    same = ready(
        (
            *reversed(ignored),
            replace(rows[0], trade_date=_DAYS[-1] + timedelta(days=1)),
            replace(rows[0], returned_symbol="NOTLISTED"),
        )
    )
    _, status, repeated, momentum, state = publish("same", same)
    assert (status, momentum, state) == ("published", 2.31, "matched")
    assert repeated.generation == saved.generation
    assert repeated.selection_id == saved.selection_id

    no_history = ready(())
    _, status, short, momentum, state = publish("daily-only", no_history)
    assert (status, momentum, state) == ("published", None, "unavailable")
    assert "admitted_history_sha256" not in short.generation.inputs["split"].descriptor
    assert short.generation.generation_id != saved.generation.generation_id

    # These derived archive rows have no per-row receipt clock. A same-split change
    # alone must not masquerade as a newer observation or repeat the retained one.
    @contextmanager
    def no_replay():
        pytest.fail("unchanged split unexpectedly reopened the mutable archive")
        yield None

    assert (
        read_current_us_technical(
            store, cutoff=cutoff, previous_sha256=base.sha256, open_archive=no_replay
        )
        is None
    )
    _, status, retained, momentum, state = publish("retained", changed, previous=prior)
    assert (status, momentum, state) == ("retained", 2.31, "matched")
    assert retained == saved


@pytest.mark.parametrize(
    ("until", "changed", "extended"),
    [
        (-20, (), True),  # A single shared close still suffices if there is no change.
        (-18, (-20,), True),  # Three settled witnesses: equal, corrected, equal.
        (-2, (-3,), True),  # The isolated correction can be the last settled close.
        (-19, (-20,), False),  # One agreement and one mismatch do not prove continuity.
        (-18, (-21,), False),  # The earliest shared price must still match.
        (-2, (-18, -5), False),  # More than one change may be a different split basis.
        (len(_DAYS), (-1,), False),  # A conflicting current close is not a correction.
    ],
)
def test_split_overlap_keeps_the_same_long_signal_before_the_archive_roll(
    capture, project, until, changed, extended
):
    fields, split = _rising_series(capture)
    prior = fields.copy()
    for index in changed:
        day = _DAYS[index]
        prior[day] = dict.fromkeys(fields[day], fields[day]["c"] + 1)
    result, _ = _read(
        capture, project, _previous_prices(until=until, fields=prior), override_captures=(split,)
    )
    model = next(model.payload for model in result.models if model.payload["ticker"] == "AAPL")
    row = next(row for row in result.rows if row.target.listing_key[1] == "AAPL")
    assert row.technical.price_ready
    assert model["price_path"]["current_price"] == 352
    assert model["moving_averages"]["sma_20bar"]["value"] == 342.5
    assert model["bar_count"] == (253 if extended else 21)
    assert row.technical.state == ("matched" if extended else "unavailable")


@pytest.mark.parametrize("reason", ["nominal_split_vintage_changed", "no_overlap", "absent"])
def test_disagreement_or_missing_overlap_keeps_the_real_daily_model(capture, project, reason):
    if reason == "nominal_split_vintage_changed":
        rows = _previous_prices(fields={day: {"c": 149} for day in _DAYS[-21:-2]})
    elif reason == "no_overlap":
        rows = _previous_prices(until=-21)
    else:
        rows = ()
    assert _read(capture, project, rows)[0] == _admit(capture)


def test_retained_marks_and_daily_absence_are_not_interchangeable(capture, project):
    start = _DAYS[-61]
    absent = _DAYS[-6]
    daily_no_trade = _DAYS[-2]
    last = _DAYS[-1]
    daily_fields = {
        day: {"o": 140, "h": 151, "l": 135, "c": 141 + day.day / 10, "v": 210}
        for day in _DAYS[-21:]
    }
    daily_fields[daily_no_trade].update({"v": 0, "n": 0})
    cap = _capture(
        days=_DAYS[-21:],
        symbols=("AAPL", "BRK.B", "EXT"),
        absent=(absent,),
        daily_fields=daily_fields,
        request_id=capture[2].captures[0].request_id,
    )
    # A stale archive can contain present/zero marks across the current full-scope request.
    rows = _previous_prices(until=len(_DAYS), fields={start: {"v": 0, "n": 0}})
    candidate, _ = _read(capture, project, rows, override_captures=(cap,))
    aapl = next(model for model in candidate.models if model.payload["ticker"] == "AAPL")
    assert aapl.payload["bar_count"] == 252
    path = aapl.payload["price_path"]
    assert path["current_price"] == daily_fields[last]["c"]
    assert path["observations"]["R1"]["coverage"]["unpriced_dates"] == {
        "no_trade": [daily_no_trade.isoformat()]
    }
    assert path["observations"]["G60"]["coverage"]["unpriced_dates"] == {
        "absent": [absent.isoformat()],
        "no_trade": [start.isoformat(), daily_no_trade.isoformat()],
    }
    assert path["observations"]["G60"]["window_return"] is None
    assert aapl.payload["moving_averages"]["sma_20bar"]["status"] == "available"


def test_rounded_shares_do_not_create_no_trade_evidence_in_archive(capture, project):
    oldest = _DAYS[-61]
    variant, _ = _read(
        capture, project, _previous_prices(count=61, fields={oldest: {"v": 0, "n": 1}})
    )
    plain, _ = _read(capture, project, _previous_prices(count=61))
    assert variant == plain


@pytest.mark.parametrize("index", [0, -22], ids=["start", "end"])
def test_momentum_requires_traded_archive_endpoints_but_keeps_indicators(capture, project, index):
    endpoint = _DAYS[index]
    fields, split = _rising_series(capture)

    def projected(quotes):
        result, _ = _read(
            capture, project, _previous_prices(fields=quotes), override_captures=(split,)
        )
        model = next(model.payload for model in result.models if model.payload["ticker"] == "AAPL")
        row = next(row for row in result.rows if row.target.listing_key[1] == "AAPL")
        return model, row

    plain, plain_row = projected(fields)
    no_trade, row = projected({**fields, endpoint: {**fields[endpoint], "v": 0, "n": 0}})

    assert plain["price_momentum"]["status"] == "available"
    assert plain_row.technical.state == "matched"
    momentum = no_trade["price_momentum"]
    assert momentum["status"] == "missing_endpoint"
    assert momentum["value"] is None
    assert (momentum["start_date"], momentum["end_date"]) == (
        _DAYS[0].isoformat(),
        _DAYS[-22].isoformat(),
    )
    assert momentum["start_price" if index == 0 else "end_price"] is None
    assert row.technical.state == "unavailable"
    assert row.technical.price_ready
    assert not row.missing_current
    assert no_trade["price_path"]["observations"]["G252"]["coverage"]["unpriced_dates"] == {
        "no_trade": [endpoint.isoformat()]
    }
    for key in ("bar_count", "moving_averages", "bollinger_20bar", "rsi_14bar"):
        assert no_trade[key] == plain[key]
