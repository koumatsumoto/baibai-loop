"""File digests cover exact bytes regardless of transfer chunk boundaries."""

import base64
import hashlib

import pytest

from baibai_engine.storage.snapshots.sources import sha256_file, upload_checksums


@pytest.mark.parametrize(
    "payload",
    [b"", bytes(range(256)) * (32 * 1024) + b"tail"],
    ids=["empty", "multiple-chunks-and-tail"],
)
def test_snapshot_file_digest_covers_empty_and_multiple_chunks(tmp_path, payload):
    path = tmp_path / "source"
    path.write_bytes(payload)
    assert sha256_file(path) == hashlib.sha256(payload).hexdigest()
    assert upload_checksums(path) == (
        hashlib.sha256(payload).hexdigest(),
        base64.b64encode(hashlib.md5(payload, usedforsecurity=False).digest()).decode(),
        len(payload),
    )
    assert path.read_bytes() == payload
