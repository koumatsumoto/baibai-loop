"""Identity of the installed code which can change the current Machine pair."""

from __future__ import annotations

import hashlib
import importlib.metadata
import platform
import sqlite3
import subprocess  # nosec B404
import sys
from pathlib import Path

from baibai_engine.primitives.json import canonical_json
from baibai_engine.storage.snapshots.identity import source_repo_root

# Keep shared modules, source bindings, schemas and scripts in scope without
# maintaining a fragile import graph. The full Git SHA remains in Lake manifests.
# CI forbids generation imports of the excluded independent publishers.
_INDEPENDENT = {
    "jobs/src/baibai_jobs/publication/opportunities.py",
    "jobs/src/baibai_jobs/publication/funds.py",
    "engine/src/baibai_engine/opportunities/funds.py",
    "jobs/scripts/verify-opportunity-release.mjs",
    ".github/workflows/cloud-opportunities.yml",
    "engine/src/baibai_engine/cli/strategy.py",
    "jobs/src/baibai_jobs/publication/strategy.py",
    "jobs/src/baibai_jobs/publication/world.py",
}
_INDEPENDENT_PREFIXES = (
    "engine/src/baibai_engine/strategy_lab/",
    "engine/src/baibai_engine/world_economy/",
)
_ROOT_FILES = {"pyproject.toml", "uv.lock", ".python-version", ".node-version", ".gitattributes"}


def _owns(path: str) -> bool:
    if (
        path in _INDEPENDENT
        or path.startswith(_INDEPENDENT_PREFIXES)
        or path.endswith((".md", ".test.mjs"))
    ):
        return False
    if path == "jobs/scripts/test-z1-l1-store.sh":
        return False
    return path in _ROOT_FILES or path.startswith(
        ("engine/", "jobs/", "tools/", ".github/actions/", ".github/workflows/cloud-")
    )


def producer_recipe_sha256(repo: Path | None = None) -> str:
    """Hash relevant paths and content, not the commit or history.

    Publication separately verifies that its source checkout is clean and records
    the actual Git commit. Hash the installed checkout bytes and runtime here;
    do not compare ancestors or infer equivalence from updated timestamps.
    """
    root = repo if repo is not None else source_repo_root()
    tracked = subprocess.run(
        ("git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"),
        check=True,
        capture_output=True,
        cwd=root,
    ).stdout  # nosec B603
    paths = sorted({path.decode("utf-8") for path in tracked.split(b"\0") if path})
    files = {
        path: hashlib.sha256((root / path).read_bytes()).hexdigest()
        for path in paths
        if _owns(path)
    }
    return hashlib.sha256(
        canonical_json(
            {
                "scope": "market-runs-v1",
                "files": files,
                "python": sys.version,
                "platform": (sys.platform, platform.machine()),
                "sqlite": sqlite3.sqlite_version,
                "dependencies": sorted(
                    (item.metadata["Name"], item.version)
                    for item in importlib.metadata.distributions()
                ),
            }
        ).encode()
    ).hexdigest()
