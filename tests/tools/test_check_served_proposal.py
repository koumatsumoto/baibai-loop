"""現在の正式提案の配信照合。古い表示・選定は復元しない。"""

import json
import sqlite3
from contextlib import closing
from datetime import timedelta

import pytest
from tests.helpers.proposal import PUBLISHED, backend_case, reviewed_proposal
from tests.helpers.serving import read_latest_proposal
from tools.diagnostics.check_served_proposal import main

from baibai_engine.investment_judgment.trade_proposal.contracts import TradeProposal
from baibai_engine.investment_judgment.trade_proposal.record_contracts import (
    HumanProposalReportDraft,
    ProposalCorrectionDraft,
    ProposalReference,
)
from baibai_engine.investment_judgment.trade_proposal.records import ProposalRecordService
from baibai_engine.investment_judgment.trade_proposal.service import TradeProposalService


def _publish(case, *, at=PUBLISHED, **draft):
    return TradeProposalService(
        case.app,
        listing_reader=case.listing_reader,
        sqlite_path=case.market,
        clock=lambda: at,
    ).publish(reviewed_proposal(case, **draft))


def _capture(case, path):
    latest = read_latest_proposal(case.app, generated_at=PUBLISHED + timedelta(days=1))
    path.write_text(latest.model_dump_json(), encoding="utf-8")
    return path


def _args(db, latest):
    return ["--db", str(db), "--latest-json", str(latest)]


def _complete(case, published):
    case.operations.complete(
        case.operation.operation_id,
        proposal_id=published.proposal_id,
        result="合成の調査結果",
        next="別途依頼",
        completed_at=published.published_at,
    )


@pytest.fixture
def fixed(tmp_path):
    case = backend_case(tmp_path)
    published = _publish(case)
    _complete(case, published)
    latest = _capture(case, tmp_path / "private-latest.json")
    return case, published, latest


def test_matches_exact_latest_and_completed_v5_case_without_history(fixed, capsys, mocker):
    case, published, latest = fixed
    before = case.app.read_bytes(), latest.read_bytes()
    saved_reads = mocker.spy(TradeProposal, "model_validate_json")
    assert (
        main(
            [
                *_args(case.app, latest),
                "--proposal-id",
                published.proposal_id,
                "--require-completed",
            ]
        )
        == 0
    )
    assert capsys.readouterr().out.splitlines() == [
        "PASS app_publication",
        "PASS captured_latest",
        "PASS fixed_case",
        "PASS completed_case",
    ]
    assert before == (case.app.read_bytes(), latest.read_bytes())
    saved_reads.assert_called_once()


@pytest.mark.parametrize("clock", [None, "not-a-clock", "2026-10-15T18:00:00"])
def test_jp_detail_link_clock_is_required_even_when_signed_content_is_exact(fixed, capsys, clock):
    case, published, latest = fixed
    body = json.loads(latest.read_bytes())
    if clock is None:
        del body["generated_at"]
    else:
        body["generated_at"] = clock
    latest.write_text(json.dumps(body), encoding="utf-8")
    assert main([*_args(case.app, latest), "--proposal-id", published.proposal_id]) == 1
    assert capsys.readouterr().out.splitlines() == ["PASS app_publication", "FAIL captured_latest"]


def test_generated_clock_covers_visible_human_report_receipt(fixed, capsys):
    case, published, latest = fixed
    received = published.published_at + timedelta(minutes=1)
    ProposalRecordService(case.app, clock=lambda: received).report(
        HumanProposalReportDraft(
            report_id="synthetic-visible-report",
            proposal_ref=ProposalReference(
                proposal_id=published.proposal_id, draft_sha256=published.review.draft_sha256
            ),
            outcome="not_purchased",
            statement="合成の報告",
            reported_at=published.published_at,
        )
    )
    _capture(case, latest)
    body = json.loads(latest.read_bytes())
    assert body["proposal"]["human_reports"][0]["report_id"] == "synthetic-visible-report"
    args = [*_args(case.app, latest), "--proposal-id", published.proposal_id, "--require-completed"]
    for stamp in (published.published_at - timedelta(days=1), received - timedelta(microseconds=1)):
        body["generated_at"] = stamp.isoformat()
        latest.write_text(json.dumps(body), encoding="utf-8")
        assert main(args) == 1
        assert capsys.readouterr().out.splitlines()[-1] == "FAIL captured_latest"
    body["generated_at"] = received.isoformat()
    latest.write_text(json.dumps(body), encoding="utf-8")
    assert main(args) == 0
    assert capsys.readouterr().out.splitlines()[-1] == "PASS completed_case"


def test_corrected_latest_uses_effective_receipt_without_reconstructing_prior_view(
    tmp_path, capsys
):
    case = backend_case(tmp_path)
    first = _publish(case)
    second = _publish(
        case,
        at=PUBLISHED + timedelta(minutes=1),
        action="no_action",
        proposal_id="investment-proposal-00000000-0000-4000-8000-000000000004",
    )
    received = second.published_at + timedelta(minutes=1)
    replacement = ProposalReference(
        proposal_id=first.proposal_id, draft_sha256=first.review.draft_sha256
    )
    erroneous = ProposalReference(
        proposal_id=second.proposal_id, draft_sha256=second.review.draft_sha256
    )
    ProposalRecordService(case.app, clock=lambda: received).correct(
        ProposalCorrectionDraft(
            correction_id="synthetic-current-correction",
            erroneous_ref=erroneous,
            replacement_ref=replacement,
            reason="合成の訂正",
        ),
        expected_latest_ref=erroneous,
    )
    latest = _capture(case, tmp_path / "private-latest.json")
    args = [*_args(case.app, latest), "--proposal-id", first.proposal_id]
    assert main(args) == 0
    assert capsys.readouterr().out.splitlines()[-1] == "PASS captured_latest"
    raw = json.loads(latest.read_bytes())
    assert raw["proposal"]["corrections"][0]["correction_id"] == "synthetic-current-correction"
    raw["generated_at"] = second.published_at.isoformat()
    latest.write_text(json.dumps(raw), encoding="utf-8")
    assert main(args) == 1
    assert capsys.readouterr().out.splitlines()[-1] == "FAIL captured_latest"


