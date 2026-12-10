"""調査対象の選定・企業評価の作業用CLI。

JSON is used for selection and context; authoring diagnostics
use YAML. Data failures exit 3, workspace drift/output collisions exit 4. The
read-only stock-assessment-evaluate and calculate commands retain their own exit codes.
"""

from __future__ import annotations

import argparse
import importlib
import json
import sqlite3
import sys
from dataclasses import asdict
from datetime import date, datetime
from pathlib import Path
from typing import TextIO, cast

import yaml
from pydantic import ValidationError

from baibai_engine.investment_judgment.workflow.discovery import (
    DISCOVERY_QUESTIONS,
    PriceCoordinateMinimum,
)
from baibai_engine.investment_judgment.workflow.operation.progress import AcquisitionRetryRequired
from baibai_engine.investment_judgment.workflow.operation.service import OperationConflictError
from baibai_engine.investment_judgment.workflow.selection import (
    GeneratedResearchSelectionDraft,
    ResearchRequest,
    validate_input_known_at,
)
from baibai_engine.investment_judgment.workflow.selection_query import (
    load_generated_selection_context,
)
from baibai_engine.investment_judgment.workflow.workspace import (
    PromoteBindingError,
    ResearchWorkspaceError,
    compute_status,
    prepare_selected_workspace,
    promote,
    resume_selected_workspace,
    scaffold_assessment,
    scaffold_review,
)
from baibai_engine.primitives.time import JST
from baibai_engine.storage.filesystem import paths_refer_to_same_file
from baibai_engine.storage.paths import (
    MARKET_DB_PATH,
    RUNS_DB_PATH,
)
from baibai_engine.storage.sqlite.application.paths import database_path
from baibai_engine.storage.sqlite.machine_analysis import run_store_path


def _emit(payload: object, out: TextIO) -> None:
    yaml.safe_dump(payload, out, sort_keys=False, allow_unicode=True, default_flow_style=False)


def _growth_display_periods(value: str) -> int | None:
    if value == "all":
        return None
    try:
        count = int(value)
        if count > 0:
            return count
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("use a positive period count or all")


