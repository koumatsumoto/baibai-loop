"""Bind a chosen US Runs candidate through independent reviews without pinning old reports."""

import json
import sqlite3
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from uuid import UUID

import pytest
from tests.helpers.us_research_admission import (
    current_flags,
    observe_alpaca_us,
    write_calendar_capture,
    write_sip_daily_price,
)
from tests.helpers.us_research_admission import run_with_synthetic_current as main
from tests.tools.test_us_research_report import _draft, _write
from tools.experiments.us_research_report import main as author

from baibai_engine.data_collection.providers.alpaca_calendar import CALENDAR_URL
from baibai_engine.investment_judgment.us_proposal import sip_daily_close_fields
from baibai_engine.investment_judgment.workflow.us_selection_context import (
    read_us_discovery_context,
)
from baibai_engine.machine_analysis.generation.contracts import (
    GeneratedModel,
    GenerationMetadata,
    GenerationSubject,
    InputSnapshot,
    ModelGenerationStream,
)
from baibai_engine.machine_analysis.generation.store import ModelGenerationStore
from baibai_engine.machine_analysis.observations.stocks.listing_master_file import (
    encode_current_listing_master,
)
from baibai_engine.machine_analysis.screening import selection_store
from baibai_engine.machine_analysis.screening.contracts import (
    ScreeningSelection,
    USDiscoverySelection,
    USSelectionRow,
    USTechnicalPolicy,
    us_technical_publication_id,
)
from baibai_engine.machine_analysis.screening.selection_store import ScreeningSelectionStore
from baibai_engine.primitives.json import canonical_json
from baibai_engine.storage.paths import APPLICATION_DB_PATH
from baibai_engine.storage.sqlite.application.write import initialize_database
from baibai_web.materialize import export_read_models

_DAY = date(2026, 11, 27)
_PUBLISHED = datetime(2026, 11, 28, 13, tzinfo=UTC)
_GENERATION = "models-us-screened-report-fixture"


@pytest.fixture
def screening(tmp_path, monkeypatch):
    def prepare(venue="XNAS", *, with_sec=False):
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return _PUBLISHED.astimezone(tz)

        monkeypatch.setattr(selection_store, "datetime", Clock)
        runs = tmp_path / "pinned-runs.sqlite"
        chosen, excluded = (f"us:alpaca:{UUID(int=i)}" for i in (1, 2))
        models = [
            GeneratedModel(
                model_id="technical_analysis",
                subject=chosen,
                calculation_revision="synthetic",
                payload={
                    "market": "US",
                    "primary_mic": venue,
                    "ticker": "GOOGL",
                    "price_source": "alpaca_sip_daily_split",
                },
            )
        ]
        if with_sec:
            models.append(
                GeneratedModel(
                    model_id="company_financials",
                    subject=chosen,
                    calculation_revision="synthetic",
                    payload={
                        "market": "US",
                        "primary_mic": venue,
                        "ticker": "GOOGL",
                        "source": "sec_edgar",
                        "issuer_cik": "0001652044",
                    },
                )
            )
        pin = {"session": str(_DAY)}
        header = GenerationMetadata(
            schema_version=2,
            generation_id=_GENERATION,
            market="US",
            as_of=_DAY,
            evaluation_time=_PUBLISHED - timedelta(minutes=1),
            inputs={
                "split": InputSnapshot(
                    kind="native_l1",
                    reference="fixture:split",
                    descriptor=pin,
                    sha256=sha256(canonical_json(pin).encode()).hexdigest(),
                )
            },
            subject_plan={
                chosen: GenerationSubject(
                    scope="stock", model_ids=tuple(x.model_id for x in models)
                ),
                excluded: GenerationSubject(scope="stock", model_ids=("technical_analysis",)),
            },
        )
        subjects = (chosen, excluded)
        ModelGenerationStore(runs).publish_stream(
            ModelGenerationStream(header, subjects, iter(models))
        )
        rows = (
            USSelectionRow(
                instrument_id=chosen,
                primary_mic=venue,
                symbol="GOOGL",
                technical_state="matched",
                price_ready=True,
                missing_current=False,
            ),
            USSelectionRow(
                instrument_id=excluded,
                primary_mic=venue,
                symbol="GOOG",
                technical_state="unavailable",
                price_ready=False,
                missing_current=True,
            ),
        )
        assert ScreeningSelectionStore(runs).publish(
            us_technical_publication_id(_GENERATION),
            ScreeningSelection(
                _GENERATION, subjects, USDiscoverySelection(USTechnicalPolicy(), rows)
            ),
        )
        saved = read_us_discovery_context(
            path=runs,
            as_of=_DAY,
            known_at=_PUBLISHED,
            generation_id=None,
            selection_id=None,
            page=0,
        )
        assert [row["instrument_id"] for row in saved["candidates"]] == [chosen]
        payload = _draft()
        payload.update(
            venue=venue,
            iex_band=None,
            official_close=None,
            comparison=None,
            unresolved=["合成例。比較可能な引けの価格なし。"],
            screening_basis={
                key: saved[key]
                for key in ("generation_id", "screening_selection_id", "selection_sha256")
            },
        )
        if venue != "XNAS":
            payload["calendar_source_url"] = CALENDAR_URL
        return runs, payload

    return prepare


