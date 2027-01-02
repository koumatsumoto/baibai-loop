"""The recipe measures the actual owned source tree and runtime, not Git history."""

import sqlite3
import subprocess
from pathlib import Path

import pytest

from baibai_jobs.integration.producer_recipe import producer_recipe_sha256


def _write(repo: Path, path: str, content: str = "initial") -> None:
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ("git", *args), cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit(repo: Path) -> str:
    _git(repo, "add", ".")
    _git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "test")
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path):
    _git(tmp_path, "init")
    _write(tmp_path, "engine/src/baibai_engine/machine_analysis/model.py")
    _write(tmp_path, "jobs/src/baibai_jobs/integration/models.py")
    _write(tmp_path, "uv.lock")
    _commit(tmp_path)
    return tmp_path


def test_independent_publication_web_and_documents_can_change_git_without_recipe(repo):
    previous = _git(repo, "rev-parse", "HEAD")
    before = producer_recipe_sha256(repo)
    # Independent publication and presentation changes must not regenerate Machine.
    for path in (
        "docs/reference/stock-assessment.md",
        "jobs/OPERATIONS.md",
        "jobs/src/baibai_jobs/publication/opportunities.py",
        "jobs/src/baibai_jobs/publication/funds.py",
        "engine/src/baibai_engine/opportunities/funds.py",
        "jobs/src/baibai_jobs/publication/strategy.py",
        "jobs/src/baibai_jobs/publication/world.py",
        "engine/src/baibai_engine/strategy_lab/definition.py",
        "engine/src/baibai_engine/strategy_lab/comparison.py",
        "engine/src/baibai_engine/strategy_lab/source.py",
        "engine/src/baibai_engine/strategy_lab/artifact.py",
        "engine/src/baibai_engine/world_economy/projection.py",
        "engine/src/baibai_engine/cli/strategy.py",
        "tests/jobs/publication/test_opportunities.py",
        "web/frontend/src/components/OpportunityModelChart.tsx",
        "web/frontend/tests/opportunity-model-chart.test.ts",
        ".github/workflows/cloud-opportunities.yml",
        ".github/workflows/web.yml",
    ):
        _write(repo, path)
    assert _commit(repo) != previous
    assert producer_recipe_sha256(repo) == before


@pytest.mark.parametrize(
    "path",
    [
        "engine/src/baibai_engine/primitives/stocks.py",
        "engine/src/baibai_engine/storage/schema.sql",
        "engine/src/baibai_engine/data_collection/catalog.yaml",
        "engine/src/baibai_engine/data_collection/providers/world_macro.py",
        "engine/src/baibai_engine/machine_analysis/observations/world_economy/macro.py",
        "engine/src/baibai_engine/machine_analysis/models/market_context/us_industry.py",
        "jobs/src/baibai_jobs/integration/models.py",
        "engine/src/baibai_engine/cli/app.py",
        "jobs/src/baibai_jobs/cli.py",
        "engine/src/baibai_engine/strategy_lab_compat.py",
        "engine/src/baibai_engine/machine_analysis/observations/disclosures/listed_successor.py",
        "engine/src/baibai_engine/machine_analysis/generation/inputs.py",
        "engine/src/baibai_engine/machine_analysis/screening/discovery_contract.py",
        "jobs/src/baibai_jobs/integration/jpx_handoff.py",
        "jobs/src/baibai_jobs/publication/snapshot_publication.py",
        "jobs/scripts/r2_transfer.sh",
        ".github/workflows/cloud-daily-batch-current.yml",
        ".github/actions/new/action.yml",
        "tools/experiments/z1-private-credit/acquire.mjs",
        "pyproject.toml",
        "uv.lock",
        ".python-version",
    ],
)
def test_owned_dependency_addition_or_change_invalidates_recipe(repo, path):
    before = producer_recipe_sha256(repo)
    _write(repo, path, "new code or configuration")
    _commit(repo)
    assert producer_recipe_sha256(repo) != before


def test_owned_runtime_and_file_removal_invalidate_recipe(repo, monkeypatch):
    before = producer_recipe_sha256(repo)
    with monkeypatch.context() as changed:
        changed.setattr(sqlite3, "sqlite_version", "different runtime")
        assert producer_recipe_sha256(repo) != before
    _git(repo, "rm", "engine/src/baibai_engine/machine_analysis/model.py")
    _commit(repo)
    assert producer_recipe_sha256(repo) != before
