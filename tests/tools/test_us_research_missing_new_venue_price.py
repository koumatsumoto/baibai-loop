"""An eligible listing and calendar can identify the case without inventing a price."""

import pytest
from tests.helpers.us_research_admission import run_with_synthetic_current as main
from tests.tools.test_us_research_report import (
    _draft,
    _opinion_basis,
    _prepare,
    _write,
)

from baibai_engine.data_collection.providers.alpaca_calendar import CALENDAR_URL


@pytest.mark.parametrize("venue", ["XASE", "ARCX", "BATS", "TXSE"])
def test_price_incomplete_new_venue_is_private_research_only(tmp_path, capsys, venue):
    draft = _draft()
    draft.update(
        venue=venue,
        calendar_source_url=CALENDAR_URL,
        official_close=None,
        comparison=None,
        unresolved=["確定立会の無調整SIP日足をまだ確認できない。"],
    )
    prior_iex = draft.pop("iex_band")
    unsupported = _write(tmp_path / "iex-only.json", {**draft, "iex_band": prior_iex})
    assert main(["draft-digest", unsupported]) == 2
    assert capsys.readouterr().err == "FAIL draft\n"
    unsupported = _write(
        tmp_path / "wrong-calendar.json",
        {**draft, "calendar_source_url": "https://www.nyse.com/synthetic"},
    )
    assert main(["draft-digest", unsupported]) == 2
    assert capsys.readouterr().err == "FAIL draft\n"

    original, report_review = _prepare(tmp_path, capsys, draft)
    saved = str(tmp_path / "report.json")
    assert (
        main(
            [
                "save",
                original,
                _write(tmp_path / "report-review.json", report_review),
                "--output",
                saved,
            ]
        )
        == 0
    )
    decision = {
        "proposal_id": "us-proposal-synthetic-missing-price",
        "author_identity": "synthetic decision owner",
        "prepared_at": "2026-11-28T17:00:00Z",
        "action": "defer",
        "reason": "確定立会の価格を確認できない。",
        "revisit_when": "無調整SIPの受領原本を確認した時点。",
    }
    for action, kind in (("hold", "thesis_intact"), ("sell", "thesis_invalidated")):
        basis = _opinion_basis(saved, kind)
        basis["position"]["confirmed_at"] = "2026-11-28T16:15:00Z"
        active = _write(
            tmp_path / "not-defer.json", {**decision, "action": action, "action_basis": basis}
        )
        assert main(["proposal-digest", saved, active]) == 2
        assert capsys.readouterr().err == "FAIL US proposal draft\n"

    decision_file = _write(tmp_path / "decision.json", decision)
    assert main(["proposal-digest", saved, decision_file]) == 2
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("", "FAIL US proposal price unverified\n")
    assert main(["render", saved]) == 0
    assert "上場取引所の無調整終値: 未確認。" in capsys.readouterr().out
