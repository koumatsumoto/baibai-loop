"""Read-only validation of collected economic source payloads and metadata."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import zlib
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from baibai_engine.data_collection.receipts.native_sources import store as economic_store
from baibai_engine.data_collection.receipts.native_sources.records import (
    decode_records as decode_economic_source_records,
)

MAX_RENDERED_VIOLATIONS = 100


@dataclass(frozen=True, slots=True)
class ValidationReport:
    schema_version: int
    source_records: int
    source_documents: int
    source_runs: int
    violation_count: int
    violations: tuple[str, ...]

    @property
    def valid(self) -> bool:
        return self.violation_count == 0


def validate_store(database: Path) -> ValidationReport:
    """Check source payload counts and document metadata without L2 interpretation."""
    violations: list[str] = []
    violation_count = 0

    def record(row: sqlite3.Row, message: str) -> None:
        nonlocal violation_count
        violation_count += 1
        if len(violations) < MAX_RENDERED_VIOLATIONS:
            identity = f"{row['source_id']} {row['receipt_key']} fetched {row['fetched_at']}"
            violations.append(f"{identity}: {message}")

    with closing(economic_store.open_read_only_connection(database)) as connection:
        economic_store.validate_current_schema(connection)
        source_records = 0
        for row in connection.execute(
            "SELECT source_id, observed_at AS receipt_key, fetched_at, record_count, payload "
            "FROM economic_source_records ORDER BY source_id, observed_at, fetched_at"
        ):
            source_records += 1
            try:
                native = decode_economic_source_records(row["payload"])
            except (OSError, EOFError, ValueError, zlib.error):
                record(row, "native payload cannot be decoded")
                continue
            if len(native) != row["record_count"]:
                record(row, "native record count differs from the payload")
        source_documents = 0
        for row in connection.execute(
            "SELECT source_id, request_key AS receipt_key, fetched_at, metadata "
            "FROM economic_source_documents ORDER BY source_id, request_key, fetched_at"
        ):
            source_documents += 1
            try:
                metadata = json.loads(str(row["metadata"]))
            except (TypeError, ValueError):
                metadata = None
            if not isinstance(metadata, dict):
                record(row, "document metadata is not a JSON object")
        source_runs = economic_store.row_count(connection, "economic_source_runs")

    return ValidationReport(
        schema_version=economic_store.SQLITE_SCHEMA_VERSION,
        source_records=source_records,
        source_documents=source_documents,
        source_runs=source_runs,
        violation_count=violation_count,
        violations=tuple(violations),
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="baibai-jobs validate-market-context-stores",
        description="validate collected economic source payloads and record counts",
    )
    parser.add_argument("--db", type=Path, default=economic_store.DEFAULT_DB_PATH)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        report = validate_store(args.db)
    except (economic_store.EconomicSchemaError, OSError, sqlite3.Error, ValueError) as exc:
        print(f"error: unable to validate economic source store {args.db}: {exc}", file=sys.stderr)
        return 1
    return _render_store_report(report)


def _render_store_report(report: ValidationReport) -> int:
    if report.valid:
        print(
            f"ok: schema v{report.schema_version}; {report.source_records} native records; "
            f"{report.source_documents} documents; {report.source_runs} source runs",
            flush=True,
        )
        return 0
    print(
        f"error: {report.violation_count} economic source store contract violations "
        f"across {report.source_records} native records, "
        f"{report.source_documents} documents and {report.source_runs} source runs",
        file=sys.stderr,
    )
    for violation in report.violations:
        print(f"- {violation}", file=sys.stderr)
    if report.violation_count > len(report.violations):
        print(
            f"- ... {report.violation_count - len(report.violations)} more",
            file=sys.stderr,
        )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
