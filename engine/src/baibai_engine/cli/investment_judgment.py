"""Research entry points: read discovery, assess evidence, and reuse domain calculators."""

from __future__ import annotations

import argparse
import importlib
import json
import sqlite3
import sys
from datetime import date, datetime
from pathlib import Path
from typing import cast

from pydantic import ValidationError

from baibai_engine.investment_judgment.workflow.discovery import (
    DISCOVERY_QUESTIONS,
    PriceCoordinateMinimum,
)
from baibai_engine.investment_judgment.workflow.selection import (
    ResearchRequest,
    validate_input_known_at,
)
from baibai_engine.investment_judgment.workflow.selection_query import (
    load_generated_selection_context,
)
from baibai_engine.primitives.time import JST
from baibai_engine.storage.filesystem import paths_refer_to_same_file
from baibai_engine.storage.paths import RUNS_DB_PATH
from baibai_engine.storage.sqlite.application.paths import database_path
from baibai_engine.storage.sqlite.machine_analysis import run_store_path

# 実行と help/手順書の検証は同じ委譲先をたどる。固定時計を受ける入口だけ now を渡す。
_DELEGATES = {
    "company-research": ("baibai_engine.cli.company_research", True),
    "market-context": ("baibai_engine.cli.market_assessment", True),
    "shared-context": ("baibai_engine.cli.shared_model_context", False),
    "calculate": ("baibai_engine.cli.assessment_calculation", False),
}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="baibai-engine investment-judgment")
    subparsers = parser.add_subparsers(dest="command", required=True)

    def delegate(name: str, description: str) -> None:
        module, _ = _DELEGATES[name]
        subparsers.add_parser(name, help=description, add_help=False).set_defaults(
            delegated_module=module
        )

    delegate("market-context", "explicit market judgment and saved history")
    delegate("company-research", "save/revisit partial company research")
    delegate("shared-context", "discover/read fixed shared model subjects")
    context_parser = subparsers.add_parser(
        "selection-context",
        help="read saved inputs for AI target selection",
        description=(
            "discover_new defaults to counts by question for JP and a page of candidates for US. "
            "US supports discover_new only. With --discovery-question universe, "
            "--ticker filters a pinned US selection. PBR and price coordinate options are JP-only."
        ),
        epilog=(
            "For a US stock: baibai-engine opportunity evidence --market US "
            "--generation-id ID --subject US_INSTRUMENT_ID"
        ),
    )
    context_parser.add_argument("--request", required=True)
    context_parser.add_argument(
        "--scope", required=True, choices=("discover_new", "specified_stocks", "review_positions")
    )
    context_parser.add_argument(
        "--market",
        choices=("JP", "US"),
        default="JP",
        help="market of the saved selection (default JP)",
    )
    context_parser.add_argument(
        "--ticker", action="append", default=[], help="JP code or exact US symbol (pinned universe)"
    )
    context_parser.add_argument(
        "--compare-ticker",
        action="append",
        default=[],
        help="read comparison models from the same generation without selecting them",
    )
    context_parser.add_argument("--research-asof", type=date.fromisoformat)
    context_parser.add_argument("--known-at", type=datetime.fromisoformat)
    context_parser.add_argument("--generation-id")
    context_parser.add_argument("--screening-selection-id")
    context_parser.add_argument(
        "--discovery-question",
        choices=(*DISCOVERY_QUESTIONS, "financial_only"),
        help="inspect a page of the fixed universe by question (financial_only: US only)",
    )
    context_parser.add_argument(
        "--reported-pbr-max",
        type=float,
        metavar="MULTIPLE",
        help="filter reported_assets by PBR calculated with an estimated book-equity denominator",
    )
    context_parser.add_argument(
        "--price-coordinate-min",
        nargs=4,
        metavar=("PATH", "VARIANT", "PRICE_GROUP", "VALUE"),
        help="compare an explicit saved price coordinate within the question; no default",
    )
    context_parser.add_argument(
        "--screening-page",
        type=int,
        default=0,
        help="zero-based discovery page; later pages require --screening-selection-id",
    )
    context_parser.add_argument(
        "--all-screening-rows",
        action="store_true",
        help="export all rows of the chosen saved discovery view locally; requires --out",
    )
    context_parser.add_argument("--db", type=Path)
    context_parser.add_argument("--runs-path", type=Path, default=RUNS_DB_PATH)
    context_parser.add_argument("--out", type=Path)
    delegate("calculate", "calculate draft numbers from typed inputs (JSON, no writes)")
    return parser


