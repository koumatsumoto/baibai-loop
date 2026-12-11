"""The local derivative reads the existing sealed archive once and stores no identities."""

from contextlib import closing
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from hashlib import sha256

import pytest
from tests.jobs.integration.test_us_history_full import (
    _FIRST,
    _LATER,
    _MANIFEST,
    _ROSTER,
    _SECOND,
    _YEAR,
    _bar,
    _bars,
    _CreateOnly,
    _run,
)

from baibai_engine.data_collection.providers.alpaca import (
    BarsResponse,
    DailyBarsQuery,
    capture_daily_bars,
)
from baibai_engine.machine_analysis.observations.prices.price_observation import price_calendar
from baibai_engine.storage.objects.r2 import LakePublishError
from baibai_engine.storage.sqlite.read import connect_read_only
from baibai_jobs.integration.us_history_calendar import HistoryCalendar
from baibai_jobs.integration.us_history_plan import plan_us_sip_history
from baibai_jobs.integration.us_history_projection import (
    ArchiveActivity,
    ArchiveMark,
    SealedHistoryPeriod,
    _write_projection,
    project_us_history,
    read_archive_marks,
)
from baibai_jobs.integration.us_history_scope import USHistoryRoster, history_period_prefix


@pytest.fixture
def sealed():
    store = _CreateOnly()
    first = date(2025, 1, 2)
    raw = _bars(
        {
            "DIRECT": [{**_bar(first, volume=100), "c": 101.5625}],
            "PAPER": [{**_bar(first, volume=0), "n": 0}],
        }
    )
    code, report, _ = _run(store, bars=((200, raw), (200, _bars({}))))
    assert code == 0
    manifest = store.values[_MANIFEST].body
    assert sha256(manifest).hexdigest() == report["sha256"]
    roster = USHistoryRoster.model_validate_json(store.values[_ROSTER].body)
    calendar = HistoryCalendar.model_validate_json(
        store.values[history_period_prefix(_YEAR) + "calendar.json"].body
    )
    plan = plan_us_sip_history(
        year=_YEAR,
        roster=roster,
        calendars=(window.reading() for window in calendar.windows),
        cutoff=_LATER,
        adjustment="split",
    )
    store.get_keys.clear()
    store.head_keys.clear()
    store.put_keys.clear()
    return store, SealedHistoryPeriod(plan, calendar.digest, manifest, report["sha256"])


def test_reopen_uses_one_local_index_and_exact_prices_without_replaying_provider(tmp_path, sealed):
    store, period = sealed
    output = tmp_path / "archive.sqlite"
    project_us_history(output, store=store, periods=[period])
    assert store.get_keys == [_FIRST, _SECOND]
    assert not store.head_keys
    assert not store.put_keys
    assert not store.delete_keys
    assert output.stat().st_mode & 0o777 == 0o600

    dates = {"start": date(2025, 1, 2), "end": date(2025, 12, 31)}
    with closing(connect_read_only(output)) as db:
        assert read_archive_marks(db, "DIRECT", **dates) == (
            ArchiveMark(dates["start"], Decimal("101.5625"), ArchiveActivity.POSITIVE_VOLUME),
        )
        assert read_archive_marks(db, "PAPER", **dates) == (
            ArchiveMark(dates["start"], Decimal("101"), ArchiveActivity.NO_TRADE),
        )
        assert read_archive_marks(db, "ZZZ", **dates) == ()
        assert read_archive_marks(db, "DIRECT", start=date(2025, 1, 3), end=dates["end"]) == ()
        assert [tuple(row) for row in db.execute("SELECT * FROM archive_period")] == [
            (2025, period.manifest_sha256)
        ]
        assert {row[1] for row in db.execute("PRAGMA table_info(split_close)")} == {
            "symbol",
            "session",
            "close",
            "activity",
        }
    # The current reader needs neither a roster, credentials, nor a store client.
    assert store.get_keys == [_FIRST, _SECOND]


