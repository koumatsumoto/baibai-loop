import json
import stat
from datetime import datetime, timedelta

import pytest
from tests.jobs.integration.test_us_history_full import _FIRST, _LATER, _ROSTER, _SECOND, _YEAR
from tests.jobs.integration.test_us_history_projection import sealed as sealed
from tools.experiments import us_research_report as cli

from baibai_jobs.integration.us_history_scope import _FIRST_CAMPAIGN_ROSTER


@pytest.fixture
def mirror(tmp_path, sealed, monkeypatch):
    store, period = sealed
    root = tmp_path / "mirror"
    for key, value in store.values.items():
        path = root / key
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(value.body)

    def fail_r2(*_args, **_kwargs):
        pytest.fail("local retained history attempted R2")

    monkeypatch.setattr(cli, "Boto3R2Store", fail_r2)
    return root, period


def _args(mirror, output, *, ticker="DIRECT", **changes):
    root, period = mirror
    mic, _, asset = next(row for row in period.plan.roster.targets if row[1] == ticker)
    values = {
        "--sip-mirror": str(root),
        "--year": str(_YEAR),
        "--manifest-sha256": period.manifest_sha256,
        "--venue": mic,
        "--ticker": ticker,
        "--instrument-id": f"us:alpaca:{asset}",
        "--from": "2025-01-01",
        "--to": "2025-06-30",
        "--cutoff": _LATER.isoformat(),
        "--output": str(output),
        **changes,
    }
    return ["retained-history", *(arg for pair in values.items() for arg in pair)]


@pytest.mark.parametrize("legacy", [False, True], ids=["period-roster", "sealed-shared-roster"])
def test_research_reads_only_the_selected_shard_and_retains_source_rows(
    mirror, tmp_path, capsys, legacy
):
    root, period = mirror
    # The other half may remain unmirrored: it is not a descendant of this query.
    (root / _SECOND).unlink()
    if legacy:
        shared = root / _FIRST_CAMPAIGN_ROSTER
        (root / _ROSTER).rename(shared)
    output = tmp_path / "history.json"
    assert cli.main(_args(mirror, output), now=_LATER) == 0
    result = json.loads(output.read_bytes())
    assert result["source"]["manifest_sha256"] == period.manifest_sha256
    assert result["source"]["roster_sha256"] == period.plan.roster.digest
    assert result["source"]["calendar_sha256"] == period.calendar_sha256
    assert [shard["key"] for shard in result["source"]["shards"]] == [_FIRST]
    assert result["coverage"] == {"expected": 6, "priced": 1, "zero_volume": 0, "missing": 5}
    assert result["observations"][0]["status"] == "priced"
    assert result["observations"][0]["close_usd"] == "101.5625"
    assert result["observations"][0]["session"] == "2025-01-02"
    wire = json.loads((root / _FIRST).read_bytes())
    source = result["observations"][0]["sources"][0]
    assert source["body_sha256"] == wire["pages"][0][2]
    assert datetime.fromisoformat(source["received_at"]) == datetime.fromisoformat(
        wire["pages"][0][1]
    )
    assert source["json_pointer"] == "/bars/DIRECT/0"
    assert result["observations"][1:] == [
        {"session": session.trading_date.isoformat(), "status": "missing"}
        for session in period.plan.sessions[1:6]
    ]
    assert result["selection"]["historical_identity_verified"] is False
    assert result["selection"]["adjustment_as_of"] is None
    assert result["selection"]["adjustment"] == "split"
    assert stat.S_IMODE(output.stat().st_mode) == 0o600
    assert tuple(capsys.readouterr()) == ("", "")
    assert cli.main(_args(mirror, output), now=_LATER) == 2
    assert json.loads(output.read_bytes()) == result


def test_zero_volume_is_retained_but_not_a_traded_price(mirror, tmp_path):
    output = tmp_path / "zero.json"
    assert cli.main(_args(mirror, output, ticker="PAPER"), now=_LATER) == 0
    result = json.loads(output.read_bytes())
    assert result["coverage"] == {"expected": 6, "priced": 0, "zero_volume": 1, "missing": 5}
    row = result["observations"][0]
    assert row["status"] == "zero_volume"
    assert row["close_usd"] == "101"
    assert row["volume_shares"] == "0"
    assert row["trade_count"] == 0


@pytest.mark.parametrize("failure", ["manifest", "identity", "cutoff", "body", "required-shard"])
def test_research_does_not_invent_or_substitute_an_unproved_history(
    mirror, tmp_path, capsys, failure
):
    root, _ = mirror
    output = tmp_path / "history.json"
    options = {}
    if failure == "manifest":
        options["--manifest-sha256"] = "f" * 64
    elif failure == "identity":
        options["--instrument-id"] = "us:alpaca:00000000-0000-0000-0000-000000000000"
    elif failure == "cutoff":
        wire = json.loads((root / _FIRST).read_bytes())
        before_page = datetime.fromisoformat(wire["pages"][0][1]) - timedelta(microseconds=1)
        options["--cutoff"] = before_page.isoformat()
    elif failure == "body":
        path = root / _FIRST
        path.write_bytes(b"x" * path.stat().st_size)
    else:
        (root / _FIRST).unlink()
    assert cli.main(_args(mirror, output, **options), now=_LATER) == 2
    assert not output.exists()
    assert tuple(capsys.readouterr()) == ("", "FAIL retained SIP history\n")
