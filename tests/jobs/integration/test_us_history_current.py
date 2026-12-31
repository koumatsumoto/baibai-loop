from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from unittest.mock import Mock

import pytest
from compression import zstd
from tests.helpers.r2_store import CheckedMemoryR2Store, MemoryR2Store
from tests.jobs.integration.test_us_current_split_archive import _previous_prices, _rising_series
from tests.jobs.integration.test_us_current_split_archive import project as project
from tests.jobs.integration.test_us_sec_daily_wiring import _saved_finance, _with_finance_reference
from tests.jobs.integration.test_us_split_starter import capture as capture
from tests.jobs.integration.test_us_technical_input import _DAYS, _capture

from baibai_engine.data_collection.providers.alpaca import capture_daily_bars
from baibai_engine.machine_analysis.generation.query import read_model_inputs
from baibai_engine.machine_analysis.observations.prices.price_observation import price_calendar
from baibai_engine.machine_analysis.screening import selection_store
from baibai_engine.machine_analysis.screening.selection_query import read_publication
from baibai_engine.storage.objects.r2 import (
    LakeCASConflict,
    R2Error,
    R2OperationStopped,
    RemoteObject,
)
from baibai_jobs.integration import us_history_current
from baibai_jobs.integration.us_history_current import (
    CURRENT_US_SPLIT_HISTORY,
    open_current_us_split_archive,
    publish_current_us_split_prices,
)
from baibai_jobs.integration.us_history_projection import (
    ArchiveActivity,
    ArchiveMark,
    advance_current_history,
)
from baibai_jobs.integration.us_history_seed import _write_projection
from baibai_jobs.integration.us_sec_prepared import (
    PreparedUSFinancialPin,
    prepare_us_financial,
    save_prepared_us_financial,
)
from baibai_jobs.integration.us_split_current import (
    SPLIT_CURRENT_KEY,
    read_current_us_split_wire,
    read_current_us_technical,
    save_current_us_split,
)
from baibai_jobs.integration.us_technical_publication import (
    previous_admitted_history_sha256,
    previous_financial_cutoff,
    previous_financial_reference,
    previous_history_boundaries_sha256,
    previous_source_sha256,
    seed_us_publication,
)

_DAY = date(2026, 12, 2)
_STAMP = datetime(2026, 12, 2, 21, 15, tzinfo=UTC)


class _SavedArchive:
    def __init__(self, data, *, last_modified=_STAMP):
        self.data = data
        self.last_modified = last_modified
        self.calls = []

    def head(self, key):
        self.calls.append(("head", key))
        if self.data is None:
            return None
        return RemoteObject(
            etag="current",
            size=len(self.data),
            content_type="application/zstd",
            metadata={"sha256": sha256(self.data).hexdigest()},
            last_modified=self.last_modified,
        )

    def download_file(self, key, path, *, expect_bytes, max_bytes, expect_etag):
        self.calls.append(("read", key))
        assert expect_etag == "current"
        assert expect_bytes == len(self.data) < max_bytes
        path.write_bytes(self.data)


def test_one_current_archive_download_serves_all_current_symbols(tmp_path):
    database = tmp_path / "prices.sqlite"
    _write_projection(
        database,
        [(2026, "abc", [("AFL", _DAY, Decimal("101.07"), ArchiveActivity.POSITIVE_VOLUME)])],
    )
    store = _SavedArchive(zstd.compress(database.read_bytes()))
    with open_current_us_split_archive(store, cutoff=_STAMP + timedelta(seconds=1)) as archive:
        assert archive is not None
        assert archive.known_before_cutoff
        assert archive.read("AFL", _DAY, _DAY) == (
            ArchiveMark(_DAY, Decimal("101.07"), ArchiveActivity.POSITIVE_VOLUME),
        )
        assert archive.read("KO", _DAY, _DAY) == ()
    assert store.calls == [
        ("head", CURRENT_US_SPLIT_HISTORY),
        ("read", CURRENT_US_SPLIT_HISTORY),
    ]


def test_no_current_archive_keeps_the_daily_window():
    store = _SavedArchive(None)
    with open_current_us_split_archive(store, cutoff=_STAMP) as read:
        assert read is None
    assert store.calls == [("head", CURRENT_US_SPLIT_HISTORY)]