def test_an_unbound_manifest_does_not_read_any_shards_or_create_output(tmp_path, sealed):
    store, period = sealed
    invalid = replace(period, manifest_sha256="f" * 64)
    output = tmp_path / "archive.sqlite"
    with pytest.raises(ValueError, match="exact sealed split period"):
        project_us_history(output, store=store, periods=[invalid])
    assert not output.exists()
    assert not store.get_keys
    assert not store.put_keys


def test_midstream_absent_shard_leaves_previous_local_projection_intact(tmp_path, sealed):
    store, period = sealed
    output = tmp_path / "archive.sqlite"
    project_us_history(output, store=store, periods=[period])
    before = output.read_bytes()
    store.values.pop(_SECOND)  # Simulate a missing read, not a mutation of a real source.
    store.get_keys.clear()
    with pytest.raises(LakePublishError, match="sealed projection"):
        project_us_history(output, store=store, periods=[period])
    assert store.get_keys == [_FIRST, _SECOND]
    assert not store.put_keys
    assert output.read_bytes() == before
    assert list(tmp_path.iterdir()) == [output]


_DAYS = tuple(date(2026, 11, 30) + timedelta(days=i) for i in range(5))
_PREFIX, _FROM, _PRIOR, _ADD, _LATEST = _DAYS
_AFTER_CLOSE = datetime(2026, 12, 4, 21, 45, tzinfo=UTC)
_CALENDAR = price_calendar(dict.fromkeys(_DAYS, True), as_of=_LATEST)


def _rolling_capture(symbols, bars, *, status=200, seen=_AFTER_CLOSE):
    return capture_daily_bars(
        DailyBarsQuery(
            symbols,
            _FROM,
            _LATEST,
            "-",
            "split",
            feed="sip",
            end_at=_AFTER_CLOSE - timedelta(minutes=16),
        ),
        request_id="fixed-sip-split",
        transport=lambda _: BarsResponse(status, seen, _bars(bars)),
    )


def _refresh(output, *captures):
    # Keep tests importable against the original code to demonstrate the missing behavior.
    from baibai_jobs.integration.us_history_projection import advance_current_history

    return advance_current_history(
        output,
        captures=captures,
        calendar=_CALENDAR,
        cutoff_at=_AFTER_CLOSE,
    )


@pytest.fixture
def rolling_projection(tmp_path):
    output = tmp_path / "archive.sqlite"
    traded = ArchiveActivity.POSITIVE_VOLUME
    _write_projection(
        output,
        [
            (
                2026,
                "f" * 64,
                [
                    ("DIRECT", _PREFIX, Decimal("101"), traded),
                    ("DIRECT", _FROM, Decimal("101.000"), traded),
                    ("DIRECT", _PRIOR, Decimal("102"), traded),
                    ("OUT", _PRIOR, Decimal("103"), traded),
                    ("REVISED", _PREFIX, Decimal("202"), traded),
                    ("REVISED", _FROM, Decimal("202"), traded),
                    ("REVISED", _ADD, Decimal("101"), traded),
                    ("CORRECTED", _PREFIX, Decimal("99"), traded),
                    ("CORRECTED", _FROM, Decimal("101"), traded),
                    ("CORRECTED", _PRIOR, Decimal("107"), traded),
                    ("CORRECTED", _ADD, Decimal("101"), traded),
                ],
            )
        ],
    )
    return output


def _marks(output, symbol):
    with closing(connect_read_only(output)) as db:
        return read_archive_marks(db, symbol, start=_PREFIX, end=_LATEST)


