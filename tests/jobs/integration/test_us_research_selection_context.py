"""Offline Research CLI acceptance: a US technical candidate is not an authored report."""

import json
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from uuid import UUID

import pytest
from tests.helpers.model_generation import publish_machine_generation, saved_selection_wire
from tests.jobs.integration.test_us_technical_handoff import _CLOSE, _CUTOFF, _preclose_test_roster
from tests.jobs.integration.test_us_technical_handoff import run as run
from tests.jobs.integration.test_us_technical_input import _DAYS
from tools.experiments.us_technical_check import check_packet

from baibai_engine.cli.investment_judgment import main
from baibai_engine.machine_analysis.generation.contracts import (
    GenerationMetadata,
    GenerationSubject,
    InputSnapshot,
    ModelGenerationStream,
)
from baibai_engine.machine_analysis.generation.store import ModelGenerationStore
from baibai_engine.machine_analysis.observations.prices.price_models import PriceBar
from baibai_engine.machine_analysis.observations.prices.price_observation import price_calendar
from baibai_engine.machine_analysis.screening import selection_store
from baibai_engine.machine_analysis.screening.contracts import (
    ScreeningSelection,
    USDiscoverySelection,
    USSelectionRow,
    USTechnicalPolicy,
    us_technical_publication_id,
)
from baibai_engine.machine_analysis.screening.discovery_contract import discovery_publication_id
from baibai_engine.machine_analysis.screening.policies.technical_discovery import (
    evaluate_us_technical_strategy,
)
from baibai_engine.machine_analysis.screening.selection_store import ScreeningSelectionStore
from baibai_engine.storage.sqlite.snapshot import create_snapshot
from baibai_jobs.integration.us_technical_input import _technical_model

_PUBLISHED = _CUTOFF + timedelta(seconds=1)
_GEN = "us-full-technical"
_US = us_technical_publication_id(_GEN)


@pytest.fixture
def mixed(run, tmp_path, monkeypatch):
    status, _, packet, listing, *_ = run(
        pin_bytes=_preclose_test_roster(_CLOSE - timedelta(minutes=5)),
        cutoff=_CUTOFF,
        closed_session_pin=True,
        failure="mixed_missing",
    )
    assert status == 0
    replay = check_packet(packet, listing, closed_session_pin=True)
    assert replay is not None

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return _PUBLISHED.astimezone(tz)

    monkeypatch.setattr(selection_store, "datetime", Clock)
    runs = tmp_path / "writer.sqlite"
    publish_machine_generation(runs, release_id="jp-intake", release_sha256="a" * 64)
    rows = tuple(
        USSelectionRow(
            instrument_id=r.target.instrument_id,
            primary_mic=r.target.listing_key[0],
            symbol=r.target.listing_key[1],
            technical_state=r.technical.state,
            price_ready=r.technical.price_ready,
            missing_current=r.missing_current,
        )
        for r in replay.rows
    )
    _publish(runs, _GEN, replay.price_session, rows, replay.models)
    restored = tmp_path / "restored.sqlite"
    create_snapshot(runs, restored, compact=True)
    return restored, replay


def _publish(runs, generation, price_session, rows, models):
    subjects = tuple(r.instrument_id for r in rows)
    header = GenerationMetadata(
        schema_version=2,
        generation_id=generation,
        market="US",
        as_of=price_session,
        evaluation_time=_CUTOFF,
        inputs={
            "split": InputSnapshot(kind="sqlite_snapshot", reference="fixture", sha256="c" * 64)
        },
        subject_plan={
            k: GenerationSubject(scope="stock", model_ids=("technical_analysis",)) for k in subjects
        },
    )
    ModelGenerationStore(runs).publish_stream(ModelGenerationStream(header, subjects, iter(models)))
    ScreeningSelectionStore(runs).publish(
        us_technical_publication_id(generation),
        ScreeningSelection(generation, subjects, USDiscoverySelection(USTechnicalPolicy(), rows)),
    )


