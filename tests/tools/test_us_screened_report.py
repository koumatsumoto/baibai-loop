"""Bind a chosen US Runs candidate through independent reviews without pinning old reports."""

import json
import socket
import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from uuid import UUID

import pytest
from tests.helpers.r2_store import CheckedMemoryR2Store
from tests.helpers.us_research_admission import (
    _synthetic_calendar,
    calendar_flags,
    write_calendar_capture,
    write_sip_daily_price,
)
from tests.helpers.us_research_admission import run_with_synthetic_current as main
from tests.tools.test_us_research_report import _draft, _write
from tools.experiments import us_research_report
from tools.experiments.us_research_report import main as author

from baibai_engine.data_collection.providers.alpaca_calendar import CALENDAR_URL
from baibai_engine.data_collection.providers.alpaca_sip_native import PREFIX
from baibai_engine.investment_judgment.us_proposal import (
    ReportDraft,
    admit_new_us_report,
    sip_daily_close_fields,
)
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
from baibai_engine.storage.objects.r2 import R2Error
from baibai_engine.storage.paths import APPLICATION_DB_PATH
from baibai_engine.storage.sqlite.application.write import initialize_database
from baibai_web.materialize import export_read_models

_DAY = date(2026, 11, 27)
_PUBLISHED = datetime(2026, 11, 28, 13, tzinfo=UTC)
_GENERATION = "models-us-screened-report-fixture"


