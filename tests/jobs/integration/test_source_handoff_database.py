import json
import subprocess
import sys

import pytest
from tests.helpers.jpx_earnings import STAMP, earnings

from baibai_jobs.integration.jpx_handoff import export_handoff, import_handoff, replay_jpx_handoff


@pytest.mark.parametrize("source", ["unknown", "jquants-typo", "edinet-typo", "article-unknown"])
def test_unknown_source_is_rejected_before_opening_a_packet(source, tmp_path):
    with pytest.raises(ValueError, match="unsupported"):
        replay_jpx_handoff(source, tmp_path / "market.sqlite", tmp_path)
    assert not list(tmp_path.iterdir())


def test_replay_fixed_jpx_packet_matches_direct_original_import(tmp_path):
    source = tmp_path / "source.sqlite"
    bundle_id = earnings(source, STAMP, "2026-10-20", "130A")
    receipt = tmp_path / "receipts.sqlite"
    selected = export_handoff(source, receipt, since=STAMP, collection="earnings_calendar")
    assert selected == (bundle_id,)
    report = tmp_path / "result.json"
    report.write_text(json.dumps({"source": "jpx-earnings", "bundle_ids": list(selected)}))
    before = (receipt.read_bytes(), report.read_bytes())
    direct = tmp_path / "direct.sqlite"
    replayed = tmp_path / "replayed.sqlite"
    expected = import_handoff(receipt, direct, selected, collection="earnings_calendar")
    assert replay_jpx_handoff("jpx-earnings", replayed, tmp_path) == expected
    assert expected.complete
    assert replayed.read_bytes() == direct.read_bytes()
    assert (receipt.read_bytes(), report.read_bytes()) == before


@pytest.mark.parametrize(
    ("module", "forbidden"),
    [
        (
            "baibai_jobs.integration.sources",
            (
                "baibai_jobs.integration.source_handoff",
                "baibai_jobs.integration.market_l1_cycle",
                "baibai_jobs.acquisition.external_assessments.collection",
                "baibai_jobs.publication.machine_pull",
                "baibai_jobs.publication.snapshot_write_cli",
                "baibai_jobs.publication._snapshot_target",
            ),
        ),
        (
            "baibai_jobs.integration.models",
            (
                "baibai_jobs.publication.snapshot_write_cli",
                "baibai_jobs.publication._snapshot_target",
            ),
        ),
        (
            "baibai_jobs.integration.external_assessment_ready",
            ("baibai_jobs.acquisition.external_assessments.collection",),
        ),
    ],
)
def test_fixed_integration_readers_do_not_import_live_collection_or_publication_cli(
    module, forbidden
):
    code = f"import {module}, sys; assert not set({forbidden!r}) & sys.modules.keys()"
    subprocess.run([sys.executable, "-c", code], check=True)