def _run(db, *args, cutoff=_PUBLISHED):
    return main(
        [
            "selection-context",
            "--request",
            "Review observed candidates",
            "--scope",
            "discover_new",
            "--known-at",
            cutoff.isoformat(),
            "--runs-path",
            str(db),
            "--db",
            str(db.expanduser().parent / "no-app.sqlite"),
            *args,
        ],
        now=_PUBLISHED,
    )


def test_us_named_universe_preserves_each_listing_and_read_only(mixed, capsys, tmp_path):
    _, replay = mixed
    db = tmp_path / "named.sqlite"
    gen = "us-named"
    rows = tuple(
        USSelectionRow(
            instrument_id=f"us:alpaca:{UUID(int=n)}",
            symbol=symbol,
            primary_mic=mic,
            technical_state=state,
            price_ready=state != "unavailable",
            missing_current=state == "unavailable",
        )
        for n, (symbol, mic, state) in enumerate(
            (
                ("RUSHA", "XNAS", "not_matched"),
                ("RUSHB", "XNAS", "matched"),
                ("RUSHA", "XNYS", "unavailable"),
                ("BRK.B", "XNYS", "unavailable"),
            ),
            start=1,
        )
    )
    fixture = replay.models[0]
    models = (
        fixture.model_copy(
            update={
                "subject": row.instrument_id,
                "payload": {
                    **fixture.payload,
                    "primary_mic": row.primary_mic,
                    "ticker": row.symbol,
                },
            }
        )
        for row in rows
        if row.price_ready
    )
    _publish(db, gen, replay.price_session, rows, models)
    before = sha256(db.read_bytes()).digest()
    pin = ("--market", "US", "--screening-selection-id", us_technical_publication_id(gen))
    inspect = (*pin, "--generation-id", gen, "--discovery-question", "universe")
    assert _run(db, *inspect) == 0
    universe = json.loads(capsys.readouterr().out)

    assert _run(db, *inspect, "--ticker", "BRK.B", "--ticker", "RUSHA", "--ticker", "ABSENT") == 0
    rows_only = json.loads(capsys.readouterr().out)
    expected = [universe["subjects"][i] for i in (0, 2, 3)]
    assert rows_only == {
        **universe,
        "subject_count": 3,
        "subjects": expected,
        "outside_universe": ["ABSENT"],
    }
    assert "candidates" not in rows_only
    assert "outside_universe" not in universe

    assert _run(db, *inspect, "--ticker", "RUSHA", "--ticker", "BRK.B") == 0
    assert json.loads(capsys.readouterr().out) == {
        **universe,
        "subject_count": 3,
        "subjects": expected,
        "outside_universe": [],
    }
    assert _run(db, *inspect, "--ticker", "BRK", "--ticker", "ABSENT") == 0
    assert json.loads(capsys.readouterr().out) == {
        **universe,
        "subject_count": 0,
        "subjects": [],
        "outside_universe": ["ABSENT", "BRK"],
    }

    for flags in (
        (*pin, "--ticker", "RUSHA"),
        ("--market", "US", "--discovery-question", "universe", "--ticker", "RUSHA"),
        (*pin, "--discovery-question", "input_gap", "--ticker", "RUSHA"),
        (*inspect, "--screening-page", "1", "--ticker", "RUSHA"),
        (*inspect, "--ticker", "rusha"),
    ):
        assert _run(db, *flags) == 3, flags
        assert json.loads(capsys.readouterr().out)["status"] == "invalid_source"
    assert (
        _run(db, *inspect, "--ticker", "RUSHA", cutoff=_PUBLISHED - timedelta(microseconds=1)) == 3
    )
    assert json.loads(capsys.readouterr().out)["status"] == "invalid_source"
    assert sha256(db.read_bytes()).digest() == before
    assert not (db.parent / "no-app.sqlite").exists()


