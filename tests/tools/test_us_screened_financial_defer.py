"""Replay finance-only discovery through a reviewed, private US research report."""

import gzip
import json
import sqlite3
from contextlib import closing
from copy import deepcopy
from datetime import UTC, datetime, timedelta, timezone
from hashlib import sha256

import pytest
from pydantic import TypeAdapter
from tests.engine.machine_analysis.screening.test_us_financial_discovery import _adi_annual_release
from tests.helpers.us_research_admission import (
    calendar_flags,
    write_calendar_capture,
)
from tests.jobs.integration import test_us_financial_publication as financial
from tests.tools.test_us_research_report import _draft, _write
from tools.experiments.us_research_report import main

from baibai_engine.investment_judgment.workflow.us_selection_context import (
    _check_selected_filing_clock,
    read_us_discovery_context,
)
from baibai_engine.machine_analysis.observations.financials.sec_companyfacts import (
    sec_filing_index_url,
)
from baibai_engine.machine_analysis.observations.financials.sec_fiscal_observations import (
    SecIssuerFinancialObservations,
    with_reported_year_end_quarter,
)
from baibai_engine.machine_analysis.screening import selection_store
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
    ready = financial._financial_input(preceding_cash=True)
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
    prior = next(
        row["current"]
        for row in issuer["preceding_annual_cash"]
        if row["metric"] == "operating_cash_flow"
    )
    prior_accepted = datetime.fromisoformat(prior["filing"]["accepted_at"])
    prior_before = prior_accepted - timedelta(microseconds=1)
    prior_accession = prior["filing"]["accession"]
    prior_url = sec_filing_index_url(cik, prior_accession)
    prior_document = prior_url.rsplit("/", 1)[0] + "/prior.htm"
    current_document = fact["source_url"].rsplit("/", 1)[0] + "/current.htm"
    assert prior_url == prior["publicly_observed_by"]["index_url"]
    assert prior_accepted < datetime.fromisoformat(prior["companyfacts_received_at"])
    for period_end, citations in (
        (
            prior["period_end"],
            (
                (prior_url, prior_before, 2),
                (prior_url, prior_accepted, 0),
                (prior_url + "#financial", prior_before, 2),
                (prior_url + "#financial", prior_accepted, 0),
                (prior_url, prior_accepted + timedelta(seconds=1), 0),
                (prior_document, prior_before, 2),
                (prior_document + "#financial", prior_before, 2),
                (prior_document, prior_accepted, 0),
                (prior_document, prior_accepted + timedelta(seconds=1), 0),
                (sec_filing_index_url("0000123456", prior_accession), prior_before, 0),
                ("https://issuer.example/investors/earnings", prior_before, 0),
            ),
        ),
        (
            fact["period_end"],
            (
                (fact["source_url"], before, 2),
                (fact["source_url"], accepted, 0),
                (fact["source_url"] + "#:~:text=Operating%20Income", before, 2),
                (fact["source_url"] + "#:~:text=Operating%20Income", accepted, 0),
                (current_document, before, 2),
                (current_document + "#financial", before, 2),
                (current_document, accepted, 0),
                (current_document, accepted.astimezone(timezone(timedelta(hours=-5))), 0),
                (current_document, accepted + timedelta(seconds=1), 0),
                (current_document + "?source=other", before, 0),
                (current_document.rsplit("/", 1)[0] + "/nested/current.htm", before, 0),
                (current_document.rsplit("/", 1)[0] + "/current.xml", before, 0),
                (sec_filing_index_url(cik, "0000000001-25-000001") + "#financial", before, 0),
                (sec_filing_index_url(cik, "0000000001-25-000001"), before, 0),
                (sec_filing_index_url("0000123456", issuer["periodic_accession"]), before, 0),
                ("https://issuer.example/investors/earnings", before, 0),
            ),
        ),
    ):
        for url, observed, expected in citations:
            citation = {
                **fact,
                "source_url": url,
                "observed_at": observed.isoformat(),
                "period_end": period_end,
            }
            cited = _write(tmp_path / "citation.json", {**raw, "financial_evidence": [citation]})
            assert main(["draft-digest", cited, *flags], now=report_prepared) == expected
            captured = capsys.readouterr()
            assert captured.err == ("FAIL draft\n" if expected else "")
            if expected:
                assert not captured.out
    with pytest.raises(ValueError, match="SEC filing citation precedes EDGAR acceptance"):
        _check_selected_filing_clock(
            cik, issuer, ((fact["source_url"], accepted), (current_document, before))
        )
    _check_selected_filing_clock(
        cik,
        issuer,
        (
            (
                sec_filing_index_url("0000123456", issuer["periodic_accession"]).rsplit("/", 1)[0]
                + "/current.htm",
                before,
            ),
            (
                sec_filing_index_url(cik, "0000000001-25-000001").rsplit("/", 1)[0]
                + "/current.htm",
                before,
            ),
        ),
    )
    # A previous accession is not a clock authority without a valid same-filing
    # preceding annual scope and canonical retained index.
    for field, value in (
        ("report_end", "2025-01-01"),
        ("index_url", sec_filing_index_url(cik, "0000000001-25-000001")),
    ):
        unproved = deepcopy(issuer)
        for row in unproved["preceding_annual_cash"]:
            for column in (row["current"], row["prior"]):
                if isinstance(column, dict) and column.get("publicly_observed_by") is not None:
                    column["publicly_observed_by"][field] = value
        _check_selected_filing_clock(
            cik, unproved, ((prior_url, prior_before), (prior_document, prior_before))
        )
    _check_selected_filing_clock(
        cik,
        {**issuer, "preceding_annual_cash": None},
        ((prior_url, prior_before), (prior_document, prior_before)),
    )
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
    private_report = capsys.readouterr().out
    assert sha256(private_report.encode()).hexdigest() == analysis["rendered_sha256"]
    for text in (
        fact["fact_and_scope"],
        raw["thesis"],
        raw["strongest_countercase"],
        raw["unresolved"][0],
    ):
        assert text in private_report
    assert "現金との差 USD" not in private_report

    assert sha256(runs.read_bytes()).hexdigest() == original_runs


