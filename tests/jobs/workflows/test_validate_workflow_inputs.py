from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from baibai_jobs.integration.edinet_metric_acceptance import decode_acceptance
from baibai_jobs.integration.workflow_inputs import (
    WorkflowInputError,
    daily_acceptance_date,
    daily_effective_date,
    main,
)


def _conditions(asof: str) -> str:
    return json.dumps(
        {
            "as_of": asof,
            "extractor_revision": "edinet-metrics-v99-fixture",
            "list_sha256": "a" * 64,
            "archive_sha256": "b" * 64,
            "samples": [
                {
                    "ticker": "1301",
                    "source_doc_id": "S100CASE",
                    "source_document_revision": "c" * 64,
                    "archive_sha256": "d" * 64,
                    "metric_sha256": "e" * 64,
                }
            ],
        }
    )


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


def test_acceptance_date_changes_at_jst_midnight_not_utc_midnight():
    before = datetime(2026, 12, 25, 14, 59, 59, tzinfo=UTC)
    midnight = datetime(2026, 12, 25, 15, tzinfo=UTC)
    requested = _conditions("2026-12-26")
    assert decode_acceptance(_conditions("2026-12-24"), now=before)["as_of"] == "2026-12-24"
    assert decode_acceptance(_conditions("2026-12-25"), now=before)["as_of"] == "2026-12-25"
    with pytest.raises(ValueError, match="future"):
        decode_acceptance(requested, now=before)
    assert decode_acceptance(requested, now=midnight)["as_of"] == "2026-12-26"


def test_future_acceptance_cannot_start_or_advance_a_manual_daily(capsys):
    future = "2099-01-01"
    raw = _conditions(future)
    assert main(["daily", "--edinet-metrics-acceptance", raw]) == 2
    result = capsys.readouterr()
    assert result.out == ""
    assert "EDINET metric acceptance input is invalid" in result.err
    assert raw not in result.err
    pulled = '{"model_as_of":"2026-12-26"}'
    with pytest.raises(WorkflowInputError, match="future"):
        daily_effective_date(future, future, pulled)
    assert daily_effective_date("2026-12-25", "", pulled) == "2026-12-26"


@pytest.mark.parametrize("removed", ["--asof", "--preserve-existing-generations"])
def test_daily_rejects_removed_arguments(removed: str):
    with pytest.raises(SystemExit) as error:
        main(["daily", removed, "2026-08-01"])
    assert error.value.code == 2


@pytest.mark.parametrize(
    ("different", "error"),
    [(None, False), ("release", True), ("sha", True), ("date", True), ("no-manual", True)],
)
def test_temporary_cutover_requires_exact_verified_incumbent_and_manual_date(different, error):
    manual = "" if different == "no-manual" else "2026-10-25"
    pair = {
        "model_as_of": "2026-10-26" if different == "date" else "2026-10-25",
        "release_id": "other" if different == "release" else "v60",
        "release_manifest_sha256": "b" * 64 if different == "sha" else "a" * 64,
    }
    if error:
        with pytest.raises(WorkflowInputError, match="cutover incumbent"):
            daily_effective_date(
                "2026-10-25", manual, json.dumps(pair), required_incumbent=("v60", "a" * 64)
            )
    else:
        assert (
            daily_effective_date(
                "2026-10-25", manual, json.dumps(pair), required_incumbent=("v60", "a" * 64)
            )
            == "2026-10-25"
        )