def main(argv: list[str] | None = None, *, now: datetime | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else list(argv)
    if arguments and (delegate := _DELEGATES.get(arguments[0])) is not None:
        module, receives_clock = delegate
        run = importlib.import_module(module).main
        # 子コマンドの終了コードは親のエラーに読み替えない。
        return cast(int, run(arguments[1:], now=now) if receives_clock else run(arguments[1:]))
    parser = build_parser()
    args = parser.parse_args(arguments)
    out = sys.stdout
    resolved_now = now or datetime.now(JST)
    try:
        is_us = args.market == "US"
        if args.all_screening_rows and args.out is None:
            raise ValueError("--all-screening-rows requires --out")
        if is_us and args.scope != "discover_new":
            raise ValueError("US selection-context supports discover_new only")
        if (
            args.market == "JP"
            and args.scope == "discover_new"
            and args.screening_page > 0
            and args.discovery_question is not None
            and args.screening_selection_id is None
        ):
            raise ValueError("pin --screening-selection-id for a later page")
        try:
            request = ResearchRequest(
                text=args.request,
                scope=args.scope,
                requested_tickers=() if is_us else tuple(args.ticker),
            )
        except ValidationError as error:
            parser.error(str(error))
        known_at = args.known_at or resolved_now
        validate_input_known_at(known_at, now=resolved_now)
        runs_path = run_store_path(args.runs_path)
        if args.out is not None and any(
            paths_refer_to_same_file(args.out, source)
            for source in (runs_path, database_path(args.db))
        ):
            raise ValueError("selection context export must not replace an input database")
        minimum = None
        if args.price_coordinate_min is not None:
            path_id, variant, group, raw = args.price_coordinate_min
            minimum = PriceCoordinateMinimum(path_id, variant, group, float(raw))
        payload = load_generated_selection_context(
            market=args.market,
            request=request,
            research_as_of=args.research_asof,
            generation_id=args.generation_id,
            screening_selection_id=args.screening_selection_id,
            known_at=known_at,
            runs_path=runs_path,
            db_path=args.db,
            comparison_tickers=tuple(args.compare_ticker),
            screening_page=args.screening_page,
            all_screening_rows=args.all_screening_rows,
            discovery_question=args.discovery_question,
            price_coordinate_min=minimum,
            reported_pbr_max=args.reported_pbr_max,
            us_inspection_symbols=tuple(args.ticker) if is_us else (),
        )
        content = (
            json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
            if args.all_screening_rows
            else json.dumps(payload, ensure_ascii=False, indent=2)
        ) + "\n"
        if args.out is not None:
            from baibai_engine.storage.filesystem import write_text_atomic

            try:
                write_text_atomic(args.out, content)
            except OSError as error:
                raise ValueError("could not confirm selection context export to --out") from error
        if args.all_screening_rows and payload["status"] == "ready":
            # Keep bulk data in the explicitly requested local file, not the conversation.
            rows = payload["subjects"] if is_us else payload["discovery"]["rows"]
            out.write(
                json.dumps(
                    {
                        "status": "ready",
                        "generation_id": payload["generation_id"],
                        "screening_selection_id": payload["screening_selection_id"],
                        "exported_rows": len(rows),
                        "output_file": str(args.out),
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
        else:
            out.write(content)
        return 3 if payload["status"] == "inputs_required" else 0
    except (ValueError, RuntimeError, OSError, sqlite3.Error) as error:
        out.write(
            json.dumps(
                {"status": "invalid_source", "reason": str(error)},
                ensure_ascii=False,
            )
            + "\n"
        )
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