@pytest.mark.parametrize(
    "last_modified",
    [None, _STAMP.replace(tzinfo=None), _STAMP, _STAMP + timedelta(seconds=1)],
)
def test_current_archive_does_not_claim_unknown_or_later_object_time(tmp_path, last_modified):
    database = tmp_path / "prices.sqlite"
    _write_projection(database, [(2026, "abc", [])])
    store = _SavedArchive(zstd.compress(database.read_bytes()), last_modified=last_modified)
    with open_current_us_split_archive(
        store, cutoff=_STAMP + timedelta(microseconds=500)
    ) as archive:
        assert archive is not None
        assert not archive.known_before_cutoff
    assert store.calls == [("head", CURRENT_US_SPLIT_HISTORY), ("read", CURRENT_US_SPLIT_HISTORY)]


def test_current_archive_rotation_does_not_turn_into_an_absent_index(tmp_path, monkeypatch):
    database = tmp_path / "prices.sqlite"
    _write_projection(database, [(2026, "abc", [])])
    store = _SavedArchive(zstd.compress(database.read_bytes()))

    def race(*_, **__):
        raise LakeCASConflict("an archive update won the conditional read")

    monkeypatch.setattr(store, "download_file", race)
    with (
        pytest.raises(ValueError, match="changed during its fixed read"),
        open_current_us_split_archive(store, cutoff=_STAMP + timedelta(seconds=2)),
    ):
        pytest.fail("a changed archive must not turn into an absent optional index")


