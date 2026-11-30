"""First-run recovery hints outside the configured toolchain; no installs are attempted."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize(
    ("missing", "hint"),
    [("python3", "python3 (3.11 or newer)"), ("uv", "Install uv"), ("old-python", "3.11 or newer")],
)
def test_setup_reports_unavailable_prerequisite_without_installing(tmp_path, missing, hint):
    bash = shutil.which("bash")
    dirname = shutil.which("dirname")
    assert bash is not None
    assert dirname is not None
    tools = tmp_path / "tools"
    tools.mkdir()
    script = tools / "setup-dev.sh"
    shutil.copyfile(ROOT / "tools/setup-dev.sh", script)
    for name in ("pyproject.toml", ".python-version"):
        shutil.copyfile(ROOT / name, tmp_path / name)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "dirname").symlink_to(dirname)
    if missing == "old-python":
        python = bin_dir / "python3"
        # Exercise the actual embedded bootstrapping code, simulating an old
        # version without requesting another Python installation in tests.
        python.write_text(
            f"#!{sys.executable}\n"
            "import sys\n"
            "sys.version_info = (3, 10, 0)\n"
            "exec(sys.stdin.read())\n"
        )
        python.chmod(0o755)
    elif missing != "python3":
        (bin_dir / "python3").symlink_to(sys.executable)
    if missing != "uv":
        uv = bin_dir / "uv"
        uv.write_text(f"#!{bash}\nprintf 'unexpected setup work' >&2\nexit 9\n")
        uv.chmod(0o755)
    env = {"PATH": str(bin_dir)}
    help_result = subprocess.run(
        [bash, str(script), "--help"], env=env, text=True, capture_output=True, check=False
    )
    assert help_result.returncode == 0
    assert "Usage:" in help_result.stdout

    result = subprocess.run(
        [bash, str(script)], env=env, text=True, capture_output=True, check=False
    )
    assert result.returncode == 1
    assert hint in result.stderr
    assert "docs/development.md" in result.stderr
    assert "unexpected setup work" not in result.stderr
    assert not (tmp_path / ".cache").exists()
