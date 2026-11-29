"""Optional private CLI export is separate from an App commit."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from baibai_engine.storage.filesystem import paths_refer_to_same_file, write_text_new
from baibai_engine.storage.sqlite.application.paths import database_path


class OutputConflictError(ValueError):
    """The optional export target cannot be used without risking another file."""


def check_output_target(output: Path | None, db: Path | None) -> None:
    if output is None:
        return
    if output.exists() or output.is_symlink():
        raise OutputConflictError(f"output already exists: {output}")
    if paths_refer_to_same_file(output, database_path(db)):
        raise OutputConflictError("output must be separate from the application database")


def emit_record(payload: object, *, output: Path | None, saved: dict[str, object] | None) -> int:
    content = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    if output is not None:
        try:
            write_text_new(output, content)
        except OSError as error:
            if saved is None:
                if isinstance(error, FileExistsError):
                    raise OutputConflictError(f"output already exists: {output}") from error
                raise
            # Export failure cannot roll back a committed App record.
            print(
                "error: record saved; output export failed; use get with the returned reference",
                file=sys.stderr,
            )
            print(
                json.dumps(
                    {
                        "status": "saved_output_failed",
                        "reference": saved["reference"],
                        "recorded_at": saved["recorded_at"],
                    },
                    ensure_ascii=False,
                )
            )
            return 4 if isinstance(error, FileExistsError) else 3
    sys.stdout.write(content)
    return 0
