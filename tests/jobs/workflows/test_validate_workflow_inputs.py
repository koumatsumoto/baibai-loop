from __future__ import annotations

import pytest

from baibai_jobs.integration.workflow_inputs import daily_acceptance_date, main


def test_normal_daily_dispatch_does_not_override_the_run_clock(capsys):
    assert daily_acceptance_date("") == ""
    assert main(["daily"]) == 0
    assert capsys.readouterr().out == "\n"


def test_cli_rejects_invalid_acceptance_without_echoing_input(capsys):
    malformed = '{"as_of":"2026-08-01\\ninjected"}'
    assert main(["daily", "--edinet-metrics-acceptance", malformed]) == 2
    result = capsys.readouterr()
    assert result.out == ""
    assert "EDINET metric acceptance input is invalid" in result.err
    assert malformed not in result.err


@pytest.mark.parametrize("removed", ["--asof", "--preserve-existing-generations"])
def test_daily_rejects_removed_arguments(removed: str):
    with pytest.raises(SystemExit) as error:
        main(["daily", removed, "2026-08-01"])
    assert error.value.code == 2
