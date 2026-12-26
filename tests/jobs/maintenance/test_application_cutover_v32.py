from __future__ import annotations

import gzip
import shutil
import sqlite3
import stat
import tempfile
from contextlib import closing
from pathlib import Path

import pytest
from tests.helpers.r2_store import MemoryR2Store

from baibai_engine.storage.objects.r2 import LakeCASConflict, LakePublishError
from baibai_engine.storage.snapshots.identity import source_repo_root
from baibai_engine.storage.snapshots.sources import sha256_file
from baibai_engine.storage.sqlite.application.read import connect_read_only
from baibai_engine.storage.sqlite.application.schema import SCHEMA_SQL
from baibai_jobs.maintenance.application_cutover_v32 import archive_and_convert, convert, main


@pytest.fixture
def old_app(tmp_path):
    source, archive = tmp_path / "v31.sqlite", tmp_path / "archive-readback.sqlite"
    with closing(sqlite3.connect(source)) as db, db:
        db.execute("PRAGMA foreign_keys=ON")
        db.executescript(
            "CREATE TABLE investment_proposal(proposal_id TEXT PRIMARY KEY, payload TEXT);"
            "CREATE TABLE task(task_id TEXT PRIMARY KEY, payload TEXT);"
            "CREATE TABLE stock_assessment(assessment_id TEXT PRIMARY KEY, ticker TEXT, "
            "as_of TEXT, stance TEXT, published_at TEXT, supersedes_id TEXT "
            "REFERENCES stock_assessment(assessment_id), payload TEXT, core_sha256 TEXT);"
            "CREATE TABLE stock_assessment_review(review_id TEXT PRIMARY KEY, "
            "assessment_id TEXT UNIQUE REFERENCES stock_assessment(assessment_id), "
            "reviewed_at TEXT, payload TEXT);"
            "CREATE TABLE investment_proposal_item(proposal_id TEXT REFERENCES investment_proposal(proposal_id), "
            "assessment_id TEXT REFERENCES stock_assessment(assessment_id));"
            + SCHEMA_SQL.replace(
                "proposal_id TEXT,", "proposal_id TEXT REFERENCES investment_proposal(proposal_id),"
            )
        )
        db.execute("PRAGMA user_version=31")
        db.execute("INSERT INTO investment_proposal VALUES ('p1', 'recorded prior proposal')")
        db.execute("INSERT INTO task VALUES ('t1', 'recorded prior task')")
        db.execute(
            "INSERT INTO position_decision_reference VALUES (?,?,?,?,?,?,?)",
            ("ref1", "1234", "buy", "proposal", "p1", "p1", "a" * 64),
        )
        # Existing unbound factual references are not fabricated or dropped.
        db.execute(
            "INSERT INTO ledger_event VALUES (?,?,?,?,?,?,?,?)",
            (1, "e1", "2026-12-25T09:00:00+09:00", 0, "execution", "1234", "unbound", "{}"),
        )
        db.execute(
            "INSERT INTO stock_assessment VALUES (?,?,?,?,?,?,?,?)",
            (
                "a1",
                "1234",
                "2026-12-25",
                "supported",
                "2026-12-25T09:00:00+09:00",
                None,
                "{}",
                "b" * 64,
            ),
        )
        db.execute(
            "INSERT INTO stock_assessment_review VALUES ('r1','a1','2026-12-25T09:01:00+09:00','{}')"
        )
        db.execute("INSERT INTO investment_proposal_item VALUES ('p1','a1')")
    shutil.copyfile(source, archive)
    return source, archive


