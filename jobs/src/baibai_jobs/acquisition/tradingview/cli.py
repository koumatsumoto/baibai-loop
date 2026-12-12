"""Explicit maintenance of retained TradingView receipts; no provider connection."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

from baibai_engine.data_collection.providers.tradingview.receipts import TradingViewReceiptError
from baibai_engine.storage.sqlite.source_cache.schema import SQLiteSchemaError
from baibai_jobs.maintenance.tradingview_capture import retain_capture


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="baibai-jobs tradingview-source")
    sub = parser.add_subparsers(dest="command", required=True)
    receive = sub.add_parser("receive", help="retain one explicitly captured native MCP result")
    receive.add_argument("--sqlite", type=Path, required=True)
    receive.add_argument("--capture", type=Path, required=True)
    return parser


def main(argv: list[str] | None = None, /) -> int:
    args = build_parser().parse_args(argv)
    try:
        result = retain_capture(args.sqlite, args.capture)
    except Exception as exc:
        # This imports a local capture. Do not echo its content or private path.
        category = (
            "storage"
            if isinstance(exc, (TradingViewReceiptError, SQLiteSchemaError, sqlite3.Error))
            else "internal"
        )
        print(f"TradingView receipt import failed; category={category}", file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