def test_late_archive_changes_cannot_enter_the_fixed_common_cutoff(
    capture, project, tmp_path, monkeypatch
):
    # Normal source receipt < archive A publication < Common freeze F. The
    # source cutoff is not F, and archive A must remain fully usable.
    fields, split = _rising_series(capture)
    _, raw, source, *_ = capture
    responses = iter(page.response for page in split.pages)
    original = source.captures[0]
    fixed = capture_daily_bars(
        original.query, request_id=original.request_id, transport=lambda _url: next(responses)
    )
    store = CheckedMemoryR2Store()
    assert (
        save_current_us_split(store, replace(source, captures=(fixed,)), raw_day=raw) == "updated"
    )
    freeze = source.cutoff_at + timedelta(minutes=2)
    late_receipt = freeze + timedelta(minutes=5)
    later_freeze = late_receipt + timedelta(seconds=3)
    original_db = project(_previous_prices(fields=fields)).read_bytes()
    archive = _SavedArchive(zstd.compress(original_db), last_modified=freeze - timedelta(minutes=1))

    # Fix just the fixture publication clock to prove prior acceptance before F.
    class FixtureClock(datetime):
        @classmethod
        def now(cls, tz=None):
            stamp = freeze - timedelta(seconds=30)
            return stamp.astimezone(tz) if tz is not None else stamp.replace(tzinfo=None)

    monkeypatch.setattr(selection_store, "datetime", FixtureClock)

    def read(cutoff, **options):
        return read_current_us_technical(
            store,
            cutoff=cutoff,
            open_archive=lambda: open_current_us_split_archive(archive, cutoff=cutoff),
            **options,
        )

    def publish(name, ready, cutoff, *, previous=None, expected="published"):
        runs = tmp_path / f"{name}.sqlite"
        assert (
            seed_us_publication(
                runs, previous=previous, ready=ready, source_key=SPLIT_CURRENT_KEY, cutoff=cutoff
            )
            == expected
        )
        saved = read_publication(path=runs, market="US")
        assert saved is not None
        row = next(r for r in saved.selection.result.rows if r.symbol == "AAPL")
        models = read_model_inputs(
            saved.generation.generation_id, subjects=(row.instrument_id,), path=runs, market="US"
        )
        assert models is not None
        technical = next(
            model.payload for model in models.models if model.model_id == "technical_analysis"
        )
        return runs, saved, technical, row

    baseline = read(freeze)
    assert baseline is not None
    prior, published, old_model, old_row = publish("baseline", baseline, freeze)
    assert old_model["price_momentum"]["value"] == 2.31
    assert old_model["bar_count"] == 253
    assert old_row.technical_state == "matched"
    old_digest = baseline.technical.admitted_history_sha256
    assert old_digest is not None

    def previous_history(boundary_sha256=None, *, known_at=freeze):
        return previous_admitted_history_sha256(
            prior,
            source_key=SPLIT_CURRENT_KEY,
            split_sha256=baseline.sha256,
            boundary_sha256=boundary_sha256,
            known_at=known_at,
        )

    assert previous_history() == old_digest
    assert previous_history(known_at=freeze - timedelta(minutes=1)) is None
    assert previous_history("1" * 64) is None
    assert (
        previous_admitted_history_sha256(
            prior,
            source_key=SPLIT_CURRENT_KEY,
            split_sha256="0" * 64,
            boundary_sha256=None,
            known_at=freeze,
        )
        is None
    )

    # Replaying the same split is reachable when independently fixed SEC input
    # arrives. Exact prior admitted history is still proof if the mutable object
    # time is unavailable, rather than rejecting valid current financial input.
    wire, digest, body = read_current_us_split_wire(store)
    pin = PreparedUSFinancialPin.from_split(wire, sha256=digest, body=body)
    finance = _saved_finance(pin.target, freeze - timedelta(seconds=10))
    prepared = prepare_us_financial(pin, finance, prepared_at=freeze - timedelta(seconds=5))
    assert save_prepared_us_financial(store, prepared, before_write=lambda: True) == "updated"
    prior_options = {
        "previous_sha256": baseline.sha256,
        "read_prior_admitted_history": previous_history,
        "use_prepared_financial": True,
    }
    before_noop = tuple(archive.calls)
    assert read(freeze, previous_sha256=baseline.sha256) is None
    assert tuple(archive.calls) == before_noop
    archive.last_modified = None
    assert read(freeze) is None  # No prior accepted proof for historical reconstruction.
    same = read(freeze, **prior_options)
    assert same is not None
    assert same.financial is not None
    assert same.technical.admitted_history_sha256 == old_digest
    _, with_finance, same_model, _ = publish("same-history-new-sec", same, freeze, previous=prior)
    assert "financial" in with_finance.generation.inputs
    assert same_model == old_model

    calendar = price_calendar(
        {
            (_DAYS[0] + timedelta(days=i)): (_DAYS[0] + timedelta(days=i)) in _DAYS
            for i in range((_DAYS[-1] - _DAYS[0]).days + 1)
        },
        as_of=_DAYS[-1],
    )
    # A full historical correction is a derivative reconstruction, not the
    # ordinary bounded daily acquisition. Every overlap witness is identical.
    old = tmp_path / "late-full-history.sqlite"
    old.write_bytes(original_db)
    changed = {**fields, _DAYS[0]: dict.fromkeys(("o", "h", "l", "c"), 400)}
    correction = _capture(days=_DAYS, symbols=("AAPL",), daily_fields=changed, clock=late_receipt)
    assert advance_current_history(
        old, captures=(correction,), calendar=calendar, cutoff_at=late_receipt
    )
    archive.data = zstd.compress(old.read_bytes())
    archive.last_modified = late_receipt + timedelta(seconds=1)
    assert read(freeze) is None
    assert read(freeze, **prior_options) is None
    _, retained, retained_model, _ = publish(
        "retained", None, freeze, previous=prior, expected="retained"
    )
    assert retained == published
    assert retained_model == old_model
    # The same B is legitimate under a later actual freeze; no daily-only
    # substitution, no fabricated original vintage, and G2 still binds its ID.
    later = read(later_freeze, **prior_options)
    assert later is not None
    _, later_saved, later_model, later_row = publish("later", later, later_freeze, previous=prior)
    assert later_model["price_momentum"]["value"] == -0.1725
    assert later_model["bar_count"] == 253
    assert later_row.technical_state == "not_matched"
    assert later.technical.admitted_history_sha256 != old_digest
    assert later_saved.generation.generation_id != published.generation.generation_id
    assert later_saved.selection_id != published.selection_id
    assert later.sha256 == baseline.sha256

    # The real 21-session roll can move a basis floor after F. At F it may
    # neither erase the prior long history nor create a new short-only decision.
    normal = tmp_path / "late-daily-roll.sqlite"
    normal.write_bytes(original_db)
    first = _DAYS[-21]
    overlap = {**fields, first: dict.fromkeys(("o", "h", "l", "c"), fields[first]["c"] + 1)}
    roll = _capture(days=_DAYS[-21:], symbols=("AAPL",), daily_fields=overlap, clock=late_receipt)
    assert advance_current_history(
        normal, captures=(roll,), calendar=calendar, cutoff_at=late_receipt
    )
    archive.data = zstd.compress(normal.read_bytes())
    assert read(freeze, **prior_options) is None
    archive.last_modified = None
    assert read(freeze, **prior_options) is None
    archive.last_modified = late_receipt + timedelta(seconds=1)
    rebased = read(later_freeze, **prior_options)
    assert rebased is not None
    _, _, short_model, short_row = publish("later-basis", rebased, later_freeze, previous=prior)
    assert short_model["bar_count"] == 21
    assert short_model["price_momentum"]["value"] is None
    assert short_row.technical_state == "unavailable"