# 実行と help/手順書の検証は同じ委譲先をたどる。固定時計を受ける入口だけ now を渡す。
_DELEGATES = {
    "company-research": ("baibai_engine.cli.company_research", True),
    "judgment-retrospective": ("baibai_engine.cli.judgment_retrospective", True),
    "market-context": ("baibai_engine.cli.market_assessment", True),
    "shared-context": ("baibai_engine.cli.shared_model_context", False),
    "calculate": ("baibai_engine.cli.assessment_calculation", False),
    "stock-assessment-evaluate": ("baibai_engine.cli.stock_assessment", True),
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
    delegate("judgment-retrospective", "compare a saved judgment with later evidence")
    delegate("shared-context", "discover/read fixed shared model subjects")
    context_parser = subparsers.add_parser(
        "selection-context", help="read saved inputs for AI target selection"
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
    context_parser.add_argument("--ticker", action="append", default=[])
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
        choices=tuple(DISCOVERY_QUESTIONS),
        help="inspect a finite page of the fixed universe for one economic question",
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
        help="zero-based page of the same discovery question",
    )
    context_parser.add_argument("--db", type=Path)
    context_parser.add_argument("--runs-path", type=Path, default=RUNS_DB_PATH)
    context_parser.add_argument("--out", type=Path)
    prepare_parser = subparsers.add_parser(
        "prepare", help="save selected Investment Judgment inputs or resume an Operation"
    )
    source_parser = prepare_parser.add_mutually_exclusive_group(required=True)
    source_parser.add_argument("--selection-file", type=Path)
    source_parser.add_argument("--operation-id")
    prepare_parser.add_argument("--db", type=Path)
    prepare_parser.add_argument("--workspace", required=True, type=Path)
    prepare_parser.add_argument("--runs-path", type=Path, default=RUNS_DB_PATH)
    prepare_parser.add_argument(
        "--company-growth-periods",
        type=_growth_display_periods,
        default=...,
        help=(
            "display latest N saved growth periods, or all; "
            "defaults to the existing workspace setting, or 12 for a new workspace; "
            "does not change saved inputs"
        ),
    )
    prepare_parser.add_argument(
        "--force", action="store_true", help="repair generated projections; retain authored drafts"
    )

    status_parser = subparsers.add_parser(
        "status", help="report workspace completion, drift, and the next command"
    )
    status_parser.add_argument("--workspace", required=True, type=Path)
    status_parser.add_argument("--db", type=Path)

    assessment_parser = subparsers.add_parser(
        "stock-assessment-scaffold", help="scaffold a Stock Assessment draft; preserve source dates"
    )
    assessment_parser.add_argument("--workspace", required=True, type=Path)
    assessment_parser.add_argument("--db", type=Path)
    assessment_parser.add_argument("--ticker", required=True)
    assessment_parser.add_argument("--sqlite-path", type=Path, default=MARKET_DB_PATH)
    assessment_parser.add_argument("--asof", required=True, type=date.fromisoformat)
    assessment_parser.add_argument("--out", type=Path)
    assessment_parser.add_argument("--force", action="store_true")
    seed = assessment_parser.add_mutually_exclusive_group()
    seed.add_argument("--from-assessment-id")
    seed.add_argument("--from-research-id")

    review_parser = subparsers.add_parser(
        "independent-review-scaffold", help="bind an independent Review to a stable Assessment"
    )
    review_parser.add_argument("--workspace", required=True, type=Path)
    review_parser.add_argument("--db", type=Path)
    review_parser.add_argument("--ticker", required=True)
    review_parser.add_argument("--force", action="store_true")

    delegate("stock-assessment-evaluate", "evaluate a Stock Assessment draft (read-only)")
    delegate("calculate", "calculate draft numbers from typed inputs (JSON, no writes)")
    promote_parser = subparsers.add_parser(
        "stock-assessment-promote", help="publish the immutable Stock Assessment/Review pair"
    )
    promote_parser.add_argument("--workspace", required=True, type=Path)
    promote_parser.add_argument("--ticker", required=True)
    promote_parser.add_argument("--db", type=Path)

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
        match args.command:
            case "selection-context":
                if args.market == "US" and (args.scope != "discover_new" or args.ticker):
                    raise ValueError("US selection-context supports discover_new without --ticker")
                try:
                    request = ResearchRequest(
                        text=args.request, scope=args.scope, requested_tickers=tuple(args.ticker)
                    )
                except ValidationError as error:
                    parser.error(str(error))
                known_at = args.known_at or resolved_now
                validate_input_known_at(known_at, now=resolved_now)
                if args.out is not None and any(
                    paths_refer_to_same_file(args.out, source)
                    for source in (run_store_path(args.runs_path), database_path(args.db))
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
                    runs_path=args.runs_path,
                    db_path=args.db,
                    comparison_tickers=tuple(args.compare_ticker),
                    screening_page=args.screening_page,
                    discovery_question=args.discovery_question,
                    price_coordinate_min=minimum,
                    reported_pbr_max=args.reported_pbr_max,
                )
                content = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
                if args.out is not None:
                    from baibai_engine.storage.filesystem import write_text_atomic

                    write_text_atomic(args.out, content)
                out.write(content)
                return 3 if payload["status"] == "inputs_required" else 0
            case "prepare":
                if args.selection_file is not None:
                    prepared = prepare_selected_workspace(
                        draft=GeneratedResearchSelectionDraft.model_validate_json(
                            args.selection_file.read_text(encoding="utf-8")
                        ),
                        db_path=args.db,
                        workspace=args.workspace,
                        runs_path=args.runs_path,
                        company_growth_periods=args.company_growth_periods,
                        now=resolved_now,
                        force=args.force,
                    )
                else:
                    prepared = resume_selected_workspace(
                        operation_id=args.operation_id,
                        db_path=args.db,
                        workspace=args.workspace,
                        now=resolved_now,
                        force=args.force,
                        company_growth_periods=args.company_growth_periods,
                    )
                result = asdict(prepared)
                result["workspace"] = str(prepared.workspace)
                out.write(json.dumps(result, ensure_ascii=False) + "\n")
            case "status":
                _emit(compute_status(args.workspace, db_path=args.db, now=resolved_now), out)
            case "stock-assessment-scaffold":
                _emit(
                    scaffold_assessment(
                        workspace=args.workspace,
                        ticker=args.ticker,
                        sqlite_path=args.sqlite_path,
                        as_of=args.asof,
                        retrieved_at=resolved_now,
                        db_path=args.db,
                        force=args.force,
                        from_assessment_id=args.from_assessment_id,
                        from_research_id=args.from_research_id,
                        out=args.out,
                    ),
                    out,
                )
            case "independent-review-scaffold":
                _emit(
                    scaffold_review(
                        workspace=args.workspace,
                        ticker=args.ticker,
                        db_path=args.db,
                        force=args.force,
                    ),
                    out,
                )
            case "stock-assessment-promote":
                _emit(
                    asdict(
                        promote(
                            workspace=args.workspace,
                            ticker=args.ticker,
                            db_path=args.db,
                            now=resolved_now,
                        )
                    ),
                    out,
                )
            case _:  # pragma: no cover - argparse enforces the command set
                raise AssertionError(f"unreachable command: {args.command!r}")
    except AcquisitionRetryRequired as error:
        out.write(
            json.dumps({"status": "acquisition_retry_required", "tickers": error.tickers}) + "\n"
        )
        return 3
    except OperationConflictError as error:
        print(f"error: {error}", file=sys.stderr)
        return 4
    except ValidationError as error:
        print(f"error: {error}", file=sys.stderr)
        return 4 if args.command == "prepare" else 3
    except PromoteBindingError as error:
        _emit(
            {
                "status": "published_binding_unconfirmed",
                "operation_id": error.operation_id,
                "operation_status": error.operation_status,
                **asdict(error.published),
            },
            out,
        )
        print(
            f"error: Reviewed Assessment saved; Operation binding unconfirmed: {error}",
            file=sys.stderr,
        )
        return error.exit_code
    except ResearchWorkspaceError as error:
        print(f"error: {error}", file=sys.stderr)
        return error.exit_code
    except (ValueError, RuntimeError, OSError, sqlite3.Error) as error:
        out.write(
            json.dumps(
                {"status": "invalid_source", "operation_id": None, "reason": str(error)},
                ensure_ascii=False,
            )
            + "\n"
        )
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