@pytest.mark.parametrize("venue", ["XNAS", "BATS"])
def test_screened_report_and_proposal_are_signed_and_self_contained_after_save(
    tmp_path,
    capsys,
    screening,
    venue,
):
    runs, raw = screening(venue)
    flags = ["--runs-path", str(runs)]
    draft = _write(tmp_path / "draft.json", raw)
    assert main(["draft-digest", draft, *flags]) == 0
    first_binding = json.loads(capsys.readouterr().out)
    report_review = _write(
        tmp_path / "report-review.json",
        {
            **first_binding,
            "reviewer_identity": "synthetic analysis peer",
            "reviewed_at": "2026-11-28T16:00:00Z",
            "conclusion": "pass",
            "notes": "原典と同一の選抜対象を確認。",
        },
    )
    analysis = str(tmp_path / "analysis.json")
    save = ["save", draft, report_review, "--output", analysis]
    assert main(save) == 2
    assert capsys.readouterr().err == "FAIL draft\n"
    assert main([*save, *flags]) == 0
    assert capsys.readouterr().err == ""
    decision = _write(
        tmp_path / "decision.json",
        {
            "proposal_id": "us-proposal-screened-synthetic",
            "author_identity": "synthetic decision owner",
            "prepared_at": "2026-11-28T17:00:00Z",
            "action": "defer",
            "reason": "当該立会の比較可能な価格を未確認。",
            "revisit_when": "適格な受領を確認した時点。",
        },
    )
    digest = ["proposal-digest", analysis, decision]
    assert main(digest) == 2
    assert capsys.readouterr().err == "FAIL US proposal draft\n"
    assert main([*digest, *flags]) == 0
    second_binding = json.loads(capsys.readouterr().out)
    review = _write(
        tmp_path / "decision-review.json",
        {
            **second_binding,
            "reviewer_identity": "synthetic proposal peer",
            "reviewed_at": "2026-11-28T18:00:00Z",
            "conclusion": "pass",
            "notes": "分析とは独立に選抜・判断範囲を確認。",
        },
    )
    app = tmp_path / APPLICATION_DB_PATH
    initialize_database(app)
    publish = ["proposal-save", analysis, decision, review, "--db", str(app)]
    assert main(publish) == 2
    assert capsys.readouterr().err == "FAIL US proposal save\n"
    assert main([*publish, *flags]) == 0
    assert json.loads(capsys.readouterr().out) == second_binding
    runs.unlink()
    assert (
        main(["proposal-show", "--db", str(app), "--proposal-id", second_binding["proposal_id"]])
        == 0
    )
    saved = json.loads(capsys.readouterr().out)
    assert saved["analysis"]["draft"]["screening_basis"] == raw["screening_basis"]
    assert saved["analysis"]["review"]["draft_sha256"] == first_binding["draft_sha256"]
    assert saved["review"]["draft_sha256"] == second_binding["draft_sha256"]
    export_read_models(tmp_path, tmp_path / "serving")
    served = json.loads((tmp_path / "serving/views/latest-us-proposal.json").read_bytes())[
        "proposal"
    ]
    assert (served["venue"], served["draft_sha256"]) == (venue, second_binding["draft_sha256"])
    assert "screening_basis" not in served