@pytest.fixture
def screening(tmp_path, monkeypatch):
    def prepare(venue="XNAS", *, with_sec=False, day=_DAY, published=_PUBLISHED):
        generation = f"{_GENERATION}-{day}"

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return published.astimezone(tz)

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
                    "price_path": {"latest_close": "120.03"},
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
        pin = {"session": str(day)}
        header = GenerationMetadata(
            schema_version=2,
            generation_id=generation,
            market="US",
            as_of=day,
            evaluation_time=published - timedelta(minutes=1),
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
            us_technical_publication_id(generation),
            ScreeningSelection(
                generation, subjects, USDiscoverySelection(USTechnicalPolicy(), rows)
            ),
        )
        saved = read_us_discovery_context(
            path=runs,
            as_of=day,
            known_at=published,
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


def test_screened_report_and_proposal_are_signed_and_self_contained_after_save(
    tmp_path, capsys, screening
):
    runs, raw = screening()
    venue = raw["venue"]
    raw.update(
        official_close=_draft()["official_close"],
        unresolved=["合成の事業採算資料が未開示。"],
    )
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
            "reason": "当該立会の終値は確認済みだが、事業採算が未開示。",
            "revisit_when": "事業採算の開示時。",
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


def _retained_sip_fixture(screening):
    runs, raw = screening()
    instrument = UUID(int=1)
    raw.update(
        comparison=_draft()["comparison"],
        unresolved=[],
        daily_close={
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
    )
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
    return runs, raw, day, bar


def _read_retained_quote(raw):
    return [
        "retained-close",
        "--session",
        raw["expected_session_et"],
        "--instrument-id",
        raw["daily_close"]["instrument_id"],
        "--venue",
        raw["venue"],
        "--ticker",
        raw["ticker"],
        "--cutoff",
        raw["cutoff_at"],
    ]


def _native_sip_flags(runs, raw, *, screened):
    flags = ["--native-daily-close"]
    if screened:
        flags.extend(("--runs-path", str(runs)))
    else:
        raw.pop("screening_basis")
    return flags


@pytest.mark.parametrize("screened", [True, False], ids=["screened", "targeted"])
def test_current_native_sip_can_bind_analysis_decision_and_web_without_querying_alpaca(
    tmp_path, capsys, monkeypatch, screening, screened
):
    runs, raw, day, bar = _retained_sip_fixture(screening)
    app = tmp_path / APPLICATION_DB_PATH

    class InspectRead(CheckedMemoryR2Store):
        def get_checked_object(self, key, *, max_bytes):
            if app.exists():
                with closing(sqlite3.connect(app, timeout=0)) as check:
                    check.execute("BEGIN IMMEDIATE")
            return super().get_checked_object(key, max_bytes=max_bytes)

    def no_network(*_args, **_kwargs):
        pytest.fail("using retained evidence attempted a provider connection")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    store = InspectRead()
    monkeypatch.setattr(us_research_report, "Boto3R2Store", lambda *, bucket: store)
    key = f"{PREFIX}{_DAY}.json"
    day["bars"].append({**bar, "symbol": "GOOG", "asset_id": str(UUID(int=2))})
    store.store_object(key, canonical_json(day).encode())
    assert author(_read_retained_quote(raw), now=_PUBLISHED + timedelta(days=1)) == 0
    projected = json.loads(capsys.readouterr().out)
    assert projected == raw["daily_close"]
    raw["daily_close"] = projected
    flags = _native_sip_flags(runs, raw, screened=screened)
    draft = _write(tmp_path / "native-draft.json", raw)
    assert main(["draft-digest", draft, *flags]) == 0
    analysis_binding = json.loads(capsys.readouterr().out)
    report_review = _write(
        tmp_path / "analysis-peer.json",
        {
            **analysis_binding,
            "reviewer_identity": "independent synthetic researcher",
            "reviewed_at": "2026-11-28T16:00:00Z",
            "conclusion": "pass",
            "notes": "同じ保存済み無調整値を確認。",
        },
    )
    # A late receipt for another instrument does not change GOOGL's signed source.
    day["bars"][1]["received_at"] = "2026-11-28T14:00:00.000001Z"
    store.store_object(key, canonical_json(day).encode())
    analysis = str(tmp_path / "native-analysis.json")
    assert main(["save", draft, report_review, "--output", analysis, *flags]) == 0
    saved_analysis = json.loads(Path(analysis).read_bytes())
    assert ("screening_basis" in saved_analysis["draft"]) is screened
    assert main(["render", analysis]) == 0
    rendered = capsys.readouterr().out
    assert "Alpaca SIPの無調整日足終値: USD 119.94" in rendered
    assert "保持L1" in rendered
    assert "/bars/" not in rendered
    decision = _write(
        tmp_path / "native-decision.json",
        {
            "proposal_id": "us-proposal-native-synthetic",
            "author_identity": "synthetic decision author",
            "prepared_at": "2026-11-28T17:00:00Z",
            "action": "no_action",
            "reason": "合成の比較。",
            "revisit_when": "比較の条件が変わったとき。",
        },
    )
    assert main(["proposal-digest", analysis, decision, *flags]) == 0
    proposal_binding = json.loads(capsys.readouterr().out)
    review = _write(
        tmp_path / "proposal-peer.json",
        {
            **proposal_binding,
            "reviewer_identity": "independent synthetic decision reviewer",
            "reviewed_at": "2026-11-28T18:00:00Z",
            "conclusion": "pass",
            "notes": "現金との比較と価格を確認。",
        },
    )
    initialize_database(app)
    publish = ["proposal-save", analysis, decision, review, "--db", str(app), *flags]
    # A changed source or later receipt must not pass even at the same quoted price.
    for edit in (
        {"receipt_sha256": "c" * 64},
        {"received_at": "2026-11-28T14:00:00.000001Z"},
    ):
        day["bars"][0] = {**bar, **edit}
        store.store_object(key, canonical_json(day).encode())
        assert main(publish) == 2
        capsys.readouterr()
        with closing(sqlite3.connect(app)) as check:
            assert check.execute("SELECT count(*) FROM us_equity_proposal").fetchone() == (0,)
    day["bars"][0] = bar
    store.store_object(key, canonical_json(day).encode())
    assert main(publish) == 0
    assert json.loads(capsys.readouterr().out) == proposal_binding
    assert store.get_keys == [key] * 7
    assert not store.put_keys
    export_read_models(tmp_path, tmp_path / "serving")
    served = json.loads((tmp_path / "serving/views/latest-us-proposal.json").read_bytes())[
        "proposal"
    ]
    assert served["draft_sha256"] == proposal_binding["draft_sha256"]
    assert served["screening_session_et"] == (_DAY.isoformat() if screened else None)
    assert (served["ticker"], served["venue"]) == ("GOOGL", "XNAS")
    assert served["comparison_price"] == {
        "origin": "alpaca_sip_daily_close",
        "price_usd": "119.94",
        "observed_at": "2026-11-27T18:20:00Z",
    }


@pytest.mark.parametrize("screened", [True, False], ids=["screened", "targeted"])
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
    tmp_path, capsys, monkeypatch, screening, fault, result, screened
):
    runs, raw, day, bar = _retained_sip_fixture(screening)
    flags = _native_sip_flags(runs, raw, screened=screened)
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
    draft = _write(tmp_path / "native-draft.json", raw)
    assert main(["draft-digest", draft, *flags]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == f"FAIL US native daily close: {result}\n"
    assert author(_read_retained_quote(raw), now=_PUBLISHED + timedelta(days=1)) == 2
    assert capsys.readouterr() == captured


def test_native_close_distinguishes_unavailable_storage_from_invalid_draft(
    tmp_path, capsys, monkeypatch, screening
):
    runs, raw, _, _ = _retained_sip_fixture(screening)
    draft = _write(tmp_path / "draft.json", raw)
    args = ["draft-digest", draft, "--runs-path", str(runs), "--native-daily-close"]
    monkeypatch.delenv("R2_ACCOUNT_ID", raising=False)
    assert main(args) == 2
    assert capsys.readouterr() == ("", "FAIL US native daily close storage\n")

    class ReadDenied(CheckedMemoryR2Store):
        def get_checked_object(self, key, *, max_bytes):
            self.get_keys.append(key)
            raise R2Error("private R2 response", http_status=403)

    store = ReadDenied()
    monkeypatch.setattr(us_research_report, "Boto3R2Store", lambda *, bucket: store)
    assert main(args) == 2
    assert capsys.readouterr() == ("", "FAIL US native daily close storage\n")
    assert author(_read_retained_quote(raw), now=_PUBLISHED + timedelta(days=1)) == 2
    assert capsys.readouterr() == ("", "FAIL US native daily close storage\n")
    assert store.get_keys == [f"{PREFIX}{_DAY}.json"] * 2
    assert not store.put_keys


@pytest.mark.parametrize("screened", [True, False], ids=["screened", "targeted"])
@pytest.mark.parametrize("fault", ["wrong ticker", "wrong venue", "wrong session", "wrong SHA"])
def test_native_daily_close_requires_the_exact_observed_listing_and_verified_day(
    tmp_path, capsys, monkeypatch, screening, fault, screened
):
    runs, raw, day, bar = _retained_sip_fixture(screening)
    flags = _native_sip_flags(runs, raw, screened=screened)
    if fault == "wrong ticker":
        bar["symbol"] = "GOOG"
    elif fault == "wrong venue":
        bar["mic"] = "XNYS"
    elif fault == "wrong session":
        day["closed_at"] = "2026-11-27T21:00:00Z"
        bar["received_at"] = "2026-11-27T21:20:00Z"
        raw["daily_close"]["observed_at"] = bar["received_at"]
    store = CheckedMemoryR2Store()
    monkeypatch.setattr(us_research_report, "Boto3R2Store", lambda *, bucket: store)
    store.store_object(
        f"{PREFIX}{_DAY}.json",
        canonical_json(day).encode(),
        sha256="c" * 64 if fault == "wrong SHA" else None,
    )
    draft = _write(tmp_path / "native-draft.json", raw)
    assert main(["draft-digest", draft, *flags]) == 2
    assert capsys.readouterr().out == ""
    if fault != "wrong session":  # The separate calendar is checked at draft admission.
        assert author(_read_retained_quote(raw), now=_PUBLISHED + timedelta(days=1)) == 2
        assert capsys.readouterr().out == ""


def test_read_retained_quote_requires_available_at_actual_cutoff(capsys, monkeypatch, screening):
    _, raw, day, _ = _retained_sip_fixture(screening)
    store = CheckedMemoryR2Store()
    monkeypatch.setattr(us_research_report, "Boto3R2Store", lambda *, bucket: store)
    key = f"{PREFIX}{_DAY}.json"
    store.store_object(key, canonical_json(day).encode())
    raw["cutoff_at"] = "2026-11-27T18:19:59Z"  # The actual bar arrived one second later.
    assert author(_read_retained_quote(raw), now=_PUBLISHED) == 2
    assert capsys.readouterr() == ("", "FAIL US native daily close\n")
    raw["cutoff_at"] = "2026-11-29T00:00:00Z"  # Do not even read at a future cutoff.
    assert author(_read_retained_quote(raw), now=_PUBLISHED) == 2
    assert capsys.readouterr() == ("", "FAIL US native daily close\n")
    assert store.get_keys == [key]
    assert not store.put_keys


def test_targeted_retained_daily_report_cannot_claim_a_pinned_selection(screening):
    runs, raw, _, _ = _retained_sip_fixture(screening)
    raw.pop("screening_basis")
    draft = ReportDraft.model_validate(raw)
    checked = draft.prepared_at
    with pytest.raises(
        ValueError, match="a pinned Runs requires an explicit US report screening basis"
    ):
        admit_new_us_report(
            draft, _synthetic_calendar(draft, checked), checked_at=checked, runs_path=runs
        )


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


def test_screened_friday_close_can_reach_a_reviewed_decision_before_the_next_close(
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
        *calendar_flags(calendar),
    ]
    first = ["draft-digest", draft, *flags]
    # Explicitly citing a selection still requires its exact report target.
    # A standalone report may independently prove the same literal SIP price.
    standalone = _write(tmp_path / "standalone.json", {**raw, "screening_basis": None})
    assert author(["draft-digest", standalone, *flags[2:]], now=cutoff) == 0
    capsys.readouterr()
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

    active_digests = []
    for action in ("buy", "hold", "sell"):
        action_basis = (
            {"kind": "price_conditional_entry", "valuation_ceiling_usd_per_share": "125"}
            if action == "buy"
            else {
                "kind": "thesis_intact" if action == "hold" else "thesis_invalidated",
                "original_thesis": "Synthetic prior thesis.",
                "financial_evidence_number": 1,
            }
        )
        active = _write(
            tmp_path / f"{action}.json",
            {
                **json.loads(Path(decision).read_text()),
                "proposal_id": f"us-proposal-screened-prior-{action}",
                "action": action,
                "action_basis": {
                    **action_basis,
                    "position": {
                        "source": "owner_confirmation",
                        **{key: raw[key] for key in ("venue", "ticker", "share_class")},
                        "confirmed_at": cutoff.isoformat(),
                        "state": "not_held" if action == "buy" else "held",
                    },
                },
            },
        )
        args = ["proposal-digest", str(analysis), active, *flags]
        # Same verified NY close and current position.
        assert author(args, now=cutoff) == 0
        active_digests.append((args, json.loads(capsys.readouterr().out)))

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
    assert signed["expected_session_et"] == signed["daily_close"]["session_et"] == str(_DAY)
    assert signed["screening_basis"] == raw["screening_basis"]
    assert saved["review"]["draft_sha256"] == decision_binding["draft_sha256"]

    # A newer actual close invalidates the reviewed price inside the App transaction.
    buy_command, buy_binding = active_digests[0]
    buy_review = review("active-decision-peer", buy_binding, cutoff)
    buy_save = [
        "proposal-save",
        str(analysis),
        buy_command[2],
        buy_review,
        "--db",
        str(app),
        *flags,
    ]
    before = app.read_bytes()
    assert author(buy_save, now=datetime(2026, 11, 30, 21, 1, tzinfo=UTC)) == 2
    assert capsys.readouterr().err == "FAIL US proposal save\n"
    assert app.read_bytes() == before
    assert author(buy_save, now=cutoff) == 0
    assert json.loads(capsys.readouterr().out) == buy_binding
    assert (
        author(["proposal-show", "--db", str(app), "--proposal-id", buy_binding["proposal_id"]])
        == 0
    )
    saved_buy = json.loads(capsys.readouterr().out)
    assert saved_buy["decision"]["action"] == "buy"
    assert saved_buy["analysis"]["review"]["reviewer_identity"] == "analysis-peer"
    assert saved_buy["review"]["reviewer_identity"] == "active-decision-peer"
    assert saved_buy["review"]["draft_sha256"] == buy_binding["draft_sha256"]


@pytest.mark.parametrize("action", ["no_action", "defer", "buy", "hold", "sell"])
def test_same_completed_price_and_target_preserve_a_review_across_the_next_open(
    tmp_path, screening, capsys, action
):
    close = datetime(2026, 11, 27, 18, tzinfo=UTC)
    cutoff = close + timedelta(hours=1)
    next_open = datetime(2026, 11, 30, 15, tzinfo=UTC)
    runs, raw = screening(with_sec=True, published=close + timedelta(minutes=30))
    calendar = write_calendar_capture(
        tmp_path / "calendar.json",
        start=_DAY,
        end=next_open.date(),
        sessions={_DAY: "13:00", next_open.date(): "16:00"},
        received_at=cutoff,
    )
    capture = tmp_path / "friday-price.json"
    observation = write_sip_daily_price(
        capture, ticker="GOOGL", session_et=_DAY, received_at=cutoff, price="120"
    )
    raw.update(
        cutoff_at=cutoff.isoformat(),
        prepared_at=cutoff.isoformat(),
        daily_close=sip_daily_close_fields(
            observation, ticker="GOOGL", session_et=_DAY, session_close_at=close, cutoff_at=cutoff
        ),
        comparison=_draft()["comparison"],
        unresolved=[],
    )
    draft = _write(tmp_path / "draft.json", raw)
    current = ["--daily-close-proof", str(capture), *calendar_flags(calendar)]
    flags = [*current, "--runs-path", str(runs)]

    def review(name):
        return _write(
            tmp_path / f"{name}.json",
            {
                **json.loads(capsys.readouterr().out),
                "reviewer_identity": name,
                "reviewed_at": cutoff.isoformat(),
                "conclusion": "pass",
                "notes": "Independent review of this synthetic example.",
            },
        )

    assert author(["draft-digest", draft, *flags], now=cutoff) == 0
    analysis = tmp_path / "analysis.json"
    analysis_review = review("analysis reviewer")
    assert (
        author(["save", draft, analysis_review, "--output", str(analysis), *flags], now=cutoff) == 0
    )
    payload = {
        "proposal_id": "us-proposal-screened-rollover",
        "author_identity": "decision author",
        "prepared_at": cutoff.isoformat(),
        "action": action,
        "reason": "Synthetic independently reviewed case.",
        "revisit_when": "When the evidence changes.",
    }
    advisory = action in {"no_action", "defer"}
    if not advisory:
        position = {
            "source": "owner_confirmation",
            **{key: raw[key] for key in ("venue", "ticker", "share_class")},
            "confirmed_at": cutoff.isoformat(),
            "state": "not_held" if action == "buy" else "held",
        }
        details = (
            {"kind": "price_conditional_entry", "valuation_ceiling_usd_per_share": "125"}
            if action == "buy"
            else {
                "kind": "thesis_intact" if action == "hold" else "thesis_invalidated",
                "original_thesis": "Synthetic prior hypothesis.",
                "financial_evidence_number": 1,
            }
        )
        payload["action_basis"] = {**details, "position": position}
    decision = _write(tmp_path / "decision.json", payload)
    digest = ["proposal-digest", str(analysis), decision]
    assert author([*digest, *flags], now=cutoff) == 0
    decision_review = review("decision reviewer")
    app = tmp_path / "isolated.sqlite"
    initialize_database(app)
    save = ["proposal-save", str(analysis), decision, decision_review, "--db", str(app)]

    assert author([*digest, *current], now=next_open) == 2  # Missing pinned Selection.
    assert capsys.readouterr().err == "FAIL US proposal draft\n"
    assert author([*digest, *flags], now=next_open) == 0
    capsys.readouterr()
    assert author([*save, *flags], now=next_open) == 0
    saved = json.loads(capsys.readouterr().out)
    signed = json.loads(Path(decision_review).read_bytes())
    assert saved["draft_sha256"] == signed["draft_sha256"]


def test_latest_screening_may_precede_the_independently_verified_valuation_close(
    tmp_path, screening, capsys
):
    runs, raw = screening(with_sec=True)
    monday = date(2026, 11, 30)
    close = datetime(2026, 11, 30, 21, tzinfo=UTC)
    cutoff = close + timedelta(hours=1)
    capture = tmp_path / "monday-price.json"
    observation = write_sip_daily_price(
        capture,
        ticker="GOOGL",
        session_et=monday,
        received_at=close + timedelta(minutes=2),
        price="135",
    )
    calendar = write_calendar_capture(
        tmp_path / "calendar.json",
        start=_DAY,
        end=monday,
        sessions={_DAY: "13:00", monday: "16:00"},
        received_at=cutoff,
    )
    raw.update(
        expected_session_et=str(monday),
        session_close_at=close.isoformat(),
        prepared_at=cutoff.isoformat(),
        cutoff_at=cutoff.isoformat(),
        daily_close=sip_daily_close_fields(
            observation, ticker="GOOGL", session_et=monday, session_close_at=close, cutoff_at=cutoff
        ),
        comparison=_draft()["comparison"],
        unresolved=[],
    )
    reference = raw["screening_basis"]
    file = tmp_path / "draft.json"
    flags = [
        "--runs-path",
        str(runs),
        "--daily-close-proof",
        str(capture),
        *calendar_flags(calendar),
    ]

    def digest():
        _write(file, raw)
        return author(["draft-digest", str(file), *flags], now=cutoff)

    # No implicit use of old selection as Monday's selection; explicitly name the real date.
    assert digest() == 2
    capsys.readouterr()
    reference["price_session"] = str(_DAY)
    # Friday's selection does not authorize a Friday price to stand in for Monday's close.
    short_close = datetime(2026, 11, 27, 18, tzinfo=UTC)
    stale_proof = tmp_path / "older-sip.json"
    write_sip_daily_price(
        stale_proof,
        ticker="GOOGL",
        session_et=_DAY,
        received_at=short_close + timedelta(minutes=2),
        price="135",
    )
    _write(file, raw)
    stale_flags = [str(stale_proof) if flag == str(capture) else flag for flag in flags]
    assert author(["draft-digest", str(file), *stale_flags], now=cutoff) == 2
    assert capsys.readouterr().err == "FAIL draft\n"
    assert digest() == 0
    binding = json.loads(capsys.readouterr().out)
    review = _write(
        tmp_path / "review.json",
        {
            **binding,
            "reviewer_identity": "independent reviewer",
            "reviewed_at": cutoff.isoformat(),
            "conclusion": "pass",
            "notes": "Friday discovery and Monday close verified independently.",
        },
    )
    analysis = tmp_path / "analysis.json"
    assert author(["save", str(file), review, "--output", str(analysis), *flags], now=cutoff) == 0
    capsys.readouterr()
    saved = json.loads(analysis.read_text())["draft"]
    assert saved["screening_basis"]["price_session"] == str(_DAY)
    assert saved["daily_close"]["session_et"] == str(monday)
    assert author(["render", str(analysis)]) == 0
    assert f"選抜の価格日（ET）: {_DAY}" in capsys.readouterr().out
    # This is an opinion, not an order. Current identity, position and raw SIP still apply.
    decision = _write(
        tmp_path / "decision.json",
        {
            "proposal_id": "us-proposal-lag-example",
            "author_identity": "decision author",
            "prepared_at": cutoff.isoformat(),
            "action": "buy",
            "reason": "Synthetic conditional case.",
            "revisit_when": "When the reviewed evidence changes.",
            "action_basis": {
                "kind": "price_conditional_entry",
                "valuation_ceiling_usd_per_share": "130",
                "position": {
                    "source": "owner_confirmation",
                    **{key: raw[key] for key in ("venue", "ticker", "share_class")},
                    "confirmed_at": cutoff.isoformat(),
                    "state": "not_held",
                },
            },
        },
    )
    assert author(["proposal-digest", str(analysis), decision, *flags], now=cutoff) == 0
    decision_binding = json.loads(capsys.readouterr().out)
    reviewed = _write(
        tmp_path / "decision-review.json",
        {
            **decision_binding,
            "reviewer_identity": "decision reviewer",
            "reviewed_at": cutoff.isoformat(),
            "conclusion": "pass",
            "notes": "Verified independent price evidence and basis.",
        },
    )
    later = cutoff + timedelta(minutes=10)
    screening(day=monday, published=later)
    # A future publication does not invalidate what was known at the earlier cutoff.
    assert digest() == 0
    capsys.readouterr()
    app = tmp_path / APPLICATION_DB_PATH
    initialize_database(app)
    save = ["proposal-save", str(analysis), decision, reviewed, "--db", str(app), *flags]
    # It does prevent *new* publication once available. No record is written on failure.
    assert author(save, now=later) == 2
    assert capsys.readouterr().err == "FAIL US proposal save\n"
    with sqlite3.connect(app) as connection:
        assert connection.execute("SELECT COUNT(*) FROM us_equity_proposal").fetchone()[0] == 0
    assert author(save, now=cutoff) == 0
    capsys.readouterr()
    export_read_models(tmp_path, tmp_path / "serving")
    served = json.loads((tmp_path / "serving/views/latest-us-proposal.json").read_bytes())[
        "proposal"
    ]
    assert served["action"] == "buy"
    assert served["comparison_price"]["price_usd"] == "135"
    assert (served["screening_session_et"], served["session_et"]) == (str(_DAY), str(monday))
    assert "screening_basis" not in served
    assert served["action_basis"]["condition_met_at_recorded_close"] is False


def test_research_review_crosses_ny_midnight_without_changing_the_known_close(
    tmp_path, capsys, screening
):
    runs, raw = screening(with_sec=True)
    # A Sunday receipt through Sunday cannot say whether Monday has closed.
    cutoff = datetime(2026, 11, 30, 4, 58, tzinfo=UTC)
    check_at = cutoff + timedelta(minutes=4)
    monday, prior = date(2026, 11, 30), date(2026, 11, 25)
    friday_close = datetime(2026, 11, 27, 18, tzinfo=UTC)
    original = write_calendar_capture(
        tmp_path / "calendar-sunday.json",
        start=prior,
        end=date(2026, 11, 29),
        sessions={prior: "16:00", _DAY: "13:00"},
        received_at=cutoff,
    )

    def check_proof(name, received_at, *, friday_end="13:00"):
        return write_calendar_capture(
            tmp_path / name,
            start=prior,
            end=monday,
            sessions={prior: "16:00", _DAY: friday_end, monday: "16:00"},
            received_at=received_at,
        )

    checked = check_proof("calendar-monday.json", check_at)
    future = check_proof("calendar-not-received.json", check_at + timedelta(seconds=1))
    different_close = check_proof("calendar-different-close.json", check_at, friday_end="12:00")
    capture = tmp_path / "sip-close.json"
    observations = write_sip_daily_price(
        capture,
        ticker="GOOGL",
        session_et=_DAY,
        received_at=cutoff,
        price="120",
    )
    raw.update(
        cutoff_at=cutoff.isoformat(),
        prepared_at=cutoff.isoformat(),
        daily_close=sip_daily_close_fields(
            observations,
            ticker="GOOGL",
            session_et=_DAY,
            session_close_at=friday_close,
            cutoff_at=cutoff,
        ),
        comparison=_draft()["comparison"],
        unresolved=[],
    )
    draft = _write(tmp_path / "cutoff-draft.json", raw)
    proof_flags = ["--runs-path", str(runs), "--daily-close-proof", str(capture)]
    original_flags = [*proof_flags, *calendar_flags(original)]
    assert author(["draft-digest", draft, *original_flags], now=cutoff) == 0
    first = json.loads(capsys.readouterr().out)
    checked_flags = [*original_flags, "--checked-calendar-proof", str(checked)]
    assert author(["draft-digest", draft, *checked_flags], now=check_at) == 0
    assert json.loads(capsys.readouterr().out) == first
    review = _write(
        tmp_path / "cutoff-review.json",
        {
            **first,
            "reviewer_identity": "independent research reviewer",
            "reviewed_at": check_at.isoformat(),
            "conclusion": "pass",
            "notes": "Synthetic old draft retained unchanged.",
        },
    )
    output = tmp_path / "cutoff-reviewed.json"
    save = ["save", draft, review, "--output", str(output)]
    for flags, checked_at in (
        (original_flags, check_at),
        ([*proof_flags, *calendar_flags(checked)], check_at),
        ([*original_flags, "--checked-calendar-proof", str(original)], check_at),
        ([*original_flags, "--checked-calendar-proof", str(future)], check_at),
        ([*original_flags, "--checked-calendar-proof", str(different_close)], check_at),
        (checked_flags, datetime(2026, 11, 30, 21, 1, tzinfo=UTC)),
    ):
        assert author([*save, *flags], now=checked_at) == 2
        assert capsys.readouterr().err == "FAIL draft\n"
        assert not output.exists()
    assert author([*save, *checked_flags], now=check_at) == 0
    saved = json.loads(output.read_bytes())
    assert saved["review"]["draft_sha256"] == first["draft_sha256"]
    assert saved["draft"]["cutoff_at"] == cutoff.isoformat().replace("+00:00", "Z")
    assert saved["draft"]["expected_session_et"] == str(_DAY)


@pytest.mark.parametrize(
    "command",
    [
        ("proposal-digest", "report.json", "decision.json"),
        ("proposal-save", "report.json", "decision.json", "review.json", "--db", "app.sqlite"),
    ],
)
def test_a_second_calendar_is_only_used_to_check_research(command, capsys):
    with pytest.raises(SystemExit) as error:
        author([*command, "--checked-calendar-proof", "extra-calendar.json"])
    assert error.value.code == 2
    assert capsys.readouterr().err == "FAIL arguments\n"