@pytest.mark.parametrize("retained", [False, True])
def test_screened_report_checks_only_the_exact_year_end_release_acceptance(retained):
    issuer, annual, release = _adi_annual_release()
    fixed = (
        with_reported_year_end_quarter(issuer, annual, release, cutoff=release.received_at)
        if retained
        else issuer
    )
    raw = TypeAdapter(SecIssuerFinancialObservations).dump_python(fixed, mode="json")
    # Compare the actual instants, not the timezone offset strings. A cited
    # independent observation is possible before this system fetched the original.
    accepted = release.accepted_at.astimezone(timezone(timedelta(hours=-5)))
    before = accepted - timedelta(seconds=1)
    assert accepted < release.received_at
    for url in (
        sec_filing_index_url(issuer.issuer_cik, release.release_accession),
        release.exhibit_url,
        release.exhibit_url + "#financial",
    ):
        if retained:
            with pytest.raises(ValueError, match="SEC filing citation precedes EDGAR acceptance"):
                _check_selected_filing_clock(issuer.issuer_cik, raw, ((url, before),))
        else:
            _check_selected_filing_clock(issuer.issuer_cik, raw, ((url, before),))
        _check_selected_filing_clock(issuer.issuer_cik, raw, ((url, accepted),))
    _check_selected_filing_clock(
        issuer.issuer_cik, raw, (("https://investor.analog.com/earnings", before),)
    )
    # Only the already pinned release index/exhibit URL carries its 8-K clock.
    other_release_doc = release.exhibit_url.rsplit("/", 1)[0] + "/unbound.htm"
    _check_selected_filing_clock(issuer.issuer_cik, raw, ((other_release_doc, before),))