def test_completed_split_roll_updates_only_requested_settled_range(rolling_projection):
    output = rolling_projection
    capture = _rolling_capture(
        ("DIRECT", "NEW"),
        {
            "DIRECT": [
                _bar(_FROM, volume=1),
                {**_bar(_ADD, volume=0), "n": 0},
                _bar(_LATEST, volume=1),
            ],
            "NEW": [_bar(_ADD, volume=0)],
        },
    )

    assert _refresh(output, capture)
    assert _marks(output, "DIRECT") == (
        ArchiveMark(_PREFIX, Decimal("101"), ArchiveActivity.POSITIVE_VOLUME),
        ArchiveMark(_FROM, Decimal("101"), ArchiveActivity.POSITIVE_VOLUME),
        ArchiveMark(_ADD, Decimal("101"), ArchiveActivity.NO_TRADE),
    )
    assert _marks(output, "OUT") == (
        ArchiveMark(_PRIOR, Decimal("103"), ArchiveActivity.POSITIVE_VOLUME),
    )
    assert _marks(output, "NEW") == (
        ArchiveMark(_ADD, Decimal("101"), ArchiveActivity.ZERO_VOLUME_OTHER),
    )
    on_disk = output.read_bytes()
    assert not _refresh(output, capture)
    assert output.read_bytes() == on_disk


def test_revised_first_overlap_excludes_old_scale_but_preserves_physical_rows(rolling_projection):
    from baibai_jobs.integration.us_history_projection import advance_current_history

    output = rolling_projection
    capture = _rolling_capture(
        ("DIRECT", "REVISED"),
        {
            "DIRECT": [_bar(_FROM, volume=1), _bar(_ADD, volume=1)],
            "REVISED": [_bar(_FROM, volume=1), _bar(_ADD, volume=1)],
        },
    )
    assert _refresh(output, capture)
    positive = ArchiveActivity.POSITIVE_VOLUME
    assert _marks(output, "REVISED") == (
        ArchiveMark(_FROM, Decimal("101"), positive),
        ArchiveMark(_ADD, Decimal("101"), positive),
    )
    assert _marks(output, "DIRECT")[0].session == _PREFIX
    assert _marks(output, "OUT") == (ArchiveMark(_PRIOR, Decimal("103"), positive),)

    monday = date(2026, 12, 7)
    cutoff = _AFTER_CLOSE + timedelta(days=3)
    next_calendar = price_calendar(dict.fromkeys((*_DAYS, monday), True), as_of=monday)
    next_capture = capture_daily_bars(
        DailyBarsQuery(
            ("REVISED",),
            _PREFIX,  # Wider next query must not reactivate old physical marks.
            monday,
            "-",
            "split",
            feed="sip",
            end_at=cutoff - timedelta(minutes=16),
        ),
        request_id="following-session-sip-split",
        transport=lambda _: BarsResponse(
            200,
            cutoff,
            _bars({"REVISED": [_bar(day, volume=1) for day in (_PREFIX, _FROM, _ADD, _LATEST)]}),
        ),
    )
    assert advance_current_history(
        output, captures=(next_capture,), calendar=next_calendar, cutoff_at=cutoff
    )
    assert _marks(output, "REVISED") == (
        ArchiveMark(_FROM, Decimal("101"), positive),
        ArchiveMark(_ADD, Decimal("101"), positive),
        ArchiveMark(_LATEST, Decimal("101"), positive),
    )
    with closing(connect_read_only(output)) as db:
        assert [tuple(row) for row in db.execute("SELECT * FROM archive_period")] == [
            (2026, "f" * 64)
        ]
        assert [tuple(row) for row in db.execute("SELECT * FROM split_basis_start")] == [
            ("REVISED", _FROM.isoformat())
        ]
        assert (
            db.execute(
                "SELECT close FROM split_close WHERE symbol=? AND session=?",
                ("REVISED", _PREFIX.isoformat()),
            ).fetchone()[0]
            == "202"
        )
    assert not advance_current_history(
        output, captures=(next_capture,), calendar=next_calendar, cutoff_at=cutoff
    )


