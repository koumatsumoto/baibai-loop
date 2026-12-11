"""An eligible listing and calendar can identify the case without inventing a price."""

import pytest
from tests.helpers.us_research_admission import run_with_synthetic_current as main
from tests.tools.test_us_research_report import (
    _draft,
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
    assert main(["render", saved]) == 0
    assert "上場取引所の無調整終値: 未確認。" in capsys.readouterr().out