@pytest.mark.parametrize(
    ("field", "incorrect"),
    [
        ("cik", "0000123456"),
        ("generation_id", "other-generation"),
        ("screening_selection_id", "other-selection"),
        ("selection_sha256", "f" * 64),
        ("cutoff_at", "2026-11-28T12:59:00Z"),
    ],
)
def test_wrong_candidate_evidence_cannot_be_reviewed(tmp_path, capsys, screening, field, incorrect):
    runs, raw = screening(with_sec=True)
    owner = raw["screening_basis"] if field in raw["screening_basis"] else raw
    owner[field] = incorrect
    draft = _write(tmp_path / "draft.json", raw)
    assert main(["draft-digest", draft, "--runs-path", str(runs)]) == 2
    assert capsys.readouterr().err == "FAIL draft\n"


def test_unselected_share_class_is_not_a_candidate_but_can_be_an_explicit_report(
    tmp_path,
    capsys,
    screening,
):
    runs, raw = screening()
    raw.update(ticker="GOOG", share_class="Class C")
    raw["listing_basis"] = {
        "listing_session_et": str(_DAY),
        "instrument_id": f"us:alpaca:{UUID(int=2)}",
    }
    draft = _write(tmp_path / "draft.json", raw)
    assert main(["draft-digest", draft, "--runs-path", str(runs)]) == 2
    assert capsys.readouterr().err == "FAIL draft\n"
    del raw["screening_basis"]
    _write(tmp_path / "draft.json", raw)
    assert main(["draft-digest", draft, "--runs-path", str(runs)]) == 2
    assert capsys.readouterr().err == "FAIL draft\n"
    assert main(["draft-digest", draft]) == 0
    assert json.loads(capsys.readouterr().out)["report_id"] == raw["report_id"]


@pytest.mark.parametrize("damage", ["truncated", "bad_deflate"])
@pytest.mark.parametrize(
    "broken_payload_table",
    ["screening_selection", "generated_model"],
)
def test_unreadable_runs_is_a_draft_error_not_a_traceback(
    tmp_path, screening, capsys, damage, broken_payload_table
):
    runs, raw = screening()
    draft = _write(tmp_path / "draft.json", raw)
    with sqlite3.connect(runs) as connection:
        if damage == "truncated":
            expression = "substr(payload_gzip, 1, length(payload_gzip)-3)"
        else:
            expression = "X'1F8B08000000000000FF070000000000000000'"
        connection.execute(f"UPDATE {broken_payload_table} SET payload_gzip={expression}")
    assert main(["draft-digest", draft, "--runs-path", str(runs)]) == 2
    assert capsys.readouterr().err == "FAIL draft\n"