def test_single_ordinary_price_correction_preserves_the_longer_prefix(rolling_projection):
    output = rolling_projection
    positive = ArchiveActivity.POSITIVE_VOLUME
    capture = _rolling_capture(
        ("CORRECTED",),
        {"CORRECTED": [_bar(day, volume=1) for day in (_FROM, _PRIOR, _ADD)]},
    )
    assert _refresh(output, capture)
    assert _marks(output, "CORRECTED") == (
        ArchiveMark(_PREFIX, Decimal("99"), positive),
        ArchiveMark(_FROM, Decimal("101"), positive),
        ArchiveMark(_PRIOR, Decimal("101"), positive),
        ArchiveMark(_ADD, Decimal("101"), positive),
    )
    with closing(connect_read_only(output)) as db:
        assert not db.execute("SELECT * FROM split_basis_start").fetchall()
    assert not _refresh(output, capture)


@pytest.mark.parametrize("latest_only", [False, True])
def test_empty_settled_window_preserves_short_history_without_hiding_new_marks(
    rolling_projection, latest_only
):
    output = rolling_projection
    positive = ArchiveActivity.POSITIVE_VOLUME
    bars = {"NEW": [_bar(_ADD, volume=1)]}
    if latest_only:
        bars["OUT"] = [_bar(_LATEST, volume=1)]
    capture = _rolling_capture(("NEW", "OUT"), bars)
    assert _refresh(output, capture)
    assert _marks(output, "OUT") == (ArchiveMark(_PRIOR, Decimal("103"), positive),)
    assert _marks(output, "NEW") == (ArchiveMark(_ADD, Decimal("101"), positive),)
    assert not _refresh(output, capture)

    no_trade = {**_bar(_PRIOR, volume=0), "n": 0}
    assert _refresh(output, _rolling_capture(("OUT",), {"OUT": [no_trade]}))
    assert _marks(output, "OUT") == (ArchiveMark(_PRIOR, Decimal("101"), ArchiveActivity.NO_TRADE),)


def test_no_traded_overlap_may_start_new_window_but_empty_never_can(rolling_projection):
    output = rolling_projection
    before = output.read_bytes()
    unavailable = _rolling_capture(("REVISED",), {"REVISED": [{**_bar(_ADD, volume=0), "n": 0}]})
    assert not _refresh(output, unavailable)
    assert output.read_bytes() == before
    capture = _rolling_capture(("REVISED",), {"REVISED": [_bar(_PRIOR, volume=1)]})
    assert _refresh(output, capture)
    assert _marks(output, "REVISED") == (
        ArchiveMark(_PRIOR, Decimal("101"), ArchiveActivity.POSITIVE_VOLUME),
    )
    with closing(connect_read_only(output)) as db:
        assert (
            db.execute(
                "SELECT close FROM split_close WHERE symbol=? AND session=?",
                ("REVISED", _PREFIX.isoformat()),
            ).fetchone()[0]
            == "202"
        )


@pytest.mark.parametrize(("second_status", "delay"), [(503, 0), (200, 60)])
def test_bad_next_batch_rolls_back_all_writes(rolling_projection, second_status, delay):
    output = rolling_projection
    first = _rolling_capture(("REVISED",), {"REVISED": [_bar(_FROM, volume=1)]})
    second = _rolling_capture(
        ("OUT",),
        {},
        status=second_status,
        seen=_AFTER_CLOSE + timedelta(seconds=delay),
    )
    on_disk = output.read_bytes()
    with pytest.raises(ValueError, match="settled SIP split"):
        _refresh(output, first, second)
    assert output.read_bytes() == on_disk


def test_no_seed_does_not_create_a_new_partial_archive(tmp_path):
    output = tmp_path / "archive.sqlite"
    capture = _rolling_capture(("DIRECT",), {"DIRECT": [_bar(_ADD, volume=1)]})
    assert not _refresh(output, capture)
    assert not output.exists()


def test_out_of_window_input_never_modifies_old_archive(rolling_projection):
    output = rolling_projection
    before = output.read_bytes()
    invalid = _rolling_capture(("DIRECT", "OUT"), {"OUT": [_bar(_PREFIX, volume=100)]})
    with pytest.raises(ValueError, match="settled SIP split"):
        _refresh(output, invalid)
    assert output.read_bytes() == before
