import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml


@pytest.mark.parametrize(
    ("created", "scheduled", "asof", "expected"),
    [
        ("2026-10-26T15:29:01+00:00", True, None, "2026-10-26"),
        ("2026-10-26T15:29:01+00:00", False, None, "2026-10-27"),
        ("", False, "2026-10-24", "2026-10-24"),
        ("", True, "2026-10-24", "2026-10-24"),
        ("2027-01-01T00:30:00+00:00", True, None, "2026-12-31"),
        ("2027-01-01T00:30:00+00:00", False, None, "2027-01-01"),
    ],
)
def test_workflow_plans_and_retries_from_the_requested_date_or_original_slot(
    tmp_path, created, scheduled, asof, expected
):
    root = Path(__file__).resolve().parents[3]
    workflow = yaml.safe_load(
        (root / ".github/workflows/cloud-economic-sources-current.yml").read_text()
    )
    steps = {step["id"]: step for step in workflow["jobs"]["plan"]["steps"] if "id" in step}
    assert steps["clock"]["if"] == "${{ inputs.asof == '' }}"
    output = tmp_path / "plan"
    # Run the actual plan step, with uv resolved to the test environment.
    plan = 'uv() { shift 2; "$NATIVE_PYTHON" "$@"; };\n' + steps["plan"]["run"]
    env = {
        **os.environ,
        "ASOF": asof or "",
        "CREATED_AT": created,
        "GITHUB_EVENT_NAME": "schedule" if scheduled else "workflow_dispatch",
        "GITHUB_OUTPUT": str(output),
        "GROUP": "fred_csv",
        "SOURCE_ID": "",
        "NATIVE_PYTHON": sys.executable,
    }
    for _ in range(2):
        subprocess.run(["bash", "-euo", "pipefail", "-c", plan], cwd=root, env=env, check=True)
    targets = [line for line in output.read_text().splitlines() if line.startswith("asof=")]
    assert targets == [f"asof={expected}"] * 2
