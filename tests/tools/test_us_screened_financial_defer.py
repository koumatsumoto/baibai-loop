"""Replay a finance-only discovery through the real non-executing US proposal and serving."""

import gzip
import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path

from tests.helpers.us_research_admission import (
    calendar_flags,
    write_calendar_capture,
)
from tests.jobs.integration import test_us_financial_publication as financial
from tests.tools.test_us_research_report import _draft, _write
from tools.experiments.us_research_report import main

from baibai_engine.investment_judgment.us_proposal import USProposalDraft
from baibai_engine.investment_judgment.workflow.us_selection_context import (
    read_us_discovery_context,
)
from baibai_engine.machine_analysis.observations.financials.sec_companyfacts import (
    sec_filing_index_url,
)
from baibai_engine.machine_analysis.screening import selection_store
from baibai_engine.storage.paths import APPLICATION_DB_PATH
from baibai_engine.storage.sqlite.application.write import initialize_database
from baibai_engine.storage.sqlite.snapshot import create_snapshot

_PUBLISHED = datetime(2026, 11, 28, 13, tzinfo=UTC)
_BASIS_FIELDS = ("generation_id", "screening_selection_id", "selection_sha256")


def _wire_sha(value):
    encoded = json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )
    return sha256(encoded.encode()).hexdigest()


