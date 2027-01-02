from __future__ import annotations

import base64
import hashlib
import json
import sqlite3
import subprocess
from contextlib import closing
from datetime import datetime
from pathlib import Path

import pytest
from tests.helpers.r2_transfer import (
    REPO_ROOT,
    TRANSFER_SCRIPT,
    _environment,
    _fake_aws,
    _fake_repo,
)

_SERVING_VIEW_NAME = "portfolio-dashboard"


def test_transfer_rejects_a_split_layout_before_loading_credentials(tmp_path: Path) -> None:
    root = _fake_repo(tmp_path)
    bin_dir, log = _fake_aws(tmp_path)
    environment = _environment(bin_dir, log)
    environment["LAYOUT_FAKE_EXIT"] = "2"
    for name in ("R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY"):
        environment.pop(name)

    completed = subprocess.run(
        [root / "jobs/scripts/r2_transfer.sh", "pull-machine"],
        cwd=tmp_path,
        env=environment,
        check=False,
        capture_output=True,
        text=True,
    )

    assert completed.returncode == 2
    assert _transfer_commands(log) == []


def _transfer_commands(log: Path) -> list[str]:
    return log.read_text(encoding="utf-8").splitlines() if log.exists() else []


def test_sqlite_helpers_run_from_the_repository_when_called_elsewhere(tmp_path: Path) -> None:
    bin_dir, log = _fake_aws(tmp_path)
    root = _fake_repo(tmp_path)
    environment = _environment(bin_dir, log)
    environment["UV_EXPECTED_CWD"] = str(root)

    completed = subprocess.run(
        [root / "jobs/scripts/r2_transfer.sh", "pull-indicators"],
        cwd=tmp_path,
        env=environment,
        check=False,
        capture_output=True,
        text=True,
    )

    assert completed.returncode == 0, completed.stderr


def test_pull_app_refuses_to_overwrite_a_local_application_store(tmp_path: Path) -> None:
    # R2 is authoritative, but the local working copy may contain unpublished
    # judgments. Pull must not overwrite those changes merely because a remote
    # copy exists; they cannot be regenerated from market sources.
    bin_dir, log = _fake_aws(tmp_path)
    root = _fake_repo(tmp_path)
    app_store = root / "stores/application/baibai.sqlite"
    app_store.parent.mkdir(parents=True)
    app_store.write_bytes(b"local")
    env = _environment(bin_dir, log)
    generation = Path(env["R2_GENERATION_DIR"]) / "baibai.sqlite.etag"
    generation.write_text('"local-origin"\n')

    completed = subprocess.run(
        [root / "jobs/scripts/r2_transfer.sh", "pull-app"],
        cwd=root,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )

    assert completed.returncode == 2
    assert "refusing application store download overwrite" in completed.stderr
    assert app_store.read_bytes() == b"local"
    assert generation.read_text() == '"local-origin"\n'
    assert not log.exists()


def test_only_the_application_pull_names_the_application_store() -> None:
    """No other pull command may reach `baibai.sqlite`.

    The guard inside `pull_app` is the second line of defence; the first is that no
    bulk command lists the application store at all. Asserting the dispatch source
    keeps that structural, because actually running a pull here would write to the
    operational store paths (the script resolves them from its own location).
    """
    script = TRANSFER_SCRIPT.read_text(encoding="utf-8")
    dispatch = script[script.index('case "${1:-}" in') :]
    pulls = {
        line.split(")")[0].strip()
        for line in dispatch.splitlines()
        if line.strip().startswith("pull-") and line.strip().endswith(")")
    }
    naming_app = {
        command
        for command in pulls
        if "baibai.sqlite" in dispatch.split(f"  {command})")[1].split(";;")[0]
        or command == "pull-app"
    }

    assert pulls == {
        "pull-app",
        "pull-indicators",
        "pull-machine",
        "pull-portfolio-market",
    }
    assert naming_app == {"pull-app"}


def _push_app(tmp_path: Path) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    bin_dir, log = _fake_aws(tmp_path)
    env = _environment(bin_dir, log)
    (Path(env["R2_GENERATION_DIR"]) / "baibai.sqlite.etag").write_text(
        '"etag-stable"\n', encoding="utf-8"
    )
    completed = subprocess.run(
        [TRANSFER_SCRIPT, "push-app", "--expect-bucket", "baibai-stores"],
        cwd=REPO_ROOT,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )
    return completed, _transfer_commands(log)