def test_mixed_cli_us_reads_exact_split_and_default_is_still_jp(mixed, capsys, monkeypatch):
    db, replay = mixed
    capsys.readouterr()
    before = sha256(db.read_bytes()).digest()
    assert _run(db, "--market", "US") == 0
    obj = json.loads(capsys.readouterr().out)
    assert obj["selection_sha256"] == sha256(saved_selection_wire(db, _US)).hexdigest()
    assert (obj["generation_id"], obj["screening_selection_id"], obj["published_at"]) == (
        _GEN,
        _US,
        _PUBLISHED.isoformat(),
    )
    assert obj["price_session"] == replay.price_session.isoformat()
    assert obj["purpose"] == "technical_discovery_only"
    assert obj["universe_count"] == len(replay.rows)
    assert (obj["matched_count"], obj["not_matched_count"], obj["unavailable_count"]) == (1, 0, 2)
    assert obj["price_ready_count"] == 1
    assert obj["missing_current_count"] == 2
    assert obj["next_page"] is None
    assert obj["page"] == 0
    (candidate,) = obj["candidates"]
    (expected,) = replay.candidate_targets()
    assert candidate["instrument_id"] == expected.instrument_id == f"us:alpaca:{UUID(int=1)}"
    assert (candidate["primary_mic"], candidate["symbol"]) == expected.listing_key
    assert candidate["price_ready"] is True
    assert candidate["missing_current"] is False
    assert candidate["technical_model"] == replay.models[0].model_dump(mode="json")
    assert _run(db, "--market", "US", "--screening-selection-id", _US, "--generation-id", _GEN) == 0
    assert json.loads(capsys.readouterr().out) == obj
    assert _run(db) == 0
    jp = json.loads(capsys.readouterr().out)
    assert jp["generation_id"] == "models-jp-intake"
    assert _run(db, "--market", "JP") == 0
    assert json.loads(capsys.readouterr().out) == jp

    monkeypatch.setenv("HOME", str(db.parent))
    monkeypatch.setenv("USERPROFILE", str(db.parent))
    for market, expected_context in (("JP", jp), ("US", obj)):
        assert _run(Path("~") / db.name, "--market", market) == 0
        assert json.loads(capsys.readouterr().out) == expected_context
    assert sha256(db.read_bytes()).digest() == before
    assert not (db.parent / "no-app.sqlite").exists()


def test_us_missing_or_mismatched_is_not_ready(mixed, capsys):
    db, _ = mixed
    capsys.readouterr()
    assert _run(db, "--market", "US", cutoff=_PUBLISHED - timedelta(microseconds=1)) == 3
    assert json.loads(capsys.readouterr().out)["status"] == "inputs_required"
    for flags in (
        (
            "--market",
            "US",
            "--screening-selection-id",
            discovery_publication_id("models-jp-intake"),
        ),
        ("--screening-selection-id", _US),
        ("--market", "US", "--generation-id", _GEN),
        ("--market", "US", "--screening-selection-id", _US, "--generation-id", "models-jp-intake"),
        ("--market", "US", "--screening-page", "1"),
        ("--market", "US", "--screening-selection-id", _US, "--screening-page", "1"),
        ("--market", "US", "--compare-ticker", "1234"),
        ("--market", "US", "--discovery-question", "reported_assets"),
        ("--market", "US", "--discovery-question", "earning_power"),
        ("--market", "US", "--discovery-question", "operating_recovery"),
        ("--market", "US", "--discovery-question", "financial_only"),
        ("--market", "US", "--scope", "review_positions"),
    ):
        assert _run(db, *flags) == 3, flags
        assert json.loads(capsys.readouterr().out)["status"] == "invalid_source", flags


def test_us_no_runs_uses_new_york_session_day_not_tokyo(tmp_path, capsys):
    db = tmp_path / "none.sqlite"
    cutoff = datetime(2026, 11, 29, 1, tzinfo=UTC)
    assert _run(db, "--market", "US", cutoff=cutoff) == 3
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "inputs_required"
    assert result["research_as_of"] == "2026-11-28"
    for question in (
        "earning_power",
        "operating_recovery",
        "financial_only",
        "input_gap",
        "universe",
    ):
        assert _run(db, "--market", "US", "--discovery-question", question, cutoff=cutoff) == 3
        missing = json.loads(capsys.readouterr().out)
        assert missing["status"] == "inputs_required"
        assert missing["discovery_question"] == question
        assert "purpose" not in missing
    assert _run(db, "--market", "US", "--research-asof", "2026-11-29", cutoff=cutoff) == 3
    assert not db.exists()


