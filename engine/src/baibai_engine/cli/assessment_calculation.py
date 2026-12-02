"""投資判断で明示した仮定の算術。入力ファイルからJSONを返し、判断や保存はしない。"""

from __future__ import annotations

import argparse
import json
import sys
from decimal import DecimalException
from pathlib import Path

from baibai_engine.investment_judgment.draft_files import parse_authored_yaml
from baibai_engine.investment_judgment.stock_assessment.calculation import (
    CalculationInput,
    calculate,
)
from baibai_engine.investment_judgment.stock_assessment.cash_share_cb import (
    CashShareCBInput,
    calculate_cash_share_cb,
)
from baibai_engine.investment_judgment.stock_assessment.earnings_sensitivity import (
    EarningsSensitivityInput,
    calculate_earnings_sensitivity,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="baibai-engine investment-judgment calculate")
    parser.add_argument(
        "inputs",
        nargs="?",
        type=Path,
        help="Snapshot, ratio definitions without value, and optional Valuation (YAML/JSON)",
    )
    parser.add_argument(
        "--cash-share-cb",
        type=Path,
        help="Read-only face-cash plus excess-share CB scenario (YAML/JSON)",
    )
    parser.add_argument(
        "--earnings-sensitivity",
        type=Path,
        help="Pretax profit excluding specified nonrecurring effects (JPY/USD, YAML/JSON)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    paths = (args.inputs, args.cash_share_cb, args.earnings_sensitivity)
    if sum(path is not None for path in paths) != 1:
        print(
            "error: supply exactly one of inputs, --cash-share-cb or --earnings-sensitivity",
            file=sys.stderr,
        )
        return 2
    try:
        path = next(path for path in paths if path is not None)
        raw = parse_authored_yaml(path.read_text(encoding="utf-8"), label="calculation inputs")
        if args.earnings_sensitivity is not None:
            result = calculate_earnings_sensitivity(EarningsSensitivityInput.model_validate(raw))
        elif args.cash_share_cb is not None:
            result = calculate_cash_share_cb(CashShareCBInput.model_validate(raw))
        else:
            result = calculate(CalculationInput.model_validate(raw))
        encoded = json.dumps(result, ensure_ascii=False, allow_nan=False, indent=2)
    except (OSError, ValueError, DecimalException, OverflowError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(encoded)
    return 0