@pytest.mark.parametrize("failure", ["unknown", "empty", "changed", "put-race"])
def test_application_push_refuses_unknown_or_changed_generation(
    tmp_path: Path, failure: str
) -> None:
    bin_dir, log = _fake_aws(tmp_path)
    env = _environment(bin_dir, log)
    if failure != "unknown":
        (Path(env["R2_GENERATION_DIR"]) / "baibai.sqlite.etag").write_text(
            '"etag-stable"\n', encoding="utf-8"
        )
    if failure == "empty":
        (Path(env["R2_GENERATION_DIR"]) / "baibai.sqlite.etag").write_text("")
    if failure == "changed":
        env["AWS_FAKE_ETAG_OVERRIDE"] = '"newer-cloud-generation"'
    if failure == "put-race":
        env["AWS_FAKE_REJECT_CONDITIONAL_PUT"] = "1"
    result = subprocess.run(
        [TRANSFER_SCRIPT, "push-app", "--expect-bucket", "baibai-stores"],
        cwd=REPO_ROOT,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    commands = _transfer_commands(log)
    assert not any(command.startswith("s3 cp ") for command in commands)
    assert not any("delete-object" in command for command in commands)
    assert not (Path(env["AWS_FAKE_STATE"]) / "generation-baibai.sqlite").exists()
    if failure == "put-race":
        assert "PreconditionFailed" in result.stderr
        assert any('--if-match "etag-stable"' in command for command in commands)
    else:
        assert not any("put-object" in command or "copy-object" in command for command in commands)


def test_application_push_records_its_own_put_generation(tmp_path: Path) -> None:
    result, commands = _push_app(tmp_path)
    assert result.returncode == 0, result.stderr
    assert [command.split()[:2] for command in commands] == [
        ["s3api", "head-object"],
        ["s3api", "put-object"],
    ]
    stored = tmp_path / "aws-state"
    assert (stored / "ledger-checked-body").read_bytes() == (
        stored / "put-baibai.sqlite"
    ).read_bytes()
    head, put = commands
    assert "--key baibai.sqlite " in head
    assert "--key baibai.sqlite " in put
    assert '--if-match "etag-stable"' in put
    assert "--metadata " not in put
    assert "--content-md5 " not in put
    assert "--content-type " not in put
    assert (tmp_path / "r2-generations/baibai.sqlite.etag").read_text() == '"etag-put-1"\n'


def test_application_can_publish_again_using_its_put_response(tmp_path: Path) -> None:
    bin_dir, log = _fake_aws(tmp_path)
    env = _environment(bin_dir, log)
    generation = Path(env["R2_GENERATION_DIR"]) / "baibai.sqlite.etag"
    generation.write_text('"etag-stable"\n')
    for expected in ('"etag-put-1"', '"etag-put-2"'):
        result = subprocess.run(
            [TRANSFER_SCRIPT, "push-app", "--expect-bucket", "baibai-stores"],
            cwd=REPO_ROOT,
            env=env,
            check=False,
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stderr
        assert generation.read_text().strip() == expected
    puts = [line for line in _transfer_commands(log) if line.startswith("s3api put-object ")]
    assert '--if-match "etag-put-1"' in puts[1]


@pytest.mark.parametrize("ack", ["", "null", '"broken'])
def test_application_put_without_usable_etag_removes_stale_marker(tmp_path: Path, ack: str) -> None:
    bin_dir, log = _fake_aws(tmp_path)
    env = _environment(bin_dir, log)
    if ack:
        env["AWS_FAKE_PUT_ETAG_OVERRIDE"] = ack
    else:
        env["AWS_FAKE_MISSING_PUT_ETAG"] = "1"
    generation = Path(env["R2_GENERATION_DIR"]) / "baibai.sqlite.etag"
    generation.write_text('"etag-stable"\n')
    result = subprocess.run(
        [TRANSFER_SCRIPT, "push-app", "--expect-bucket", "baibai-stores"],
        cwd=REPO_ROOT,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "store PUT returned no usable ETag: baibai.sqlite" in result.stderr
    assert not generation.exists()
    assert (Path(env["AWS_FAKE_STATE"]) / "generation-baibai.sqlite").exists()


_INDICATOR_GET = "s3api get-object --bucket baibai-stores --key indicators.sqlite "


def _indicator_fixture(path: Path, value: str) -> bytes:
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("CREATE TABLE sample (value TEXT NOT NULL)")
        connection.execute("INSERT INTO sample VALUES (?)", (value,))
    return path.read_bytes()


def _indicator_copy_fixture(tmp_path, root, env):
    remote = Path(env["AWS_FAKE_STATE"]) / "put-indicators.sqlite"
    canonical = _indicator_fixture(remote, "a")
    copy = tmp_path / "pinned.sqlite"
    copy.write_bytes(canonical)
    local = root / "stores/market_context/indicators.sqlite"
    local.parent.mkdir(parents=True)
    _indicator_fixture(local, "c")
    env["AWS_FAKE_INDICATOR_MD5_ETAG"] = "1"
    etag = '"' + hashlib.md5(canonical, usedforsecurity=False).hexdigest() + '"'
    return copy, etag, hashlib.sha256(canonical).hexdigest()


@pytest.mark.parametrize(
    "mismatch", [None, "missing", "short", "md5", "sha256", "stale", "opaque", "head_size"]
)
def test_indicator_push_reuses_only_an_exact_pinned_copy(tmp_path, mismatch):
    root = _fake_repo(tmp_path)
    bin_dir, log = _fake_aws(tmp_path)
    env = _environment(bin_dir, log)
    copy, current_etag, prior_sha256 = _indicator_copy_fixture(tmp_path, root, env)
    prior_etag = current_etag
    if mismatch == "missing":
        copy.unlink()
    elif mismatch == "short":
        copy.write_bytes(copy.read_bytes()[:-1])
    elif mismatch == "md5":
        # The size and actual prior receipt still match; only the supplied copy changed.
        body = copy.read_bytes()
        copy.write_bytes(bytes([body[0] ^ 1]) + body[1:])
    elif mismatch == "sha256":
        prior_sha256 = "0" * 64
    elif mismatch == "stale":
        prior_etag = '"' + "0" * 32 + '"'
    elif mismatch == "opaque":
        env.pop("AWS_FAKE_INDICATOR_MD5_ETAG")
        prior_etag = current_etag = '"etag-stable"'
    elif mismatch == "head_size":
        env["AWS_FAKE_INDICATOR_HEAD_LENGTH"] = str(copy.stat().st_size + 1)
    previous_copy = copy.read_bytes() if copy.exists() else None
    result = subprocess.run(
        [
            root / "jobs/scripts/r2_transfer.sh",
            "push-indicators",
            "--recheck-source",
            "fred-payems",
            "--canonical-copy",
            copy,
            prior_etag,
            prior_sha256,
        ],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    commands = _transfer_commands(log)
    downloads = [c for c in commands if c.startswith(_INDICATOR_GET)]
    merges = [c for c in commands if c.startswith("merge ")]
    assert len(downloads) == int(mismatch is not None)
    if mismatch is None:
        assert "reused verified copy" in result.stdout
    else:
        assert f"--if-match {current_etag}" in downloads[0]
        assert "copy not verified" in result.stdout
    assert len(merges) == 1
    assert "--recheck-source fred-payems" in merges[0]
    assert "--canonical-copy" not in merges[0]
    assert str(copy) not in merges[0]
    assert len(_remote_writes(log)) == 1
    assert f"--if-match {current_etag}" in _remote_writes(log)[0]
    assert (copy.read_bytes() if copy.exists() else None) == previous_copy
    assert not list(root.glob(".r2-transfer.*"))


@pytest.mark.parametrize("failure", ["head", "invalid_head", "lease", "changed", "sqlite", "put"])
def test_pinned_indicator_copy_preserves_existing_failure_boundaries(tmp_path, failure):
    root = _fake_repo(tmp_path)
    bin_dir, log = _fake_aws(tmp_path)
    env = _environment(bin_dir, log)
    copy, prior_etag, prior_sha256 = _indicator_copy_fixture(tmp_path, root, env)
    canonical = copy.read_bytes()
    if failure == "head":
        env["AWS_FAKE_FAIL_HEAD_KEY"] = "indicators.sqlite"
    elif failure == "invalid_head":
        env["AWS_FAKE_INDICATOR_HEAD_LENGTH"] = "invalid"
    elif failure == "lease":
        env["LEASE_FAKE_RELEASE_ON"] = "--query [ETag, ContentLength]"
    elif failure == "changed":
        env["AWS_FAKE_CHANGED_KEY"] = "indicators.sqlite"
    elif failure == "sqlite":
        uv = bin_dir / "uv"
        uv.write_text(
            uv.read_text().replace(
                "#!/usr/bin/env bash\n",
                "#!/usr/bin/env bash\n"
                'if [[ "$*" == *"storage.sqlite.snapshot check"* ]]; then exit 1; fi\n',
                1,
            )
        )
    else:
        env["AWS_FAKE_PUT_UNCONFIRMED"] = "1"
    result = subprocess.run(
        [
            root / "jobs/scripts/r2_transfer.sh",
            "push-indicators",
            "--canonical-copy",
            copy,
            prior_etag,
            prior_sha256,
        ],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    commands = _transfer_commands(log)
    assert not any(c.startswith(_INDICATOR_GET) for c in commands)
    assert any(c.startswith("merge ") for c in commands) == (failure in {"lease", "changed", "put"})
    assert len(_remote_writes(log)) == int(failure == "put")
    assert "store push: " not in result.stdout
    assert "synthetic-private-value" not in result.stderr
    assert copy.read_bytes() == canonical
    assert not list(root.glob(".r2-transfer.*"))


@pytest.mark.parametrize("alias", ["same", "hardlink"])
def test_indicator_canonical_copy_must_not_alias_the_local_target(tmp_path, alias):
    root = _fake_repo(tmp_path)
    bin_dir, log = _fake_aws(tmp_path)
    env = _environment(bin_dir, log)
    _, prior_etag, prior_sha256 = _indicator_copy_fixture(tmp_path, root, env)
    target = root / "stores/market_context/indicators.sqlite"
    copy = target
    original = target.read_bytes()
    if alias == "hardlink":
        copy = tmp_path / "alias.sqlite"
        copy.hardlink_to(target)
    result = subprocess.run(
        [
            root / "jobs/scripts/r2_transfer.sh",
            "push-indicators",
            "--canonical-copy",
            copy,
            prior_etag,
            prior_sha256,
        ],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 2
    assert "canonical copy must be separate" in result.stderr
    assert _transfer_commands(log) == []
    assert target.read_bytes() == copy.read_bytes() == original


@pytest.mark.parametrize("operation", ["pull-indicators", "push-indicators"])
@pytest.mark.parametrize("failure", ["aba", "wrong_etag", "wrong_length"])
def test_indicator_download_refuses_unproven_body(tmp_path, operation, failure):
    root = _fake_repo(tmp_path)
    bin_dir, log = _fake_aws(tmp_path)
    env = _environment(bin_dir, log)
    state = Path(env["AWS_FAKE_STATE"])
    canonical = _indicator_fixture(state / "put-indicators.sqlite", "a")
    local_path = root / "stores/market_context/indicators.sqlite"
    local_path.parent.mkdir(parents=True)
    local = _indicator_fixture(local_path, "c")
    if failure == "aba":
        transient = _indicator_fixture(state / "transient-indicators.sqlite", "b")
        assert transient != canonical
        assert len(transient) == len(canonical)
    else:
        etag = '"etag-other"' if failure == "wrong_etag" else '"etag-stable"'
        length = len(canonical) + (failure == "wrong_length")
        (state / "get-metadata-indicators.sqlite").write_text(f"{etag}\t{length}\n")

    completed = subprocess.run(
        [root / "jobs/scripts/r2_transfer.sh", operation],
        cwd=root,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )

    assert completed.returncode != 0
    commands = _transfer_commands(log)
    downloads = [command for command in commands if command.startswith(_INDICATOR_GET)]
    assert len(downloads) == 1
    if operation == "push-indicators":
        assert '--if-match "etag-stable"' in downloads[0]
    else:
        assert "--if-match" not in downloads[0]
        # Bad lengths fail on receipt; a different returned generation fails before installation.
        heads = [c for c in commands if c.startswith("s3api head-object ")]
        assert len(heads) == (0 if failure == "wrong_length" else 1)
    assert not any(command.startswith("merge ") for command in commands)
    assert _remote_writes(log) == []
    assert "synthetic-private-value" not in completed.stderr
    assert local_path.read_bytes() == local
    assert not list(root.glob(".r2-transfer.*"))


@pytest.mark.parametrize("operation", ["pull-indicators", "push-indicators"])
def test_failed_indicator_version_check_preserves_local_copy_without_claiming_a_conflict(
    tmp_path, operation
):
    root = _fake_repo(tmp_path)
    bin_dir, log = _fake_aws(tmp_path)
    env = _environment(bin_dir, log)
    env["AWS_FAKE_FAIL_HEAD_KEY"] = "indicators.sqlite"
    local_path = root / "stores/market_context/indicators.sqlite"
    local_path.parent.mkdir(parents=True)
    local = _indicator_fixture(local_path, "old")

    result = subprocess.run(
        [root / "jobs/scripts/r2_transfer.sh", operation],
        env=env,
        capture_output=True,
        text=True,
    )

    assert result.returncode == (1 if operation == "pull-indicators" else 254)
    assert "generation could not be checked" in result.stderr
    assert "changed on R2" not in result.stderr
    assert "synthetic-private-value" not in result.stdout + result.stderr
    assert local_path.read_bytes() == local
    expected = ["get-object", "head-object"] if operation == "pull-indicators" else ["head-object"]
    assert [c.split()[:2] for c in _transfer_commands(log)] == [["s3api", op] for op in expected]


def test_indicator_pull_installs_the_get_response_still_current_at_install(tmp_path):
    root = _fake_repo(tmp_path)
    bin_dir, log = _fake_aws(tmp_path)
    env = _environment(bin_dir, log)
    env["R2_STORES_BUCKET"] = "operator-selected-stores"
    # Indicator pushes merge a fresh remote copy; only the App needs a local origin.
    unavailable_origin_dir = tmp_path / "not-a-directory"
    unavailable_origin_dir.write_text("untouched")
    env["R2_GENERATION_DIR"] = str(unavailable_origin_dir)
    canonical = _indicator_fixture(Path(env["AWS_FAKE_STATE"]) / "put-indicators.sqlite", "a")

    completed = subprocess.run(
        [root / "jobs/scripts/r2_transfer.sh", "pull-indicators"],
        cwd=root,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )

    assert completed.returncode == 0, completed.stderr
    commands = _transfer_commands(log)
    assert [command.split()[:2] for command in commands] == [
        ["s3api", "get-object"],
        ["s3api", "head-object"],
    ]
    assert all("--bucket operator-selected-stores --key indicators.sqlite " in c for c in commands)
    assert "--if-match" not in commands[0]
    assert _remote_writes(log) == []
    assert (root / "stores/market_context/indicators.sqlite").read_bytes() == canonical
    assert unavailable_origin_dir.read_text() == "untouched"


def test_indicator_push_merges_the_cloud_store_before_uploading(tmp_path: Path) -> None:
    # Runs outside GitHub Actions on purpose: the deep history this publishes is fetched
    # locally, and the merge — not the caller's environment — is what guarantees the cloud
    # store is not rolled back.
    bin_dir, log = _fake_aws(tmp_path)
    env = _environment(bin_dir, log)
    old_backup = Path(env["AWS_FAKE_STATE"]) / "put-indicators.sqlite.bak"
    old_backup.write_bytes(b"old backup is not a publication input")

    completed = subprocess.run(
        [TRANSFER_SCRIPT, "push-indicators"],
        cwd=REPO_ROOT,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )

    assert completed.returncode == 0
    commands = _transfer_commands(log)
    downloads = [
        index for index, command in enumerate(commands) if command.startswith(_INDICATOR_GET)
    ]
    merges = [index for index, command in enumerate(commands) if command.startswith("merge ")]
    uploads = [
        index
        for index, command in enumerate(commands)
        if command.startswith("s3api put-object ") and "--key indicators.sqlite" in command
    ]
    assert len(downloads) == 1
    assert len(merges) == 1
    assert len(uploads) == 1
    assert downloads[0] < merges[0] < uploads[0]
    assert "--target" in commands[merges[0]]
    assert "--canonical" in commands[merges[0]]
    assert "--source" not in commands[merges[0]]
    assert "stores/market_context/indicators.sqlite" in commands[merges[0]]
    assert '--if-match "etag-stable"' in commands[uploads[0]]
    assert _remote_writes(log) == [commands[uploads[0]]]
    assert not any("indicators.sqlite.bak" in command for command in commands)
    assert "backup=" not in completed.stdout
    assert old_backup.read_bytes() == b"old backup is not a publication input"


@pytest.mark.parametrize("key", ["baibai.sqlite", "indicators.sqlite"])
@pytest.mark.parametrize("response", ["lost", "missing_etag"])
def test_store_put_does_not_report_success_on_unconfirmed_response(
    tmp_path: Path, key: str, response: str
) -> None:
    root = _fake_repo(tmp_path)
    bin_dir, log = _fake_aws(tmp_path)
    env = _environment(bin_dir, log)
    retry_log = tmp_path / "aws-retries.log"
    env.update(AWS_MAX_ATTEMPTS="9", AWS_FAKE_RETRY_LOG=str(retry_log))
    env["AWS_FAKE_PUT_UNCONFIRMED" if response == "lost" else "AWS_FAKE_MISSING_PUT_ETAG"] = "1"
    generation = Path(env["R2_GENERATION_DIR"]) / "baibai.sqlite.etag"
    if key == "baibai.sqlite":
        generation.write_text('"etag-stable"\n')
        options = ["push-app", "--expect-bucket", "baibai-stores"]
    else:
        options = ["push-indicators"]

    completed = subprocess.run(
        [root / "jobs/scripts/r2_transfer.sh", *options],
        cwd=root,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )

    assert completed.returncode == (255 if response == "lost" else 1)
    assert "store push:" not in completed.stdout
    assert len(_remote_writes(log)) == 1
    assert '--if-match "etag-stable"' in _remote_writes(log)[0]
    assert (Path(env["AWS_FAKE_STATE"]) / f"generation-{key}").read_text() == "x"
    expected_reads = (
        ["s3api head-object 9"]
        if key == "baibai.sqlite"
        else ["s3api head-object 9", "s3api get-object 9", "s3api head-object 9"]
    )
    assert retry_log.read_text().splitlines() == [*expected_reads, "s3api put-object 1"]
    assert "verify current R2 before retrying" in completed.stderr
    if key == "baibai.sqlite":
        if response == "lost":
            assert generation.read_text() == '"etag-stable"\n'
        else:
            assert not generation.exists()


@pytest.mark.parametrize("failure", ["lease", "generation"])
def test_indicator_push_checks_lease_and_generation_after_merging(tmp_path, failure):
    root = _fake_repo(tmp_path)
    bin_dir, log = _fake_aws(tmp_path)
    env = _environment(bin_dir, log)
    if failure == "lease":
        env["LEASE_FAKE_RELEASE_ON"] = _INDICATOR_GET
    else:
        env["AWS_FAKE_CHANGED_KEY"] = "indicators.sqlite"

    completed = subprocess.run(
        [root / "jobs/scripts/r2_transfer.sh", "push-indicators"],
        cwd=root,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )

    assert completed.returncode != 0
    if failure == "lease":
        assert "publication lease" in completed.stderr
    else:
        assert "indicators.sqlite changed on R2" in completed.stderr
    assert any(command.startswith("merge ") for command in _transfer_commands(log))
    assert _remote_writes(log) == []


def test_indicator_push_uploads_nothing_when_the_merge_refuses(tmp_path: Path) -> None:
    bin_dir, log = _fake_aws(tmp_path)
    env = _environment(bin_dir, log)
    env["MERGE_FAKE_EXIT"] = "1"

    completed = subprocess.run(
        [TRANSFER_SCRIPT, "push-indicators"],
        cwd=REPO_ROOT,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )

    assert completed.returncode != 0
    commands = _transfer_commands(log)
    assert any(command.startswith("merge ") for command in commands)
    assert not any(
        command.startswith("s3api put-object ") and "--key indicators.sqlite" in command
        for command in commands
    )


@pytest.mark.parametrize(
    "args",
    [
        (),
        ("unknown-command",),
        ("--help",),
        ("-h",),
        ("--help", "extra"),
        ("pull-app", "extra"),
        ("pull-machine", "extra"),
        ("pull-machine", "--research"),
        ("pull-machine", "--research", ""),
        ("pull-portfolio-market", "extra"),
        ("pull-indicators", "extra"),
        ("push-app",),
        ("push-app", "extra"),
        ("pull-market",),
        ("pull-runs",),
        ("hydrate-market",),
        ("hydrate-market-for-daily", "extra"),
        ("hydrate-portfolio",),
        ("seed-all",),
        ("publish-lake",),
        ("push-market",),
        ("push-runs",),
        ("push-machine",),
        ("push-machine", "--daily-notice", "notice.json"),
        ("push-machine", "--evidence-dir", "output"),
        ("restore-machine-receipt", "receipt.json", "a" * 64),
        ("push-indicators", "--recheck-source"),
        ("push-indicators", "--recheck-source", "--unknown-option"),
        ("push-indicators", "--unknown-option", "fred-payems"),
        ("push-indicators", "--canonical-copy", "copy.sqlite"),
        ("push-indicators", "--canonical-copy", "copy.sqlite", "etag", "bad-sha"),
        (
            "push-indicators",
            "--canonical-copy",
            "copy.sqlite",
            "etag",
            "0" * 64,
            "--canonical-copy",
            "other.sqlite",
            "etag",
            "0" * 64,
        ),
        ("upload-portfolio-views", ""),
        ("upload-portfolio-views", "--daily-notice"),
        ("upload-portfolio-views", "views", "extra"),
        ("upload-portfolio-views", "views", "--require-current-main"),
    ],
)
def test_transfer_usage_stops_before_helpers_or_credentials(
    tmp_path: Path, args: tuple[str, ...]
) -> None:
    root = _fake_repo(tmp_path)
    bin_dir, log = _fake_aws(tmp_path)
    env = _environment(bin_dir, log)
    for name in ("R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY"):
        env.pop(name)
    (root / ".env").write_text('printf "credentials loaded\n" >> "$AWS_LOG"\n', encoding="utf-8")
    uv = bin_dir / "uv"
    uv.write_text(
        '#!/bin/bash\nprintf "helper called\n" >> "$AWS_LOG"\nexit 11\n', encoding="utf-8"
    )

    completed = subprocess.run(
        [root / "jobs/scripts/r2_transfer.sh", *args],
        cwd=tmp_path,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )

    help_requested = args in (("-h",), ("--help",))
    assert completed.returncode == (0 if help_requested else 2)
    usage, other = (
        (completed.stdout, completed.stderr)
        if help_requested
        else (completed.stderr, completed.stdout)
    )
    assert "usage:" in usage
    assert "jobs/scripts/publish.sh --help" in usage
    assert "push-app" not in usage
    assert other == ""
    assert not log.exists()


def _remote_writes(log):
    return [
        command
        for command in _transfer_commands(log)
        if command.startswith(("s3api put-object ", "s3api copy-object "))
        or (command.startswith("s3 cp ") and command.split()[3].startswith("s3://"))
    ]


@pytest.mark.parametrize(
    "operation",
    ["push-indicators", "upload-portfolio-views"],
)
@pytest.mark.parametrize("state", ["unconnected", "missing", "rejected"])
def test_shared_transfer_refuses_unavailable_lease_before_any_remote_write(
    tmp_path, operation, state
):
    root = _fake_repo(tmp_path)
    binary, log = _fake_aws(tmp_path)
    env = _environment(binary, log)
    handle = Path(env["PUBLICATION_LEASE_HANDLE"])
    if state == "unconnected":
        env.pop("PUBLICATION_LEASE_HANDLE")
    elif state == "missing":
        handle.unlink()
    else:
        handle.write_text("synthetic-rejected")
    # This stub models a rejected verify command, not real expiry or release states.
    # Those belong to test_publication_lease's verify CLI tests.
    args = [root / "jobs/scripts/r2_transfer.sh", operation]
    if operation == "upload-portfolio-views":
        env["GITHUB_ACTIONS"] = "true"
        args.append(tmp_path / "serving")
    result = subprocess.run(args, env=env, cwd=root, capture_output=True, text=True)
    assert result.returncode != 0
    assert "publication lease" in result.stderr
    assert _remote_writes(log) == []


def test_serving_transfer_does_not_report_success_after_lease_release(tmp_path):
    root = _fake_repo(tmp_path)
    binary, log = _fake_aws(tmp_path)
    env = _environment(binary, log)
    env["GITHUB_ACTIONS"] = "true"
    env["LEASE_FAKE_RELEASE_ON"] = f"s3://baibai-serving/views/{_SERVING_VIEW_NAME}.json"
    views = tmp_path / "serving/views"
    views.mkdir(parents=True)
    (views / f"{_SERVING_VIEW_NAME}.json").write_text('{"synthetic": true}')
    result = subprocess.run(
        [root / "jobs/scripts/r2_transfer.sh", "upload-portfolio-views", views.parent],
        env=env,
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "publication lease" in result.stderr
    writes = _remote_writes(log)
    assert [command.split()[3] for command in writes] == [
        f"s3://baibai-serving/views/{_SERVING_VIEW_NAME}.json"
    ]
    assert "portfolio views verified" not in result.stdout
    assert not list(root.glob(".r2-transfer.*"))


def test_application_push_does_not_require_the_common_lease(tmp_path):
    root = _fake_repo(tmp_path)
    binary, log = _fake_aws(tmp_path)
    env = _environment(binary, log)
    env.pop("PUBLICATION_LEASE_HANDLE")
    (Path(env["R2_GENERATION_DIR"]) / "baibai.sqlite.etag").write_text('"etag-stable"\n')
    result = subprocess.run(
        [root / "jobs/scripts/r2_transfer.sh", "push-app", "--expect-bucket", "baibai-stores"],
        env=env,
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert len(_remote_writes(log)) == 1
    assert not (Path(env["AWS_FAKE_STATE"]) / "lease-checks").exists()


@pytest.mark.parametrize("profile", ["file", "mixed", "complete", "defaults"])
def test_credential_fallback_resolves_one_r2_target(tmp_path, profile):
    root = _fake_repo(tmp_path)
    binary, log = _fake_aws(tmp_path)
    env = _environment(binary, log)
    env["GITHUB_ACTIONS"] = "true"
    if profile != "complete":
        env.pop("R2_ACCESS_KEY_ID")
    if profile == "file":
        env.pop("R2_ACCOUNT_ID")
        env.pop("R2_SECRET_ACCESS_KEY")
    if profile in {"mixed", "complete"}:
        env.update(R2_STORES_BUCKET="shell-stores", R2_SERVING_BUCKET="shell-serving")
    settings = (
        "R2_ACCOUNT_ID=file-account\nR2_ACCESS_KEY_ID=file-id\nR2_SECRET_ACCESS_KEY=file-secret\n"
    )
    if profile != "defaults":
        settings += "R2_STORES_BUCKET=file-stores\nR2_SERVING_BUCKET=file-serving\n"
    (root / ".env").write_text(settings)
    env["EXPECT_FAKE_R2_CREDENTIALS"] = (
        ("access-for-test" if profile == "complete" else "file-id")
        + ":"
        + ("file-secret" if profile == "file" else "secret-for-test")
    )
    output = tmp_path / "serving"
    (output / "views").mkdir(parents=True)
    (output / "views" / f"{_SERVING_VIEW_NAME}.json").write_text("{}")
    for command in (["push-indicators"], ["upload-portfolio-views", output]):
        result = subprocess.run(
            [root / "jobs/scripts/r2_transfer.sh", *command],
            env=env,
            cwd=root,
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stderr
    prefix = {"file": "file", "mixed": "shell", "complete": "shell", "defaults": "baibai"}[profile]
    account = "file-account" if profile == "file" else "account-for-test"
    calls = [line for line in _transfer_commands(log) if line.startswith(("s3api ", "s3 "))]
    checks = (Path(env["AWS_FAKE_STATE"]) / "lease-checks").read_text().splitlines()
    assert set(checks) == {f"verify {prefix}-stores"}
    assert any(line.startswith("s3api put-object ") for line in calls)
    assert any(line.startswith("s3 cp ") for line in calls)
    for line in calls:
        if line.startswith("s3api "):
            bucket = f"{prefix}-serving" if "--key views/" in line else f"{prefix}-stores"
            assert f"--bucket {bucket} " in line
    assert all(f"s3://{prefix}-serving/views/" in line for line in calls if line.startswith("s3 "))
    assert all(
        f"--endpoint-url https://{account}.r2.cloudflarestorage.com" in line for line in calls
    )


def test_transfer_lease_verifies_the_selected_stores_bucket_not_a_late_env_override(tmp_path):
    root = _fake_repo(tmp_path)
    binary, log = _fake_aws(tmp_path)
    env = _environment(binary, log)
    env["R2_STORES_BUCKET"] = "selected-stores"
    env.pop("R2_ACCESS_KEY_ID")
    (root / ".env").write_text(
        "R2_ACCESS_KEY_ID=synthetic-local-key\nR2_STORES_BUCKET=late-local-override\n"
    )
    result = subprocess.run(
        [root / "jobs/scripts/r2_transfer.sh", "push-indicators"],
        env=env,
        cwd=root,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    checks = (Path(env["AWS_FAKE_STATE"]) / "lease-checks").read_text().splitlines()
    assert checks
    assert set(checks) == {"verify selected-stores"}
    assert all("--bucket selected-stores " in line for line in _remote_writes(log))


def test_serving_transfer_outside_actions_stops_before_helpers_or_credentials(tmp_path):
    root = _fake_repo(tmp_path)
    bin_dir, log = _fake_aws(tmp_path)
    env = _environment(bin_dir, log)
    for name in ("R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY"):
        env.pop(name)
    (root / ".env").write_text('printf "dotenv sourced\\n" >> "$AWS_LOG"\n')
    (bin_dir / "uv").write_text('#!/bin/bash\nprintf "helper called\\n" >> "$AWS_LOG"\n')

    result = subprocess.run(
        [root / "jobs/scripts/r2_transfer.sh", "upload-portfolio-views", "views"],
        cwd=tmp_path,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 2
    assert "refusing serving upload outside GitHub Actions" in result.stderr
    assert _transfer_commands(log) == []


@pytest.mark.parametrize(
    ("phase", "main_sha", "origin_sha", "gh_status"),
    [
        ("stale-main", "b" * 40, "a" * 40, 0),
        ("before-put", "null", "a" * 40, 0),
        ("before-put", "a" * 40, "invalid", 0),
        ("before-put", "b" * 40, "a" * 40, 22),
        (None, "a" * 40, "a" * 40, 0),
    ],
)
def test_portfolio_current_main_classifies_only_verified_revision_change(
    tmp_path, phase, main_sha, origin_sha, gh_status
):
    root = _fake_repo(tmp_path)
    bin_dir, log = _fake_aws(tmp_path)
    environment = _environment(bin_dir, log)
    environment.update(
        GITHUB_ACTIONS="true",
        GITHUB_REPOSITORY="synthetic/repository",
        GITHUB_SHA=origin_sha,
        FAKE_MAIN_SHA=main_sha,
        FAKE_GH_STATUS=str(gh_status),
        PORTFOLIO_VIEWS_PHASE_LOG="1",
    )
    views = tmp_path / "serving/views"
    views.mkdir(parents=True)
    (views / f"{_SERVING_VIEW_NAME}.json").write_text('{"synthetic": true}')
    completed = subprocess.run(
        [
            "bash",
            "-c",
            'exec "$@" 3>&1',
            "bash",
            root / "jobs/scripts/r2_transfer.sh",
            "upload-portfolio-views",
            views.parent,
        ],
        cwd=root,
        env=environment,
        check=False,
        capture_output=True,
        text=True,
    )
    if phase is None:
        assert completed.returncode == 0
        assert completed.stdout == "portfolio views verified from remote readback: 1\n"
        assert len(_remote_writes(log)) == 1
    else:
        assert completed.returncode == (gh_status or 1)
        assert completed.stdout == f"portfolio_views_failed_phase={phase}\n"
        assert _transfer_commands(log) == []
        assert not (Path(environment["AWS_FAKE_STATE"]) / "lease-checks").exists()


@pytest.mark.parametrize("invalid_shape", [None, "missing", "empty", "directory"])
def test_portfolio_publication_leaves_retired_views_untouched(tmp_path, invalid_shape):
    root = _fake_repo(tmp_path)
    bin_dir, log = _fake_aws(tmp_path)
    environment = _environment(bin_dir, log)
    environment.update(GITHUB_ACTIONS="true", R2_SERVING_BUCKET="operator-selected-serving")
    export = tmp_path / "export"
    views = export / "views"
    views.mkdir(parents=True)
    # Even a stale artifact in a reused export directory must not reach the old key.
    for name in (
        "dashboard",
        "tasks",
        "proposal-history",
        "latest-proposal",
        "latest-us-proposal",
        "outcomes",
        _SERVING_VIEW_NAME,
    ):
        file = views / f"{name}.json"
        if name != _SERVING_VIEW_NAME or invalid_shape is None:
            file.write_text(f'{{"synthetic-private-value": "{name}"}}\n')
        elif invalid_shape == "empty":
            file.touch()
        elif invalid_shape == "directory":
            file.mkdir()
    completed = subprocess.run(
        [root / "jobs/scripts/r2_transfer.sh", "upload-portfolio-views", str(export)],
        cwd=tmp_path,
        env=environment,
        check=False,
        capture_output=True,
        text=True,
    )
    commands = _transfer_commands(log)
    uploads = [
        command
        for command in commands
        if command.startswith("s3 cp ") and command.split()[3].startswith("s3://")
    ]
    required_missing = invalid_shape is not None
    assert completed.returncode == (2 if required_missing else 0), completed.stderr
    checks = (Path(environment["AWS_FAKE_STATE"]) / "lease-checks").read_text().splitlines()
    assert len(checks) == 2  # Before the dashboard write and after verification.
    if required_missing:
        assert f"missing portfolio view: {_SERVING_VIEW_NAME}" in completed.stderr
    expected_names = [] if required_missing else [_SERVING_VIEW_NAME]
    expected_urls = [f"s3://operator-selected-serving/views/{name}.json" for name in expected_names]
    assert [command.split()[3] for command in uploads] == expected_urls
    assert all(
        "--content-type application/json --cache-control no-store " in cmd for cmd in uploads
    )
    assert not any("views/dashboard.json" in command for command in commands)
    assert not any("views/tasks.json" in command for command in commands)
    assert not any("views/proposal-history.json" in command for command in commands)
    assert not any("views/outcomes.json" in command for command in commands)
    assert not any("delete-object" in command or "s3 rm" in command for command in commands)
    downloads = [command for command in commands if command.startswith("s3api get-object ")]
    assert [command.split()[5] for command in downloads] == [
        f"views/{n}.json" for n in expected_names
    ]
    assert all("--bucket operator-selected-serving " in cmd for cmd in downloads)
    assert not any(cmd.startswith("s3api head-object ") for cmd in commands)
    assert (
        completed.stdout
        == f"portfolio views verified from remote readback: {len(expected_names)}\n"
    )
    assert "synthetic-private-value" not in completed.stdout + completed.stderr
    assert not list(root.glob(".r2-transfer.*"))


@pytest.mark.parametrize("failure", ["UPLOAD", "FAIL", "CORRUPT", "RELEASE"])
def test_portfolio_publication_refuses_failed_transfer_or_readback(tmp_path, failure):
    name = _SERVING_VIEW_NAME
    root = _fake_repo(tmp_path)
    bin_dir, log = _fake_aws(tmp_path)
    environment = _environment(bin_dir, log)
    environment["GITHUB_ACTIONS"] = "true"
    if failure == "RELEASE":
        environment["LEASE_FAKE_RELEASE_ON"] = (
            f"s3api get-object --bucket baibai-serving --key views/{name}.json "
        )
    elif failure == "UPLOAD":
        environment["AWS_FAKE_FAIL_UPLOAD_KEY"] = f"views/{name}.json"
    else:
        environment[f"AWS_FAKE_{failure}_DOWNLOAD_KEY"] = f"views/{name}.json"
    export = tmp_path / "export"
    views = export / "views"
    views.mkdir(parents=True)
    (views / f"{name}.json").write_text('{"private": "synthetic-private-value"}\n')
    completed = subprocess.run(
        [root / "jobs/scripts/r2_transfer.sh", "upload-portfolio-views", str(export)],
        cwd=tmp_path,
        env=environment,
        check=False,
        capture_output=True,
        text=True,
    )
    assert completed.returncode != 0
    if failure == "CORRUPT":
        assert completed.stdout == "portfolio views verified from remote readback: 0\n"
    else:
        assert "portfolio views verified" not in completed.stdout
    assert "synthetic-private-value" not in completed.stdout + completed.stderr
    assert "corrupted-private-payload" not in completed.stdout + completed.stderr
    assert not list(root.glob(".r2-transfer.*"))
    commands = _transfer_commands(log)
    assert not any("delete-object" in command for command in commands)
    writes = [
        command.split()[3]
        for command in commands
        if command.startswith("s3 cp ") and command.split()[3].startswith("s3://")
    ]
    assert writes == [f"s3://baibai-serving/views/{name}.json"]
    if failure == "UPLOAD":
        assert f"portfolio view upload failed: {name}" in completed.stderr
        assert not any(
            command.startswith(f"s3api get-object --bucket baibai-serving --key views/{name}.json ")
            for command in commands
        )


@pytest.mark.parametrize("kind", ["file", "symlink", "directory"])
@pytest.mark.parametrize("timing", ["before", "during_download"])
def test_application_pull_preserves_a_local_target_even_after_preflight(tmp_path, kind, timing):
    bin_dir, log = _fake_aws(tmp_path)
    root = _fake_repo(tmp_path)
    target = root / "stores/application/baibai.sqlite"
    target.parent.mkdir(parents=True)
    absent = tmp_path / "absent"
    env = _environment(bin_dir, log)
    env["LOCAL_APP"] = str(target)
    env["LOCAL_APP_KIND"] = kind
    env["LOCAL_APP_LINK"] = str(absent)
    generation = Path(env["R2_GENERATION_DIR"]) / "baibai.sqlite.etag"
    env["LOCAL_APP_GENERATION"] = str(generation)
    if timing == "before":
        if kind == "file":
            target.write_bytes(b"unpublished-local-judgment")
            generation.write_text('"local-origin"\n')
        elif kind == "symlink":
            target.symlink_to(absent)
        else:
            target.mkdir()
    else:
        aws = bin_dir / "aws"
        marker = 'if [[ "$1 $2" == "s3api get-object" ]]; then'
        injection = (
            marker
            + """
  case "$LOCAL_APP_KIND" in
    file)
      printf 'unpublished-local-judgment' > "$LOCAL_APP"
      printf '"local-origin"\n' > "$LOCAL_APP_GENERATION"
      ;;
    symlink) ln -s "$LOCAL_APP_LINK" "$LOCAL_APP" ;;
    directory) mkdir "$LOCAL_APP" ;;
  esac
"""
        )
        aws.write_text(aws.read_text().replace(marker, injection), encoding="utf-8")
    result = subprocess.run(
        [root / "jobs/scripts/r2_transfer.sh", "pull-app"],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 2
    assert "refusing application store download overwrite" in result.stderr
    if kind == "file":
        assert target.read_bytes() == b"unpublished-local-judgment"
    elif kind == "symlink":
        assert target.is_symlink()
        assert target.readlink() == absent
        assert not absent.exists()
    else:
        assert target.is_dir()
        assert list(target.iterdir()) == []
    if kind == "file":
        assert generation.read_text() == '"local-origin"\n'
    else:
        assert not generation.exists()
    assert not list(root.glob(".r2-transfer.*"))
    commands = _transfer_commands(log)
    assert bool(commands) is (timing == "during_download")
    assert not any("put-object" in command or "delete-object" in command for command in commands)


def test_overlapping_application_pulls_keep_the_winning_copy_and_its_origin(tmp_path):
    bin_dir, log = _fake_aws(tmp_path)
    root = _fake_repo(tmp_path)
    env = _environment(bin_dir, log)
    generation = Path(env["R2_GENERATION_DIR"]) / "baibai.sqlite.etag"
    generation.write_text('"orphan"\n')
    command = root / "jobs/scripts/r2_transfer.sh"
    result_file = tmp_path / "other-pull-status"
    # Run a real second pull after the first has found no App, just before it
    # retires the orphan. Without local exclusion it deletes the winner's origin.
    remove = bin_dir / "rm"
    remove.write_text(
        """#!/usr/bin/env bash
if [[ -z "${SECOND_PULL:-}" && "$*" == "-f -- $R2_GENERATION_DIR/baibai.sqlite.etag" ]]; then
  SECOND_PULL=1 "$PULL_COMMAND" pull-app
  printf '%s\\n' "$?" > "$SECOND_STATUS"
fi
exec /bin/rm "$@"
"""
    )
    remove.chmod(0o755)
    outer = subprocess.run(
        [command, "pull-app"],
        cwd=root,
        env={**env, "PULL_COMMAND": str(command), "SECOND_STATUS": str(result_file)},
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )

    assert {outer.returncode, int(result_file.read_text())} == {0, 2}
    assert (root / "stores/application/baibai.sqlite").read_bytes() == b"x"
    assert generation.is_file(), "the losing pull removed the winning copy's origin"
    assert generation.read_text() == '"etag-stable"\n'
    assert [command.split()[:2] for command in _transfer_commands(log)] == [
        ["s3api", "get-object"],
        ["s3api", "head-object"],
    ]
    assert not list(root.glob(".r2-transfer.*"))


def test_application_pull_installs_complete_copy_and_generation(tmp_path):
    bin_dir, log = _fake_aws(tmp_path)
    root = _fake_repo(tmp_path)
    env = _environment(bin_dir, log)
    result = subprocess.run(
        [root / "jobs/scripts/r2_transfer.sh", "pull-app"],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert (root / "stores/application/baibai.sqlite").read_bytes() == b"x"
    assert (Path(env["R2_GENERATION_DIR"]) / "baibai.sqlite.etag").read_text() == '"etag-stable"\n'
    commands = _transfer_commands(log)
    assert [command.split()[:2] for command in commands] == [
        ["s3api", "get-object"],
        ["s3api", "head-object"],
    ]
    assert "--query [ETag, ContentLength] --output text" in commands[0]
    assert not list(root.glob(".r2-transfer.*"))


def test_application_pull_never_pairs_an_intermediate_body_with_the_restored_etag(tmp_path):
    bin_dir, log = _fake_aws(tmp_path)
    root = _fake_repo(tmp_path)
    env = _environment(bin_dir, log)
    # Both HEADs answer the original A. The body is B from between publication
    # and an explicit restore to A; the same GET response identifies it as B.
    (Path(env["AWS_FAKE_STATE"]) / "put-baibai.sqlite").write_bytes(b"current-body-B")
    env["AWS_FAKE_APP_GET_ETAG"] = '"etag-B"'
    generation = Path(env["R2_GENERATION_DIR"]) / "baibai.sqlite.etag"
    generation.write_text('"orphan-marker"\n')

    result = subprocess.run(
        [root / "jobs/scripts/r2_transfer.sh", "pull-app"],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode != 0
    assert "changed on R2 during the pull" in result.stderr
    assert not (root / "stores/application/baibai.sqlite").exists()
    assert not generation.exists()
    assert not list(root.glob(".r2-transfer.*"))


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("AWS_FAKE_APP_GET_ERROR", "1"),
        ("AWS_FAKE_APP_GET_METADATA", ""),
        ("AWS_FAKE_APP_GET_METADATA", "None\t1"),
        ("AWS_FAKE_APP_GET_METADATA", '"etag-stable"\t2'),
        ("AWS_FAKE_APP_GET_METADATA", '"etag-stable"\t1\tunexpected'),
        ("AWS_FAKE_APP_GET_METADATA", '"etag-stable"\t1\nsecond-response'),
    ],
)
def test_application_pull_refuses_bad_download_without_local_copy(tmp_path, field, value):
    bin_dir, log = _fake_aws(tmp_path)
    root = _fake_repo(tmp_path)
    env = _environment(bin_dir, log)
    env[field] = value

    result = subprocess.run(
        [root / "jobs/scripts/r2_transfer.sh", "pull-app"],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode != 0
    assert "synthetic-private-value" not in result.stdout + result.stderr
    assert not (root / "stores/application/baibai.sqlite").exists()
    assert not (Path(env["R2_GENERATION_DIR"]) / "baibai.sqlite.etag").exists()
    assert not list(root.glob(".r2-transfer.*"))
    assert [command.split()[:2] for command in _transfer_commands(log)] == [
        ["s3api", "get-object"],
    ]


@pytest.mark.parametrize("cloud_changed", [False, True])
@pytest.mark.parametrize("reuse_copy", [False, True])
def test_indicator_push_publishes_reconciled_receipt_vintage(tmp_path, cloud_changed, reuse_copy):
    import sys
    from datetime import UTC, date, timedelta

    from baibai_engine.data_collection.receipts.native_sources.confirmations import (
        confirm_source_response,
    )
    from baibai_engine.data_collection.receipts.native_sources.records import read_snapshots
    from baibai_engine.data_collection.receipts.native_sources.store import initialize_database

    root = _fake_repo(tmp_path)
    bin_dir, log = _fake_aws(tmp_path)
    environment = _environment(bin_dir, log)
    environment["SNAPSHOT_FAKE_COPY"] = "1"
    # Exercise the production CLI rather than the usual shell-only merge stub.
    uv = bin_dir / "uv"
    uv.write_text(
        uv.read_text().replace(
            "#!/usr/bin/env bash\n",
            "#!/usr/bin/env bash\n"
            'if [[ "$*" == *"baibai_jobs.integration.native_source_merge"* ]]; then\n'
            "  shift 2\n"
            f'  exec "{sys.executable}" "$@"\n'
            "fi\n",
            1,
        )
    )
    environment["PYTHONPATH"] = ":".join(
        str(REPO_ROOT / item) for item in ("engine/src", "jobs/src")
    )
    local = root / "stores/market_context/indicators.sqlite"
    local.parent.mkdir(parents=True)
    remote = Path(environment["AWS_FAKE_STATE"]) / "put-indicators.sqlite"
    day = date(2025, 1, 1)
    stamp = datetime(2026, 11, 1, tzinfo=UTC)

    def received(path, value, hour):
        with closing(initialize_database(path)) as connection, connection:
            confirm_source_response(
                connection,
                source_id="fred-test",
                fetched_at=stamp + timedelta(hours=hour),
                records_by_day={day: [{"value": value}]},
            )

    for path in (local, remote):
        received(path, "A", 1)
    if cloud_changed:
        received(remote, "B", 2)
    received(local, "A", 3)
    options = []
    canonical = remote.read_bytes()
    pinned = tmp_path / "pinned.sqlite"
    if reuse_copy:
        pinned.write_bytes(canonical)
        environment["AWS_FAKE_INDICATOR_MD5_ETAG"] = "1"
        options = [
            "--canonical-copy",
            pinned,
            '"' + hashlib.md5(canonical, usedforsecurity=False).hexdigest() + '"',
            hashlib.sha256(canonical).hexdigest(),
        ]
    completed = subprocess.run(
        [root / "jobs/scripts/r2_transfer.sh", "push-indicators", *options],
        cwd=root,
        env=environment,
        check=False,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, completed.stderr
    assert len([c for c in _transfer_commands(log) if c.startswith(_INDICATOR_GET)]) == (
        0 if reuse_copy else 1
    )
    if reuse_copy:
        assert pinned.read_bytes() == canonical
    (upload,) = _remote_writes(log)
    args = upload.split()
    frozen_body = remote.read_bytes()
    expected_sha = hashlib.sha256(frozen_body).hexdigest()
    expected_md5 = base64.b64encode(
        hashlib.md5(frozen_body, usedforsecurity=False).digest()
    ).decode()
    assert args[args.index("--content-type") + 1] == "application/vnd.sqlite3"
    assert args[args.index("--content-md5") + 1] == expected_md5
    assert json.loads(args[args.index("--metadata") + 1]) == {
        "sha256": expected_sha,
        "content-md5": expected_md5,
        "integrity": "content-md5-v1",
    }
    with closing(initialize_database(remote)) as connection:
        snapshot = next(read_snapshots(connection, day, day, source_id="fred-test"))
        assert snapshot.records == ({"value": "A"},)
        assert snapshot.fetched_at == stamp + timedelta(hours=3 if cloud_changed else 1)
        assert connection.execute("SELECT COUNT(*) FROM economic_source_records").fetchone()[0] == (
            3 if cloud_changed else 1
        )


def test_explicit_fred_recovery_is_bound_to_the_fresh_download_and_conditional_put(tmp_path):
    bin_dir, log = _fake_aws(tmp_path)
    completed = subprocess.run(
        [
            TRANSFER_SCRIPT,
            "push-indicators",
            "--recheck-source",
            "fred-vixcls",
            "--recheck-source",
            "fred-payems",
        ],
        cwd=REPO_ROOT,
        env=_environment(bin_dir, log),
        check=False,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, completed.stderr
    commands = _transfer_commands(log)
    download = next(i for i, command in enumerate(commands) if command.startswith(_INDICATOR_GET))
    recheck = next(i for i, command in enumerate(commands) if command.startswith("merge "))
    upload = next(
        i
        for i, command in enumerate(commands)
        if command.startswith("s3api put-object ") and "--key indicators.sqlite" in command
    )
    assert download < recheck < upload
    assert "--canonical" in commands[recheck]
    assert "--recheck-source fred-vixcls --recheck-source fred-payems" in commands[recheck]
    assert '--if-match "etag-stable"' in commands[upload]


@pytest.mark.parametrize(
    "failure", ["no", "dotenv", "inherited", "misassigned", "head", "ledger", "stale", "raced-put"]
)
def test_guarded_app_push_checks_effective_bucket_and_sealed_body(
    tmp_path: Path, failure: str
) -> None:
    root = _fake_repo(tmp_path)
    bin_dir, log = _fake_aws(tmp_path)
    env = _environment(bin_dir, log)
    env.pop("R2_STORES_BUCKET", None)
    env["R2_SERVING_BUCKET"] = "baibai-serving"
    env["UV_EXPECTED_CWD"] = str(root)
    marker = Path(env["R2_GENERATION_DIR"]) / "baibai.sqlite.etag"
    marker.write_text('"etag-stable"\n')
    if failure == "dotenv":
        env.pop("R2_SECRET_ACCESS_KEY")
        (root / ".env").write_text("R2_SECRET_ACCESS_KEY=fake\nR2_STORES_BUCKET=baibai-serving\n")
    if failure == "inherited":
        env["R2_STORES_BUCKET"] = "baibai-serving"
    if failure == "misassigned":
        env["R2_STORES_BUCKET"] = "sensitive-test-value"
    if failure == "head":
        env["AWS_FAKE_FAIL_HEAD_KEY"] = "baibai.sqlite"
    if failure == "ledger":
        env["FAKE_LEDGER_REJECT"] = "1"
    if failure == "stale":
        env["AWS_FAKE_ETAG_OVERRIDE"] = '"different"'
    if failure == "raced-put":
        env["AWS_FAKE_REJECT_CONDITIONAL_PUT"] = "1"
    args = [
        root / "jobs/scripts/r2_transfer.sh",
        "push-app",
        "--expect-bucket",
        "baibai-stores",
    ]
    if failure in {"no", "head"}:
        args.append("--check")
    result = subprocess.run(
        args, cwd=tmp_path, env=env, check=False, capture_output=True, text=True
    )
    calls = _transfer_commands(log)
    ledger_checked = Path(env["AWS_FAKE_STATE"]) / "ledger-checked-body"
    if failure in {"no", "ledger", "raced-put"}:
        assert ledger_checked.is_file()
    else:
        assert not ledger_checked.exists()
    assert marker.read_text().strip() == '"etag-stable"'
    if failure == "no":
        assert result.returncode == 0, result.stderr
        assert "no upload or dispatch" in result.stdout
    else:
        assert result.returncode != 0
    if failure == "head":
        assert result.returncode == 254
        assert "baibai.sqlite generation could not be checked" in result.stderr
        assert [c.split()[:2] for c in calls] == [["s3api", "head-object"]]
        assert "synthetic-private-value" not in result.stdout + result.stderr
    if failure in {"dotenv", "inherited", "misassigned"}:
        assert calls == []
        assert "expected bucket baibai-stores" in result.stderr
        assert "baibai-serving" not in result.stderr
        assert "sensitive-test-value" not in result.stderr
    else:
        assert all("--bucket baibai-stores" in line for line in calls)
    if failure == "raced-put":
        assert any("put-object" in line and '--if-match "etag-stable"' in line for line in calls)
    else:
        assert not any("put-object" in line for line in calls)