def test_migration_keeps_source_and_archive_exact_and_current_rows_only(old_app, tmp_path):
    source, archive = old_app
    output = tmp_path / "candidate.sqlite"
    fixed = sha256_file(source)
    result = convert(source, archive, output, source_sha256=fixed)
    assert sha256_file(source) == sha256_file(archive) == fixed
    assert result["candidate_sha256"] == sha256_file(output)
    assert result["source_schema"] == 31
    assert result["candidate_schema"] == 32
    assert result["archived_rows"] == {
        "investment_proposal": 1,
        "investment_proposal_item": 1,
        "stock_assessment": 1,
        "stock_assessment_review": 1,
        "task": 1,
    }
    assert len(result["active_rows"]) == 6
    with closing(connect_read_only(output)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 32
        assert tuple(db.execute("SELECT * FROM position_decision_reference").fetchone()) == (
            "ref1",
            "1234",
            "buy",
            "proposal",
            "p1",
            "p1",
            "a" * 64,
        )
        assert db.execute("SELECT decision_reference FROM ledger_event").fetchone()[0] == "unbound"
        assert (
            db.execute(
                "SELECT name FROM sqlite_schema WHERE name IN ('investment_proposal', 'investment_proposal_item', 'stock_assessment', 'stock_assessment_review', 'task')"
            ).fetchall()
            == []
        )
    with closing(sqlite3.connect(archive)) as db:
        assert db.execute("SELECT payload FROM investment_proposal").fetchone() == (
            "recorded prior proposal",
        )
        assert db.execute("SELECT payload FROM task").fetchone() == ("recorded prior task",)
        assert db.execute("SELECT assessment_id FROM investment_proposal_item").fetchone() == (
            "a1",
        )
        assert db.execute("SELECT assessment_id FROM stock_assessment_review").fetchone() == ("a1",)
    with pytest.raises(RuntimeError, match="obsolete application database schema"):
        connect_read_only(source)


def test_invalid_archive_or_existing_output_preserves_all_files(old_app, tmp_path):
    source, archive = old_app
    output = tmp_path / "candidate.sqlite"
    fixed = sha256_file(source)
    with pytest.raises(ValueError, match="distinct"):
        convert(source, source, output, source_sha256=fixed)
    output.write_bytes(b"occupied")
    with pytest.raises(FileExistsError):
        convert(source, archive, output, source_sha256=fixed)
    with closing(sqlite3.connect(archive)) as db, db:
        db.execute("INSERT INTO task VALUES ('t2', 'not the same archive')")
    with pytest.raises(ValueError, match="fixed SHA"):
        convert(source, archive, output, source_sha256=fixed)
    assert output.read_bytes() == b"occupied"
    assert sha256_file(source) == fixed
    assert sha256_file(archive) != fixed


def test_unverified_proposal_binding_or_changed_active_contract_is_not_migrated(old_app, tmp_path):
    source, archive = old_app
    output = tmp_path / "candidate.sqlite"
    with closing(sqlite3.connect(source)) as db, db:
        db.execute("UPDATE position_decision_reference SET proposal_id='missing'")
    shutil.copyfile(source, archive)
    fixed = sha256_file(source)
    with pytest.raises(sqlite3.IntegrityError, match="foreign_key_check"):
        convert(source, archive, output, source_sha256=fixed)
    assert not output.exists()
    with closing(sqlite3.connect(source)) as db, db:
        db.execute("UPDATE position_decision_reference SET proposal_id='p1'")
        db.execute("ALTER TABLE ledger_meta ADD COLUMN unexpected TEXT")
    shutil.copyfile(source, archive)
    fixed = sha256_file(source)
    with pytest.raises(ValueError, match="column contract changed"):
        convert(source, archive, output, source_sha256=fixed)
    assert not output.exists()
    assert sha256_file(source) == sha256_file(archive) == fixed


def test_r2_archive_is_immutable_and_reused_without_writing_current(old_app, tmp_path):
    source, _ = old_app
    original = source.read_bytes()
    fixed = sha256_file(source)
    store = MemoryR2Store()
    store.store_object("baibai.sqlite", original, content_type="application/x-sqlite3")
    etag = store.values["baibai.sqlite"].etag
    key = f"app-archive/v31/{fixed}.sqlite.gz"
    first = archive_and_convert(
        store, tmp_path / "first.sqlite", local_archive_dir=tmp_path / "local", source_etag=etag
    )
    saved = store.values[key].body
    assert gzip.decompress(saved) == original
    assert first["archive_key"] == key
    assert first["archive_etag"] == store.values[key].etag
    assert first["archive_gzip_sha256"] == store.values[key].metadata["sha256"]
    assert first["source_etag"] == etag
    local_path = Path(first["local_archive_path"])
    assert local_path == tmp_path / "local" / f"{fixed}.sqlite.gz"
    assert local_path.read_bytes() == saved
    assert stat.S_IMODE(local_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(local_path.parent.stat().st_mode) == 0o700
    inode = local_path.stat().st_ino
    second = archive_and_convert(
        store, tmp_path / "second.sqlite", local_archive_dir=tmp_path / "local"
    )
    assert store.put_keys == [key]
    assert store.get_keys == ["baibai.sqlite", key, "baibai.sqlite", key]
    assert store.values[key].body == saved
    assert store.values["baibai.sqlite"].body == original
    assert first["active_rows"] == second["active_rows"]
    assert second["local_archive_path"] == first["local_archive_path"]
    assert local_path.stat().st_ino == inode
    assert sha256_file(source) == fixed


def test_r2_stale_current_or_wrong_archive_cannot_prepare_new_app(old_app, tmp_path):
    source, _ = old_app
    fixed = sha256_file(source)
    original = source.read_bytes()
    store = MemoryR2Store()
    store.store_object("baibai.sqlite", original)
    output = tmp_path / "candidate.sqlite"
    with pytest.raises(LakeCASConflict, match="not current"):
        archive_and_convert(
            store, output, local_archive_dir=tmp_path / "local", source_etag="stale"
        )
    assert not store.put_keys
    key = f"app-archive/v31/{fixed}.sqlite.gz"
    store.store_object(key, gzip.compress(b"x" + original[1:]), content_type="application/gzip")
    etag = store.values["baibai.sqlite"].etag
    with pytest.raises(ValueError, match="fixed SHA"):
        archive_and_convert(store, output, local_archive_dir=tmp_path / "local", source_etag=etag)
    assert not store.put_keys
    assert not output.exists()
    assert store.values["baibai.sqlite"].body == original


def test_r2_competing_archive_is_verified_instead_of_replaced(old_app, tmp_path, monkeypatch):
    source, _ = old_app
    store = MemoryR2Store()
    store.store_object("baibai.sqlite", source.read_bytes())
    etag = store.values["baibai.sqlite"].etag
    put = store.put_file

    def competing(*args, **kwargs):
        put(*args, **kwargs)
        raise LakeCASConflict("concurrent immutable owner")

    monkeypatch.setattr(store, "put_file", competing)
    output = tmp_path / "candidate.sqlite"
    result = archive_and_convert(
        store, output, local_archive_dir=tmp_path / "local", source_etag=etag
    )
    assert result["candidate_sha256"] == sha256_file(output)
    assert len(store.put_keys) == 1
    assert store.get_keys == ["baibai.sqlite", store.put_keys[0]]
    key = store.put_keys[0]
    # Fixed ETag/size may still present corrupted body bytes: verify the checksum.
    original = store.values[key].body
    store.values[key].body = b"x" + original[1:]
    with pytest.raises(LakePublishError, match="compressed bytes differ"):
        archive_and_convert(
            store, tmp_path / "bad.sqlite", local_archive_dir=tmp_path / "local", source_etag=etag
        )
    assert len(store.put_keys) == 1
    assert not (tmp_path / "bad.sqlite").exists()


def test_r2_current_read_pins_etag_and_detects_changed_or_corrupted_object(
    old_app, tmp_path, monkeypatch
):
    source, _ = old_app
    original = source.read_bytes()
    store = MemoryR2Store()
    store.store_object("baibai.sqlite", original)
    download = store.download_file

    def replace_current(key, path, **kwargs):
        store.store_object(key, b"x" + original[1:])
        return download(key, path, **kwargs)

    monkeypatch.setattr(store, "download_file", replace_current)
    output = tmp_path / "candidate.sqlite"
    with pytest.raises(LakeCASConflict, match="selected download generation changed"):
        archive_and_convert(store, output, local_archive_dir=tmp_path / "local")
    assert not output.exists()
    assert not store.put_keys

    # A valid same-size local alteration of active data has no path into this
    # command: it accepts no caller-supplied source file. Confirm pinned R2 bytes are
    # authoritative even when same-size body corruption has an unchanged ETag.
    monkeypatch.setattr(store, "download_file", download)
    store.store_object("baibai.sqlite", original)
    store.values["baibai.sqlite"].body = original[:-1] + bytes([original[-1] ^ 1])
    with pytest.raises(LakePublishError, match="current App bytes differ"):
        archive_and_convert(store, output, local_archive_dir=tmp_path / "local")
    assert not output.exists()
    assert not store.put_keys


@pytest.mark.parametrize("existing_kind", ["mismatch", "symlink", "insecure_mode"])
def test_local_archive_never_overwrites_or_accepts_an_unowned_destination(
    old_app, tmp_path, existing_kind
):
    source, _ = old_app
    fixed = sha256_file(source)
    original = source.read_bytes()
    store = MemoryR2Store()
    store.store_object("baibai.sqlite", original)
    # An already accepted R2 archive is read back, but a tampered local target
    # cannot be used to authorize current App replacement.
    key = f"app-archive/v31/{fixed}.sqlite.gz"
    saved = gzip.compress(original, mtime=0)
    store.store_object(key, saved, content_type="application/gzip")
    directory = tmp_path / "local"
    directory.mkdir(mode=0o700)
    local = directory / f"{fixed}.sqlite.gz"
    outside = tmp_path / "symlink-target"
    outside.write_bytes(saved)
    if existing_kind == "symlink":
        local.symlink_to(outside)
    else:
        local.write_bytes(b"other" if existing_kind == "mismatch" else saved)
        local.chmod(0o600 if existing_kind == "mismatch" else 0o644)
    before = local.read_bytes()
    output = tmp_path / "candidate.sqlite"
    with pytest.raises(
        ValueError, match=r"local App archive already differs|App archive file must be owned"
    ):
        archive_and_convert(store, output, local_archive_dir=directory)
    assert not output.exists()
    assert not store.put_keys
    assert local.read_bytes() == before
    assert local.is_symlink() == (existing_kind == "symlink")
    assert outside.read_bytes() == saved


def test_local_archive_directory_must_be_private(old_app, tmp_path):
    source, _ = old_app
    store = MemoryR2Store()
    store.store_object("baibai.sqlite", source.read_bytes())
    directory = tmp_path / "local"
    directory.mkdir(mode=0o755)
    directory.chmod(0o755)
    with pytest.raises(ValueError, match="App archive directory must be owned"):
        archive_and_convert(store, tmp_path / "candidate.sqlite", local_archive_dir=directory)
    assert not store.put_keys
    assert not store.get_keys


def test_cli_refuses_temporary_or_checkout_archive_before_opening_r2(tmp_path, monkeypatch):
    def unexpected_r2(**kwargs):
        pytest.fail("invalid local archive path must not open R2")

    monkeypatch.setattr(
        "baibai_jobs.maintenance.application_cutover_v32.Boto3R2Store", unexpected_r2
    )
    root = source_repo_root()
    monkeypatch.chdir(root / "jobs")
    for directory in (Path(tempfile.gettempdir()) / "archive", root / "stores" / "archive"):
        assert (
            main(
                [
                    "--output",
                    str(tmp_path / "candidate.sqlite"),
                    "--local-archive-dir",
                    str(directory),
                ]
            )
            == 1
        )


@pytest.mark.parametrize("from_home", [False, True])
def test_cli_allows_durable_path_outside_checkout_even_from_subdirectory(
    tmp_path, monkeypatch, from_home
):
    opened = []

    def mark_r2_open(**kwargs):
        opened.append(True)
        raise LakePublishError("test reached R2 setup before any archive creation")

    monkeypatch.setattr(
        "baibai_jobs.maintenance.application_cutover_v32.Boto3R2Store", mark_r2_open
    )
    monkeypatch.chdir(Path.home() if from_home else source_repo_root() / "jobs")
    private_directory = Path.home() / ".local" / "share" / "baibai-loop-test-archive-not-created"
    assert (
        main(
            [
                "--output",
                str(tmp_path / "candidate.sqlite"),
                "--local-archive-dir",
                str(private_directory),
            ]
        )
        == 1
    )
    assert opened == [True]
