from __future__ import annotations

import os
from pathlib import Path
from tempfile import NamedTemporaryFile


def paths_refer_to_same_file(first: Path, second: Path) -> bool:
    """Compare absent paths as well as existing symlink/hardlink aliases."""
    return first.resolve() == second.resolve() or (
        first.exists() and second.exists() and first.samefile(second)
    )


def write_text_atomic(path: Path, content: str) -> None:
    """Write UTF-8 text through the shared atomic byte replacement."""
    write_bytes_atomic(path, content.encode("utf-8"))


def write_text_new(path: Path, content: str) -> None:
    """Create a UTF-8 export without replacing another file or following a symlink.

    Exclusive creation, not atomic replacement: a failed write may leave a partial
    new export. The caller's authoritative publication is independent of this copy.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as stream:
        stream.write(content)


def write_private_bytes_new(path: Path, content: bytes) -> None:
    """Create a private export without replacing an existing destination."""
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as stream:
        stream.write(content)


def write_bytes_atomic(path: Path, payload: bytes) -> None:
    """Replace ``path`` with ``payload`` in one visible step.

    A reader sees either the previous content or the complete new content,
    never a partially written payload.
    """

    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile("wb", delete=False, dir=path.parent) as temp:
        temp_path = Path(temp.name)
        try:
            temp.write(payload)
            temp.flush()
            os.fsync(temp.fileno())
        except BaseException:
            temp_path.unlink(missing_ok=True)
            raise

    try:
        temp_path.replace(path)
        fsync_directory(path.parent)
    except BaseException:
        temp_path.unlink(missing_ok=True)
        raise


def fsync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
