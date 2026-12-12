"""lake export工程でobjectの同一性検証に使うdigestを産む。"""

from __future__ import annotations

import base64
import hashlib
from collections.abc import Callable
from io import BufferedReader
from pathlib import Path


def sha256_file(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def upload_checksums(path: Path) -> tuple[str, str, int]:
    """Read a sealed file once for SHA-256, base64 Content-MD5 and transferred bytes."""
    with path.open("rb") as source:
        return stream_checksums(source)


def stream_checksums(
    source: BufferedReader, *, copy_to: Callable[[memoryview[int]], int] | None = None
) -> tuple[str, str, int]:
    """When sealing an upload, hash and copy the same bytes in one pass."""
    sha = hashlib.sha256()
    md5 = hashlib.md5(usedforsecurity=False)
    size = 0
    buffer = memoryview(bytearray(256 * 1024))
    while count := source.readinto(buffer):
        chunk = buffer[:count]
        if copy_to is not None and copy_to(chunk) != count:
            raise OSError("incomplete snapshot copy")
        sha.update(chunk)
        md5.update(chunk)
        size += count
    return sha.hexdigest(), base64.b64encode(md5.digest()).decode(), size