@pytest.mark.parametrize("failure", ["absent", "head", "download", "initial_short", "stopped"])
def test_same_split_new_finance_retries_after_lost_admitted_archive(
    capture, project, tmp_path, monkeypatch, failure
):
    # These are retained exact synthetic source packets; no external data.
    fields, split = _rising_series(capture)
    _, raw, source, *_ = capture
    responses = iter(page.response for page in split.pages)
    original = source.captures[0]
    fixed = capture_daily_bars(
        original.query, request_id=original.request_id, transport=lambda _url: next(responses)
    )
    store = CheckedMemoryR2Store()
    assert (
        save_current_us_split(store, replace(source, captures=(fixed,)), raw_day=raw) == "updated"
    )
    wire, digest, body = read_current_us_split_wire(store)
    pin = PreparedUSFinancialPin.from_split(wire, sha256=digest, body=body)
    compressed = zstd.compress(project(_previous_prices(fields=fields)).read_bytes())
    had_history = failure != "initial_short"
    archive = _SavedArchive(
        compressed if had_history else None, last_modified=source.cutoff_at + timedelta(seconds=10)
    )
    first_freeze = source.cutoff_at + timedelta(minutes=1)
    freeze = first_freeze + timedelta(minutes=1)
    old_finance = _with_finance_reference(
        _saved_finance(pin.target, first_freeze - timedelta(seconds=10)), "fixture:old"
    )
    new_finance = _with_finance_reference(
        _saved_finance(pin.target, freeze - timedelta(seconds=10)), "fixture:new"
    )

    class FixtureClock(datetime):
        stamp = first_freeze - timedelta(seconds=1)

        @classmethod
        def now(cls, tz=None):
            return cls.stamp.astimezone(tz) if tz is not None else cls.stamp.replace(tzinfo=None)

    monkeypatch.setattr(selection_store, "datetime", FixtureClock)

    def save_finance(finance, at):
        prepared = prepare_us_financial(pin, finance, prepared_at=at)
        assert save_prepared_us_financial(store, prepared, before_write=lambda: True) == "updated"

    def read(at, previous=None):
        previous_split = previous_source_sha256(previous, SPLIT_CURRENT_KEY)
        return read_current_us_technical(
            store,
            cutoff=at,
            previous_sha256=previous_split,
            previous_financial_reference=previous_financial_reference(previous),
            previous_financial_cutoff=previous_financial_cutoff(previous),
            previous_history_boundaries_sha256=previous_history_boundaries_sha256(previous),
            read_prior_admitted_history=lambda boundary_sha256: (
                previous_admitted_history_sha256(
                    previous,
                    source_key=SPLIT_CURRENT_KEY,
                    split_sha256=previous_split,
                    boundary_sha256=boundary_sha256,
                    known_at=at,
                )
                if previous_split is not None
                else None
            ),
            use_prepared_financial=True,
            open_archive=lambda: open_current_us_split_archive(archive, cutoff=at),
        )

    def publish(name, ready, at, previous=None):
        runs = tmp_path / f"{name}.sqlite"
        disposition = seed_us_publication(
            runs, previous=previous, ready=ready, source_key=SPLIT_CURRENT_KEY, cutoff=at
        )
        saved = read_publication(path=runs, market="US")
        assert saved is not None
        row = next(r for r in saved.selection.result.rows if r.symbol == "AAPL")
        models = read_model_inputs(
            saved.generation.generation_id, subjects=(row.instrument_id,), path=runs, market="US"
        )
        assert models is not None
        model = next(m.payload for m in models.models if m.model_id == "technical_analysis")
        return disposition, runs, saved, model, row

    save_finance(old_finance, first_freeze - timedelta(seconds=5))
    baseline = read(first_freeze)
    assert baseline is not None
    assert baseline.financial == old_finance
    disposition, prior, accepted, old_model, old_row = publish("original", baseline, first_freeze)
    assert disposition == "published"
    history_digest = previous_admitted_history_sha256(
        prior,
        source_key=SPLIT_CURRENT_KEY,
        split_sha256=digest,
        boundary_sha256=None,
        known_at=freeze,
    )
    assert history_digest == baseline.technical.admitted_history_sha256
    assert (history_digest is not None) == had_history
    assert old_model["bar_count"] == (253 if had_history else 21)
    assert old_row.technical_state == ("matched" if had_history else "unavailable")

    save_finance(new_finance, freeze - timedelta(seconds=5))
    FixtureClock.stamp = freeze - timedelta(seconds=1)

    def unavailable(*args, **kwargs):
        raise R2Error("archive unavailable")

    def stopped(*args, **kwargs):
        raise R2OperationStopped("archive read stopped")

    with monkeypatch.context() as broken:
        if failure in {"absent", "initial_short"}:
            broken.setattr(archive, "data", None)
        elif failure == "stopped":
            broken.setattr(archive, "head", stopped)
        else:
            broken.setattr(archive, "head" if failure == "head" else "download_file", unavailable)
        if failure == "stopped":
            with pytest.raises(R2OperationStopped):
                read(freeze, prior)
            retained = prior
        else:
            attempted = read(freeze, prior)
            disposition, retained, saved, model, row = publish(
                "unavailable", attempted, freeze, prior
            )
            if had_history:
                assert disposition == "retained"
                assert attempted is None
                assert saved == accepted
                assert model == old_model
                assert row == old_row
                assert previous_financial_reference(retained) == old_finance.reference
            else:
                # A legitimate daily-only prior has no long-history proof to require.
                assert disposition == "published"
                assert attempted is not None
                assert attempted.financial == new_finance
                assert model == old_model
                assert row.technical_state == "unavailable"
                assert previous_financial_reference(retained) == new_finance.reference

    archive.data = compressed
    recovered_at = freeze + timedelta(seconds=2)
    FixtureClock.stamp = recovered_at - timedelta(seconds=1)
    if had_history:
        recovered = read(recovered_at, retained)
        assert recovered is not None
        assert recovered.financial == new_finance
        disposition, current, saved, model, row = publish(
            "recovered", recovered, recovered_at, retained
        )
        assert disposition == "published"
        assert previous_financial_reference(current) == new_finance.reference
        assert saved.generation.evaluation_time == new_finance.sec.cutoff
        assert recovered.technical.admitted_history_sha256 == history_digest
        assert saved.generation.generation_id != accepted.generation.generation_id
        assert saved.selection_id != accepted.selection_id
        assert model == old_model
        assert row.technical_state == "matched"
    else:
        current = retained
    count = len(archive.calls)
    assert read(recovered_at, current) is None
    assert len(archive.calls) == count