def test_finite_stable_pages_and_empty_result_are_not_proposals(mixed, capsys, tmp_path):
    _, replay = mixed
    capsys.readouterr()
    path = tmp_path / "pages.sqlite"
    gen = "us-pages"
    rows, models = [], []
    for n in range(1, 26):
        instrument = f"us:alpaca:{UUID(int=n)}"
        symbol = "SH" + chr(64 + n)
        mic = "ARCX" if n == 25 else "XNAS"
        rows.append(
            USSelectionRow(
                instrument_id=instrument,
                symbol=symbol,
                primary_mic=mic,
                technical_state="matched",
                price_ready=True,
                missing_current=False,
            )
        )
        fixture = replay.models[0]
        models.append(
            fixture.model_copy(
                update={
                    "subject": instrument,
                    "payload": {**fixture.payload, "primary_mic": mic, "ticker": symbol},
                }
            )
        )
    _publish(path, gen, replay.price_session, tuple(rows), models)
    opts = ("--market", "US", "--screening-selection-id", us_technical_publication_id(gen))
    assert _run(path, *opts) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["next_page"] == 1
    assert len(first["candidates"]) == 24
    assert _run(path, *opts, "--screening-page", "1") == 0
    last = json.loads(capsys.readouterr().out)
    assert (last["next_page"], last["selection_sha256"]) == (None, first["selection_sha256"])
    assert [r["instrument_id"] for r in first["candidates"] + last["candidates"]] == [
        r.instrument_id for r in rows
    ]
    for page in (first, last):
        assert (page["matched_count"], page["not_matched_count"], page["unavailable_count"]) == (
            25,
            0,
            0,
        )
        assert page["price_ready_count"] == 25
    assert last["candidates"][0]["primary_mic"] == "ARCX"
    assert last["purpose"] == "technical_discovery_only"
    # Inspecting the universe pages the same frozen scope, without mistaking
    # a financial model that this generation never planned for missing data.
    assert _run(path, *opts, "--discovery-question", "universe", "--screening-page", "1") == 0
    inspected = json.loads(capsys.readouterr().out)
    assert inspected["selection_sha256"] == first["selection_sha256"]
    assert inspected["subject_count"] == 25
    assert inspected["next_page"] is None
    assert not inspected["financial_screening_included"]
    assert "financial_coverage" not in inspected
    assert [r["instrument_id"] for r in inspected["subjects"]] == [rows[-1].instrument_id]
    assert _run(path, *opts, "--discovery-question", "universe") == 0
    inspected_first = json.loads(capsys.readouterr().out)
    output = tmp_path / "export.json"
    assert (
        _run(
            path,
            *opts,
            "--discovery-question",
            "universe",
            "--all-screening-rows",
            "--out",
            str(output),
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out) == {
        "status": "ready",
        "generation_id": gen,
        "screening_selection_id": us_technical_publication_id(gen),
        "exported_rows": 25,
        "output_file": str(output),
    }
    full = json.loads(output.read_text())
    assert full == {
        **inspected_first,
        "subjects": inspected_first["subjects"] + inspected["subjects"],
        "next_page": None,
    }
    invalid = tmp_path / "invalid.json"
    assert _run(path, *opts, "--all-screening-rows", "--out", str(invalid)) == 3
    assert json.loads(capsys.readouterr().out)["status"] == "invalid_source"
    assert not invalid.exists()
    assert _run(path, *opts, "--discovery-question", "input_gap") == 0
    gaps = json.loads(capsys.readouterr().out)
    assert gaps["subjects"] == []
    assert (
        _run(
            path,
            *opts,
            "--discovery-question",
            "input_gap",
            "--all-screening-rows",
            "--out",
            str(output),
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["exported_rows"] == 0
    assert json.loads(output.read_text()) == gaps
    empty_gen = "us-no-matches"
    missing = rows[0].model_copy(
        update={"technical_state": "unavailable", "price_ready": False, "missing_current": True}
    )
    _publish(path, empty_gen, replay.price_session, (missing,), ())
    assert (
        _run(
            path,
            "--market",
            "US",
            "--screening-selection-id",
            us_technical_publication_id(empty_gen),
        )
        == 0
    )
    empty = json.loads(capsys.readouterr().out)
    assert (
        empty["matched_count"],
        empty["not_matched_count"],
        empty["unavailable_count"],
        empty["price_ready_count"],
        empty["missing_current_count"],
        empty["candidates"],
        empty["next_page"],
    ) == (0, 0, 1, 0, 1, [], None)


@pytest.mark.parametrize(
    ("step", "not_matched", "unavailable"), [(0, 1, 0), (1, 0, 1)], ids=["flat", "rising"]
)
def test_zero_candidates_separates_negative_from_unknown_with_current_price(
    mixed, capsys, step, not_matched, unavailable
):
    db, replay = mixed
    target = replay.candidate_targets()[0]
    days = _DAYS[-21:]
    civil = (days[0] + timedelta(days=n) for n in range((days[-1] - days[0]).days + 1))
    calendar = price_calendar({day: day in days for day in civil}, as_of=days[-1])
    model = _technical_model(
        target.listing_key,
        target.instrument_id,
        [PriceBar(day, 100 + i * step, None) for i, day in enumerate(days)],
        calendar,
        0,
        starter=True,
    )
    decision = evaluate_us_technical_strategy(
        target.instrument_id, model=model, price_session=days[-1]
    )
    row = USSelectionRow(
        instrument_id=target.instrument_id,
        primary_mic=target.listing_key[0],
        symbol=target.listing_key[1],
        technical_state=decision.state,
        price_ready=decision.price_ready,
        missing_current=False,
    )
    gen = "us-zero"
    _publish(db, gen, days[-1], (row,), (model,))
    capsys.readouterr()
    assert (
        _run(db, "--market", "US", "--screening-selection-id", us_technical_publication_id(gen))
        == 0
    )
    obj = json.loads(capsys.readouterr().out)
    assert obj["status"] == "ready"
    assert obj["candidates"] == []
    assert (obj["universe_count"], obj["matched_count"], obj["missing_current_count"]) == (1, 0, 0)
    assert (obj["not_matched_count"], obj["unavailable_count"]) == (not_matched, unavailable)
    assert obj["price_ready_count"] == 1
    assert (
        _run(
            db,
            "--market",
            "US",
            "--screening-selection-id",
            us_technical_publication_id(gen),
            "--discovery-question",
            "input_gap",
        )
        == 0
    )
    gaps = json.loads(capsys.readouterr().out)
    assert gaps["subject_count"] == unavailable
    assert [r["instrument_id"] for r in gaps["subjects"]] == (
        [target.instrument_id] if unavailable else []
    )


def test_input_review_reads_missing_price_rows_but_does_not_offer_them_as_candidates(mixed, capsys):
    db, replay = mixed
    capsys.readouterr()
    assert _run(db, "--market", "US", "--discovery-question", "input_gap") == 0
    gaps = json.loads(capsys.readouterr().out)
    assert gaps["discovery_question"] == "input_gap"
    assert gaps["purpose"] == "screening_input_inspection"
    assert gaps["subject_count"] == 2
    assert not gaps["financial_screening_included"]
    assert "candidates" not in gaps
    assert [row["instrument_id"] for row in gaps["subjects"]] == [
        member.target.instrument_id for member in replay.rows if member.missing_current
    ]
    assert all(row["missing_current"] and not row["admits_research"] for row in gaps["subjects"])
    assert _run(db, "--market", "US", "--discovery-question", "universe") == 0
    universe = json.loads(capsys.readouterr().out)
    assert universe["subject_count"] == len(replay.rows)
    assert universe["selection_sha256"] == gaps["selection_sha256"]
    assert sum(r["admits_research"] for r in universe["subjects"]) == 1
    assert not (db.parent / "no-app.sqlite").exists()
