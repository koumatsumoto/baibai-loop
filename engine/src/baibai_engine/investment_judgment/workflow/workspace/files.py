"""workspaceのファイル読取・書込と共通エラー。"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date
from pathlib import Path
from stat import S_ISREG

import yaml

from baibai_engine.primitives.json import canonical_json
from baibai_engine.primitives.yaml import strict_safe_load
from baibai_engine.storage.filesystem import write_text_atomic


class ResearchWorkspaceError(Exception):
    """Base error carrying the CLI exit code for the failure class."""

    exit_code = 3


class ResearchWorkspaceDataError(ResearchWorkspaceError):
    """Missing source / schema / hash makes the request unprocessable."""

    exit_code = 3


class ResearchWorkspaceConflictError(ResearchWorkspaceError):
    """Output collision, input hash drift, or path-confinement violation."""

    exit_code = 4


def _dump_yaml(payload: object) -> str:
    return yaml.safe_dump(payload, sort_keys=False, allow_unicode=True, default_flow_style=False)


def _write_workspace_file(path: Path, payload: object, *, keep_identical: bool = False) -> None:
    text = _dump_yaml(payload)
    if keep_identical:
        expected = text.encode("utf-8")
        try:
            info = path.lstat()
            if S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size == len(expected):
                with path.open("rb") as stream:
                    if stream.read(len(expected) + 1) == expected:
                        return
        except OSError:
            pass  # 読めない生成物は従来どおり原子的に置き換える。
    write_text_atomic(path, text)


def _load_mapping(path: Path, *, label: str) -> dict[str, object]:
    if not path.exists():
        raise ResearchWorkspaceDataError(f"{label} not found: {path}")
    try:
        raw = strict_safe_load(path.read_text(encoding="utf-8"))
    except (yaml.YAMLError, ValueError):
        # Parser diagnostics can include private material from a workspace file.
        raise ValueError(f"invalid {label} YAML: {path}") from None
    if not isinstance(raw, Mapping):
        raise ResearchWorkspaceDataError(f"{label} root must be a mapping: {path}")
    return dict(raw)


def _matches_domain_inputs(path: Path, expected: object) -> bool:
    actual = _load_mapping(path, label="domain inputs")
    try:
        content = canonical_json(actual)
    except (TypeError, ValueError):
        return False  # A YAML-only value cannot be the JSON projection.
    return content == canonical_json(expected)


def _nonempty_string(value: object, *, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ResearchWorkspaceDataError(f"{label} must be a non-empty string")
    return value


def _parse_date(value: str, *, label: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as error:
        raise ResearchWorkspaceDataError(f"invalid {label}: {value}") from error