def test_prethanksgiving_roster_prices_the_short_friday_and_saves_the_selected_proposal_on_monday(
    tmp_path, capsys, screening
):
    runs, raw = screening(with_sec=True)
    prior = date(2026, 11, 25)
    monday = date(2026, 11, 30)
    cutoff = datetime(2026, 11, 30, 15, tzinfo=UTC)  # Monday has not closed.
    friday_close = datetime(2026, 11, 27, 18, tzinfo=UTC)
    calendar = write_calendar_capture(
        tmp_path / "calendar.json",
        start=prior - timedelta(days=1),
        end=monday,
        sessions={
            prior - timedelta(days=1): "16:00",
            prior: "16:00",
            _DAY: "13:00",
            monday: "16:00",
        },
        received_at=cutoff,
    )
    listing = tmp_path / "listing.json"
    identity = ((("XNAS", "GOOGL"), 1),)
    roster = observe_alpaca_us(identity, at=datetime(2026, 11, 25, 22, tzinfo=UTC))
    capture = tmp_path / "real-codec-synthetic-receipt.json"
    observations = write_sip_daily_price(
        capture,
        ticker="GOOGL",
        session_et=_DAY,
        received_at=friday_close + timedelta(minutes=20),
        price="120",
    )
    raw.update(
        cutoff_at=cutoff.isoformat(),
        prepared_at=cutoff.isoformat(),
        comparison=_draft()["comparison"],
        daily_close=sip_daily_close_fields(
            observations,
            ticker="GOOGL",
            session_et=_DAY,
            session_close_at=friday_close,
            cutoff_at=cutoff,
        ),
        unresolved=[],
    )
    draft = _write(tmp_path / "draft.json", raw)
    flags = [
        "--runs-path",
        str(runs),
        "--daily-close-proof",
        str(capture),
        *current_flags(listing, calendar),
    ]
    first = ["draft-digest", draft, *flags]
    for stale in (datetime(2026, 11, 24, 20, tzinfo=UTC), datetime(2026, 11, 26, 20, tzinfo=UTC)):
        listing.write_bytes(
            encode_current_listing_master({"US": observe_alpaca_us(identity, at=stale)})
        )
        assert author(first, now=cutoff) == 2
        assert capsys.readouterr().err == "FAIL draft\n"
    prior_bytes = encode_current_listing_master({"US": roster})
    listing.write_bytes(prior_bytes)
    # A ticker-only SIP bar does not prove the prior UUID: the selection is mandatory.
    standalone = _write(tmp_path / "standalone.json", {**raw, "screening_basis": None})
    assert author(["draft-digest", standalone, *flags[2:]], now=cutoff) == 2
    assert capsys.readouterr().err == "FAIL draft\n"
    assert author(first, now=cutoff) == 0
    binding = json.loads(capsys.readouterr().out)

    def review(name, binding, at):
        return _write(
            tmp_path / name,
            {
                **binding,
                "reviewer_identity": name,
                "reviewed_at": at.isoformat(),
                "conclusion": "pass",
                "notes": "Independently checked synthetic source evidence.",
            },
        )

    research_review = review("analysis-peer", binding, cutoff)
    analysis = tmp_path / "analysis.json"
    assert (
        author(["save", draft, research_review, "--output", str(analysis), *flags], now=cutoff) == 0
    )
    decision = _write(
        tmp_path / "decision.json",
        {
            "proposal_id": "us-proposal-screened-prior",
            "author_identity": "decision author",
            "prepared_at": cutoff.isoformat(),
            "action": "no_action",
            "reason": "Synthetic cash comparison.",
            "revisit_when": "When the compared terms change.",
        },
    )
    digest = ["proposal-digest", str(analysis), decision, *flags]
    assert author(digest, now=cutoff) == 0
    decision_binding = json.loads(capsys.readouterr().out)
    decision_review = review("decision-peer", decision_binding, cutoff)
    app = tmp_path / "private.sqlite"
    initialize_database(app)
    save = ["proposal-save", str(analysis), decision, decision_review, "--db", str(app), *flags]

    buy = _write(
        tmp_path / "buy.json",
        {
            **json.loads(Path(decision).read_text()),
            "action": "buy",
            "action_basis": {
                "kind": "price_conditional_entry",
                "valuation_ceiling_usd_per_share": "125",
                "position": {
                    "source": "owner_confirmation",
                    "instrument_id": f"us:alpaca:{UUID(int=1)}",
                    "confirmed_at": cutoff.isoformat(),
                    "state": "not_held",
                },
            },
        },
    )
    buy_digest = ["proposal-digest", str(analysis), buy, *flags]
    assert author(buy_digest, now=cutoff) == 2  # Even a confirmed position does not refresh P.
    assert capsys.readouterr().err == "FAIL US proposal draft\n"

    # A newer source may confirm, not replace, the selected UUID. After a new close, stop.
    for rows, expected in ((identity, 0), (((("XNAS", "GOOGL"), 2),), 2)):
        latest = observe_alpaca_us(rows, at=cutoff, previous=roster)
        listing.write_bytes(encode_current_listing_master({"US": latest}))
        assert author(digest, now=cutoff) == expected
        assert author(buy_digest, now=cutoff) == expected
        capsys.readouterr()
    listing.write_bytes(prior_bytes)
    assert author(save, now=datetime(2026, 11, 30, 21, 1, tzinfo=UTC)) == 2
    assert capsys.readouterr().err == "FAIL US proposal save\n"
    assert author(save, now=cutoff) == 0
    capsys.readouterr()
    assert (
        author(
            ["proposal-show", "--db", str(app), "--proposal-id", decision_binding["proposal_id"]]
        )
        == 0
    )
    saved = json.loads(capsys.readouterr().out)
    signed = saved["analysis"]["draft"]
    assert signed["listing_basis"] == {
        "listing_session_et": str(prior),
        "admission_session_et": str(monday),
        "instrument_id": f"us:alpaca:{UUID(int=1)}",
    }
    assert signed["expected_session_et"] == signed["daily_close"]["session_et"] == str(_DAY)
    assert signed["screening_basis"] == raw["screening_basis"]
    assert saved["review"]["draft_sha256"] == decision_binding["draft_sha256"]
