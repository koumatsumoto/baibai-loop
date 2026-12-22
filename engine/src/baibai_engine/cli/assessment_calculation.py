"""投資判断で明示した仮定の算術。入力ファイルからJSONを返し、判断や保存はしない。"""

from __future__ import annotations

import argparse
import json
import sys
from decimal import DecimalException, localcontext
from pathlib import Path

from pydantic import ValidationError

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
from baibai_engine.investment_judgment.stock_assessment.scenario import proportional_fee_factors
from baibai_engine.opportunities.model import OpportunityAssessment
from baibai_engine.primitives.json import unique_json_object
from baibai_engine.primitives.numbers import finite_decimal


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
    parser.add_argument(
        "--opportunity-fees",
        nargs=3,
        metavar=("ASSESSMENT_JSON", "ENTRY_BPS", "TERMINAL_SALE_BPS"),
        help="Hypothetical proportional fees for each authored scenario (JPY/USD, before tax)",
    )
    return parser


def _opportunity_fees(path: Path, entry_bps: str, terminal_sale_bps: str) -> dict[str, object]:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        raise ValueError("could not read assessment JSON") from None
    raw = json.loads(text, object_pairs_hook=unique_json_object)
    try:
        assessment = OpportunityAssessment.model_validate(raw)
    except ValidationError as error:
        # Cross-field rules use fixed model messages; field errors may contain raw input.
        reason = next(
            (
                item["msg"]
                for item in error.errors(
                    include_input=False, include_context=False, include_url=False
                )
                if not item["loc"] and item["type"] == "value_error"
            ),
            "invalid opportunity assessment; check it with opportunity draft",
        )
        raise ValueError(reason) from None

    entry, sale = finite_decimal(entry_bps), finite_decimal(terminal_sale_bps)
    scenarios: list[dict[str, object]] = []
    with localcontext() as arithmetic:
        arithmetic.prec = 50
        entry_factor, sale_factor = proportional_fee_factors(entry, sale)
        outlay = assessment.quote_price * entry_factor
        for case in assessment.scenarios:
            proceeds = case.terminal_value * sale_factor + case.distributions
            scenarios.append(
                {
                    **case.model_dump(mode="json", exclude={"probability"}),
                    "return_fraction_after_fees": str((proceeds - outlay) / outlay),
                    "break_even_entry_price": str(proceeds / entry_factor),
                }
            )
    return {
        **assessment.model_dump(
            mode="json",
            include={
                "market",
                "ticker",
                "share_class",
                "currency",
                "as_of",
                "quote_date",
                "quote_price",
                "horizon_end",
            },
        ),
        "basis": "hypothetical_proportional_fees_pretax_no_reinvestment",
        "entry_fee_bps": str(entry),
        "terminal_sale_fee_bps": str(sale),
        "scenarios": scenarios,
    }


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    paths = (args.inputs, args.cash_share_cb, args.earnings_sensitivity)
    fees = args.opportunity_fees
    if sum(path is not None for path in (*paths, fees)) != 1:
        print(
            "error: supply exactly one of inputs, --cash-share-cb, --earnings-sensitivity "
            "or --opportunity-fees",
            file=sys.stderr,
        )
        return 2
    try:
        if fees is not None:
            path_text, entry, terminal_sale = fees
            result = _opportunity_fees(Path(path_text), entry, terminal_sale)
        else:
            path = next(path for path in paths if path is not None)
            raw = parse_authored_yaml(path.read_text(encoding="utf-8"), label="calculation inputs")
            if args.earnings_sensitivity is not None:
                result = calculate_earnings_sensitivity(
                    EarningsSensitivityInput.model_validate(raw)
                )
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