@pytest.mark.parametrize("expired", [False, True])
def test_optional_replay_needs_time_left_after_download(tmp_path, monkeypatch, capture, expired):
    class Store(_SavedArchive):
        def put_file(self, key, path, *, if_match, if_none_match, single_attempt, **kwargs):
            assert if_match == "current"
            assert not if_none_match
            assert single_attempt
            self.calls.append(("write", key))
            self.data = path.read_bytes()

    _, _, source, _, _ = capture
    database = tmp_path / "prices.sqlite"
    _write_projection(database, [(source.session.year, "abc", [])])
    original = zstd.compress(database.read_bytes())
    store = Store(original)
    key = CURRENT_US_SPLIT_HISTORY
    replay = Mock(wraps=us_history_current.advance_current_history)
    monkeypatch.setattr(us_history_current, "Boto3R2Store", Store)
    monkeypatch.setattr(us_history_current, "advance_current_history", replay)

    us_history_current.retain_current_us_split_prices(
        store, source, may_start=lambda: not expired or ("read", key) not in store.calls
    )

    assert replay.call_count == (0 if expired else 1)
    assert store.calls == [("head", key), ("read", key)] + ([] if expired else [("write", key)])
    if expired:
        assert store.data == original
    else:
        with open_current_us_split_archive(store, cutoff=_STAMP + timedelta(seconds=1)) as archive:
            assert archive is not None
            marks = archive.read("AAPL", date(source.session.year, 1, 1), source.session)
            assert len(marks) == 20
            assert marks[-1].session < source.session


def test_publish_checks_the_compressed_object_then_writes_conditionally(tmp_path, monkeypatch):
    class Store(MemoryR2Store):
        def put_file(self, key, path, *, single_attempt, **options):
            assert single_attempt
            conditions.append((options["if_match"], options["if_none_match"]))
            return super().put_file(key, path, **options)  # checks SHA-256 and Content-MD5

    store = Store()
    conditions = []
    database = tmp_path / "prices.sqlite"
    _write_projection(database, [(2026, "abc", [])])
    publish_current_us_split_prices(store, database)
    key = CURRENT_US_SPLIT_HISTORY
    original = store.head(key)
    assert original is not None
    assert zstd.decompress(store.get_bytes(key)) == database.read_bytes()

    publish_current_us_split_prices(store, database, expected=original)
    publish_current_us_split_prices(store, database, expected=original, may_start=lambda: False)
    monkeypatch.setattr(us_history_current, "_MAX_COMPRESSED", 1)
    with pytest.raises(ValueError, match="compressed current"):
        publish_current_us_split_prices(store, database, expected=original)
    assert conditions == [(None, True), (original.etag, False)]
    assert store.put_keys == [key, key]