def test_financial_research_without_price_stays_private(tmp_path, capsys, monkeypatch):
    class SelectionClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return _PUBLISHED.astimezone(tz)

    monkeypatch.setattr(selection_store, "datetime", SelectionClock)
    ready = financial._financial_input()
    source = tmp_path / "computed-runs.sqlite"
    assert financial._publish(source, ready) == "published"
    runs = tmp_path / "pinned-runs.sqlite"
    create_snapshot(source, runs, compact=True)
    original_runs = sha256(runs.read_bytes()).hexdigest()
    session = ready.technical.price_session
    context = read_us_discovery_context(
        path=runs,
        as_of=session,
        known_at=_PUBLISHED,
        generation_id=None,
        selection_id=None,
        page=0,
        question="operating_recovery",
    )
    assert context["status"] == "ready"
    assert context["technical_matched_count"] == context["price_ready_count"] == 0
    assert context["financial_candidate_count"] == context["matched_count"] == 1
    (candidate,) = context["candidates"]
    assert candidate["technical_model"] is None
    growth = candidate["financial_screening"]["growth"]
    assert growth["state"] == "research_candidate"
    assert growth["matched_paths"] == ["operating_recovery"]
    evidence = candidate["financial_model"]["payload"]
    assert evidence["source"] == "sec_edgar"
    cik, issuer = evidence["issuer_cik"], evidence["issuer_observations"]
    (operating,) = (
        row
        for row in issuer["periodic"]
        if row["metric"] == "operating_income" and row["basis"] == "quarter"
    )
    assert (operating["current"]["amount"], operating["prior"]["amount"]) == ("30", "10")
    basis = {name: context[name] for name in _BASIS_FIELDS}
    with closing(sqlite3.connect(runs)) as connection:
        (compressed,) = connection.execute(
            "SELECT payload_gzip FROM screening_selection WHERE selection_id=?",
            (basis["screening_selection_id"],),
        ).fetchone()
    assert basis["selection_sha256"] == sha256(gzip.decompress(compressed)).hexdigest()

    calendar = write_calendar_capture(
        tmp_path / "pinned-calendar.json",
        start=session,
        end=session + timedelta(days=1),
        sessions={session: "13:00"},
        received_at=_PUBLISHED,
    )
    flags = ["--runs-path", str(runs), *calendar_flags(calendar)]
    raw = _draft(ticker=candidate["symbol"])
    raw.update(
        report_id="us-report-financial-only-synthetic",
        screening_basis=basis,
        financial_evidence=[
            {
                "source_url": sec_filing_index_url(cik, issuer["periodic_accession"]),
                "period_end": operating["current"]["period_end"],
                "observed_at": operating["current"]["companyfacts_received_at"],
                "fact_and_scope": "合成の同一発行体・比較可能な四半期営業利益。30対10 USD。",
            }
        ],
        thesis="合成の当期営業利益率の改善。",
        strongest_countercase="合成の一時費用反転は持続的回復とは限らない。",
        iex_band=None,
        official_close=None,
        daily_close=None,
        comparison=None,
        unresolved=["同一上場銘柄・同一立会の価格を未観測。"],
    )
    assert raw["cik"] == cik
    wrong = _write(tmp_path / "wrong-issuer.json", {**raw, "cik": "0000123456"})
    assert (
        main(["draft-digest", wrong, *flags], now=datetime.fromisoformat(raw["prepared_at"])) == 2
    )
    assert capsys.readouterr().err == "FAIL draft\n"
    report_prepared = datetime.fromisoformat(raw["prepared_at"])
    fact = raw["financial_evidence"][0]
    accepted = datetime.fromisoformat(operating["current"]["filing"]["accepted_at"])
    before = accepted - timedelta(microseconds=1)
    for url, observed, expected in (
        (fact["source_url"], before, 2),
        (fact["source_url"], accepted, 0),
        (sec_filing_index_url(cik, "0000000001-25-000001"), before, 0),
        (sec_filing_index_url("0000123456", issuer["periodic_accession"]), before, 0),
        ("https://issuer.example/investors/earnings", before, 0),
    ):
        citation = {**fact, "source_url": url, "observed_at": observed.isoformat()}
        cited = _write(tmp_path / "citation.json", {**raw, "financial_evidence": [citation]})
        assert main(["draft-digest", cited, *flags], now=report_prepared) == expected
        captured = capsys.readouterr()
        assert captured.err == ("FAIL draft\n" if expected else "")
    draft = _write(tmp_path / "draft.json", raw)
    assert main(["draft-digest", draft, *flags], now=report_prepared) == 0
    report_binding = json.loads(capsys.readouterr().out)
    report_reviewed = report_prepared + timedelta(hours=1)
    report_review = _write(
        tmp_path / "report-review.json",
        {
            **report_binding,
            "reviewer_identity": "independent synthetic financial reviewer",
            "reviewed_at": report_reviewed.isoformat(),
            "conclusion": "pass",
            "notes": "合成の四半期値・発行体・価格未観測を別担当で確認。",
        },
    )
    reviewed = tmp_path / "reviewed.json"
    assert (
        main(["save", draft, report_review, "--output", str(reviewed), *flags], now=report_reviewed)
        == 0
    )
    assert capsys.readouterr().err == ""
    analysis = json.loads(reviewed.read_bytes())
    assert analysis["draft"]["screening_basis"] == basis
    assert analysis["draft"]["cik"] == cik
    assert report_binding["draft_sha256"] == _wire_sha(analysis["draft"])
    assert main(["render", str(reviewed)]) == 0
    private_report = capsys.readouterr().out.encode()
    assert sha256(private_report).hexdigest() == analysis["rendered_sha256"]

    decision_prepared = report_reviewed + timedelta(hours=1)
    decision_reviewed = decision_prepared + timedelta(hours=1)
    publish_at = decision_reviewed + timedelta(hours=1)
    observed_at = datetime.fromisoformat(raw["financial_evidence"][0]["observed_at"])
    citation = {
        "label": "合成SEC CompanyFacts 10-Q 四半期営業利益の前年同期比較",
        "observed_at": observed_at.astimezone(UTC).isoformat().replace("+00:00", "Z"),
    }
    perspectives = [
        {
            "model": "company_financials",
            "assessment": "supportive",
            "summary": "同じ発行体の比較可能な四半期で営業利益が10から30 USDに改善。",
            "sources": [citation],
        },
        {
            "model": "company_growth",
            "assessment": "mixed",
            "summary": "四半期の回復は確認したが、一時費用の反転なら持続成長とはいえない。",
            "sources": [citation],
        },
    ]
    decision = _write(
        tmp_path / "decision.json",
        {
            "proposal_id": "us-proposal-financial-only-synthetic",
            "author_identity": "synthetic decision author",
            "prepared_at": decision_prepared.isoformat(),
            "action": "defer",
            "reason": "比較に使える同じ立会の株価を確認できていない。",
            "revisit_when": "同一取引銘柄の適格な価格が確認できたとき。",
            "model_perspectives": perspectives,
        },
    )
    # Independent review does not replace verified price evidence.
    authored = USProposalDraft.model_validate_json(Path(decision).read_bytes()).model_dump(
        mode="json"
    )
    decision_binding = {
        "proposal_id": authored["proposal_id"],
        "draft_sha256": _wire_sha({"analysis": analysis, "decision": authored}),
    }
    review_wire = {
        **decision_binding,
        "reviewer_identity": "independent synthetic decision reviewer",
        "reviewed_at": decision_reviewed.isoformat(),
        "conclusion": "pass",
        "notes": "株価を補わず保留する当時の合成判断を別担当で確認。",
    }
    decision_review = _write(tmp_path / "decision-review.json", review_wire)
    app = tmp_path / APPLICATION_DB_PATH
    initialize_database(app)
    before = app.read_bytes()
    for command, clock in (
        (["proposal-digest", str(reviewed), decision, *flags], decision_prepared),
        (
            ["proposal-save", str(reviewed), decision, decision_review, "--db", str(app), *flags],
            publish_at,
        ),
    ):
        assert main(command, now=clock) == 2
        output = capsys.readouterr()
        assert (output.out, output.err) == ("", "FAIL US proposal price unverified\n")
    assert app.read_bytes() == before
    assert main(["proposal-show", "--db", str(app)]) == 1
    assert capsys.readouterr().out == "null\n"

    assert sha256(runs.read_bytes()).hexdigest() == original_runs