@pytest.mark.parametrize(
    ("balance", "shares"), [(True, True), (True, False), (False, True), (False, False)]
)
def test_selected_annual_without_comparatives_uses_independent_filing_clock(
    tmp_path, capsys, monkeypatch, balance, shares
):
    class SelectionClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return _PUBLISHED.astimezone(tz)

    monkeypatch.setattr(selection_store, "datetime", SelectionClock)
    # Same valid native shape as a fiscal transition: current 12 months, prior
    # 11 months, no comparable annual columns. All amounts and clocks are synthetic.
    ready = financial._financial_input(
        annual_cash=True,
        short_annual_comparison=True,
        reported_balance=balance,
        reported_shares=shares,
    )
    ready = financial._with_price(ready, ready.technical.rows[0].target, rebound=True)
    runs = tmp_path / "runs.sqlite"
    assert financial._publish(runs, ready) == "published"
    original = sha256(runs.read_bytes()).hexdigest()
    session = ready.technical.price_session
    context = read_us_discovery_context(
        path=runs,
        as_of=session,
        known_at=_PUBLISHED,
        generation_id=None,
        selection_id=None,
        page=0,
    )
    (candidate,) = context["candidates"]
    assert candidate["technical_state"] == "matched"
    assert candidate["financial_screening"]["growth"]["state"] == "input_unresolved"
    issuer = candidate["financial_model"]["payload"]["issuer_observations"]
    assert issuer["periodic"] == []
    assert (issuer.get("reported_balance_facts") is not None) is balance
    assert (issuer.get("reported_common_shares") is not None) is shares
    cik, accession = issuer["issuer_cik"], issuer["periodic_accession"]
    filing = financial.sec_fixture._filing().filing
    accepted = filing.accepted_at
    url = sec_filing_index_url(cik, accession)
    document = url.rsplit("/", 1)[0] + "/annual.htm"
    for key in ("reported_balance_facts", "reported_common_shares"):
        witness = issuer.get(key)
        if witness is not None:
            assert datetime.fromisoformat(witness["filing"]["accepted_at"]) == accepted
            assert witness["publicly_observed_by"]["index_url"] == url
            assert accepted < datetime.fromisoformat(witness["companyfacts_received_at"])
    if shares:
        assert issuer["reported_common_shares"]["measurement_date"] != issuer["periodic_period_end"]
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
        report_id="us-report-annual-balance-clock-synthetic",
        screening_basis={name: context[name] for name in _BASIS_FIELDS},
        thesis="合成の年次貸借報告を確認。",
        strongest_countercase="合成の継続利益は未確認。",
        iex_band=None,
        official_close=None,
        daily_close=None,
        comparison=None,
        unresolved=["単独の報告貸借で利益や分配余力を確定しない。"],
    )
    prepared = datetime.fromisoformat(raw["prepared_at"])
    # Independent observation at acceptance is allowed; receipt time is not a floor.
    for cite, at, status in (
        (url, accepted - timedelta(seconds=1), 2 if balance or shares else 0),
        (url + "#balance", accepted - timedelta(seconds=1), 2 if balance or shares else 0),
        (url, accepted, 0),
        (url, accepted + timedelta(seconds=1), 0),
        (url + "#balance", accepted, 0),
        (document, accepted - timedelta(microseconds=1), 2 if balance or shares else 0),
        (
            document + "#balance",
            accepted - timedelta(microseconds=1),
            2 if balance or shares else 0,
        ),
        (document, accepted, 0),
        (document, accepted + timedelta(seconds=1), 0),
        (sec_filing_index_url("0000123456", accession), accepted - timedelta(seconds=1), 0),
        (sec_filing_index_url(cik, "0000000001-25-000001"), accepted - timedelta(seconds=1), 0),
        ("https://issuer.example/ir", accepted - timedelta(seconds=1), 0),
    ):
        raw["financial_evidence"] = [
            {
                "source_url": cite,
                "period_end": issuer["periodic_period_end"],
                "observed_at": at.isoformat(),
                "fact_and_scope": "合成の選択済み10-K報告範囲の確認。",
            }
        ]
        draft = _write(tmp_path / "citation.json", raw)
        assert main(["draft-digest", draft, *flags], now=prepared) == status
        output = capsys.readouterr()
        assert output.err == ("FAIL draft\n" if status else "")
        if status:
            assert not output.out
    assert sha256(runs.read_bytes()).hexdigest() == original
    # An unrelated/mismatched instant, ticker issuer, accession, or index is
    # not a clock witness; report acceptance may not be inferred from it.
    before = accepted - timedelta(seconds=1)
    for field, value in (
        ("issuer_cik", "0000123456"),
        ("accession", "0000000001-25-000001"),
        ("index_url", "https://issuer.example/not-index"),
        ("report_end", "2025-09-30"),
        ("receipt_id", ""),
    ):
        changed = deepcopy(issuer)
        for key in ("reported_balance_facts", "reported_common_shares"):
            if changed.get(key) is not None:
                changed[key]["publicly_observed_by"][field] = value
        _check_selected_filing_clock(cik, changed, ((url, before), (document, before)))
    if balance:
        changed = {**issuer, "reported_common_shares": None}
        changed = deepcopy(changed)
        changed["reported_balance_facts"]["measurement_date"] = "2025-09-30"
        _check_selected_filing_clock(cik, changed, ((url, before), (document, before)))
    for field, value in (
        ("issuer_cik", "0000123456"),
        ("accession", "0000000001-25-000001"),
        ("receipt_id", ""),
    ):
        changed = deepcopy(issuer)
        for key in ("reported_balance_facts", "reported_common_shares"):
            if changed.get(key) is not None:
                changed[key]["filing"][field] = value
        _check_selected_filing_clock(cik, changed, ((url, before), (document, before)))
    if balance and shares:
        changed = deepcopy(issuer)
        changed["reported_balance_facts"]["publicly_observed_by"]["receipt_id"] = ""
        with pytest.raises(ValueError, match="SEC filing citation precedes EDGAR acceptance"):
            _check_selected_filing_clock(cik, changed, ((url, before), (document, before)))