def test_missing_market_and_unreadable_prior_report_do_not_block_current_v5(tmp_path, capsys):
    case = backend_case(tmp_path)
    old = _publish(case)
    current = _publish(
        case,
        at=PUBLISHED + timedelta(minutes=1),
        action="no_action",
        proposal_id="investment-proposal-00000000-0000-4000-8000-000000000004",
    )
    _complete(case, current)
    with closing(sqlite3.connect(case.app)) as connection, connection:
        connection.execute("DROP TRIGGER investment_proposal_immutable")
        connection.execute(
            "UPDATE investment_proposal SET draft_sha256=? WHERE proposal_id=?",
            ("0" * 64, old.proposal_id),
        )
    case.market.unlink()
    case.runs.unlink()
    selected = read_latest_proposal(case.app)
    assert selected.proposal.proposal_id == current.proposal_id
    latest = _capture(case, tmp_path / "private-latest.json")
    before = case.app.read_bytes()
    assert (
        main(
            [*_args(case.app, latest), "--proposal-id", current.proposal_id, "--require-completed"]
        )
        == 0
    )
    assert main([*_args(case.app, latest), "--proposal-id", old.proposal_id]) == 1
    assert capsys.readouterr().out.splitlines()[-1] == "FAIL app_publication"
    assert case.app.read_bytes() == before


def test_default_does_not_reconstruct_old_selection_or_claim_v5_completion(fixed, capsys):
    case, published, latest = fixed
    with closing(sqlite3.connect(case.app)) as connection, connection:
        payload = json.loads(
            connection.execute(
                "SELECT payload FROM operation_session WHERE operation_id=?",
                (case.operation.operation_id,),
            ).fetchone()[0]
        )
        selection = next(
            item for item in payload["artifacts"] if item["kind"] == "research_selection"
        )
        assert selection["schema_version"] == 5
        selection["schema_version"] = 4
        connection.execute("DROP TRIGGER operation_session_completed_no_update")
        connection.execute(
            "UPDATE operation_session SET payload=? WHERE operation_id=?",
            (json.dumps(payload), case.operation.operation_id),
        )
    _capture(case, latest)
    before = case.app.read_bytes()
    args = [*_args(case.app, latest), "--proposal-id", published.proposal_id]
    assert main(args) == 0
    assert capsys.readouterr().out.splitlines() == ["PASS app_publication", "PASS captured_latest"]
    assert main([*args, "--require-completed"]) == 1
    assert capsys.readouterr().out.splitlines()[-1] == "FAIL fixed_case"
    assert case.app.read_bytes() == before


def test_current_display_is_not_case_completion(tmp_path, capsys):
    case = backend_case(tmp_path)
    published = _publish(case)
    latest = _capture(case, tmp_path / "private-latest.json")
    args = [*_args(case.app, latest), "--proposal-id", published.proposal_id]
    assert main(args) == 0
    assert capsys.readouterr().out.splitlines()[-1] == "PASS captured_latest"
    assert main([*args, "--require-completed"]) == 1
    assert capsys.readouterr().out.splitlines()[-1] == "FAIL completed_case"


@pytest.mark.parametrize(
    "damage", ["foreign_ticker", "wrong_price", "wrong_selection", "past_body", "malformed"]
)
def test_rejects_unverified_current_bytes_without_leaking_inputs(fixed, capsys, damage):
    case, published, latest = fixed
    body = json.loads(latest.read_bytes())
    if damage == "foreign_ticker":
        body["proposal"]["items"][0]["ticker"] = "private-unexpected-ticker"
    elif damage == "wrong_price":
        body["proposal"]["items"][0]["terms"]["limit_price_yen"] = "999"
    elif damage == "past_body":
        body["history"] = {"proposals": [{"reason": "private-obsolete-proposal"}]}
    elif damage == "wrong_selection":
        body["proposal"]["saved_market_context"] = {"selection_sha256": "0" * 64}
    latest.write_text(
        "private-unexpected-body" if damage == "malformed" else json.dumps(body),
        encoding="utf-8",
    )
    assert main([*_args(case.app, latest), "--proposal-id", published.proposal_id]) == 1
    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out.splitlines() == ["PASS app_publication", "FAIL captured_latest"]


def test_absent_app_is_not_created_or_treated_as_empty(tmp_path, capsys):
    absent = tmp_path / "private-missing.sqlite"
    assert main(_args(absent, tmp_path / "one")) == 1
    assert not absent.exists()
    assert capsys.readouterr().out == "FAIL app_publication\n"


@pytest.mark.parametrize("retired_option", ["--history-json", "--history-proposal-id"])
def test_retired_history_arguments_do_not_leak_private_values(capsys, retired_option):
    with pytest.raises(SystemExit) as error:
        main([*_args("private-app", "private-report"), retired_option, "private-history"])
    assert error.value.code == 2
    assert capsys.readouterr().err == "FAIL arguments\n"
