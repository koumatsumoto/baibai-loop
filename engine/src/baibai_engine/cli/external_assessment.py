"""保存した観測から外部評価を算出する。原本の再解析は指定した取得分に限る。"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

from baibai_engine.machine_analysis.generation.runners.external_assessment import (
    external_assessment,
)
from baibai_engine.storage.paths import MARKET_DB_PATH
from baibai_engine.storage.snapshots.objects import LakeCredentialError, LakeObjectError
from baibai_engine.storage.snapshots.reader import LakeReadError
from baibai_engine.storage.sqlite.source_cache.lake_origin import LakeStoreOriginError
from baibai_engine.storage.sqlite.source_cache.schema import SQLiteSchemaError

_READ_ERRORS = (
    ValueError,
    SQLiteSchemaError,
    OSError,
    sqlite3.Error,
    LakeCredentialError,
    LakeObjectError,
    LakeReadError,
    LakeStoreOriginError,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="baibai-engine external-assessment")
    commands = parser.add_subparsers(dest="command", required=True)
    rebuild = commands.add_parser(
        "rebuild-raw", help="reparse explicitly retained attempts in an existing market SQLite"
    )
    rebuild.add_argument("--db", type=Path, required=True)
    rebuild.add_argument("--attempt-id", action="append", required=True)
    show = commands.add_parser("show", help="read saved assessments without acquisition or writes")
    show.add_argument("--ticker", required=True)
    show.add_argument("--cutoff", required=True, type=datetime.fromisoformat)
    show.add_argument("--evaluated-at", type=datetime.fromisoformat)
    show.add_argument("--db", type=Path, default=MARKET_DB_PATH)
    show.add_argument(
        "--monex-eps-receipt-id", help="also read fiscal EPS from this exact retained Monex page"
    )
    for command in (show, rebuild):
        command.add_argument(
            "--mirror", type=Path, help="the mirror used to hydrate the fixed Market"
        )
        command.add_argument(
            "--bucket", help="read selected missing original objects from this bucket"
        )
    return parser


def main(argv: list[str] | None = None, /) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    args = build_parser().parse_args(arguments)
    if args.command == "rebuild-raw":
        from baibai_engine.machine_analysis.observations.external_assessments.rebuild import (
            rebuild_attempts,
        )

        try:
            rebuilt = rebuild_attempts(
                args.db, attempt_ids=args.attempt_id, mirror=args.mirror, bucket=args.bucket
            )
        except _READ_ERRORS:
            print("error: external assessment raw rebuild failed", file=sys.stderr)
            return 1
        print(json.dumps({"status": "rebuilt", "observations_rebuilt": rebuilt}, sort_keys=True))
        return 0
    try:
        result = external_assessment(
            args.db,
            ticker=args.ticker,
            cutoff=args.cutoff,
            evaluated_at=args.evaluated_at or args.cutoff,
        )
        if args.monex_eps_receipt_id is None:
            print(result.model_dump_json(indent=2))
        else:
            from baibai_engine.machine_analysis.observations.external_assessments import (
                monex_receipt,
            )

            selected = monex_receipt.read_monex_eps(
                args.db,
                receipt_id=args.monex_eps_receipt_id,
                ticker=args.ticker,
                cutoff=args.cutoff,
                mirror=args.mirror,
                bucket=args.bucket,
            )
            print(
                json.dumps(
                    {
                        **result.model_dump(mode="json"),
                        "selected_monex_eps_receipt": selected.model_dump(mode="json"),
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        return 0
    except _READ_ERRORS as error:
        print(f"error: external assessment read failed: {error}", file=sys.stderr)
        return 1
