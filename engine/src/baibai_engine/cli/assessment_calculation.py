"""投資判断で明示した仮定の算術。入力ファイルからJSONを返し、判断や保存はしない。"""

from __future__ import annotations

import argparse
import json
import sys
from decimal import Decimal, DecimalException, localcontext
from pathlib import Path

from pydantic import ValidationError

from baibai_engine.investment_judgment.draft_files import parse_authored_yaml
from baibai_engine.investment_judgment.stock_assessment.calculation import (
    CalculationInput,
    calculate,
)
from baibai_engine.investment_judgment.stock_assessment.capital_replacement import (
    CapitalReplacementInput,
    HoldingCashInput,
    calculate_capital_replacement,
    calculate_holding_cash,
)
from baibai_engine.investment_judgment.stock_assessment.cash_share_cb import (
    CashShareCBInput,
    calculate_cash_share_cb,
)
from baibai_engine.investment_judgment.stock_assessment.earnings_sensitivity import (
    EarningsSensitivityInput,
    calculate_earnings_sensitivity,
)
from baibai_engine.investment_judgment.stock_assessment.owner_cash_sensitivity import (
    OwnerCashSensitivityInput,
    calculate_owner_cash_sensitivity,
)
from baibai_engine.investment_judgment.stock_assessment.owner_cash_stress_comparison import (
    OwnerCashStressComparisonInput,
    compare_owner_cash_stresses,
)
from baibai_engine.investment_judgment.stock_assessment.scenario import (
    d0_yen_cash_sensitivity,
    proportional_fee_factors,
)
from baibai_engine.opportunities.model import OpportunityAssessment, ReviewedOpportunity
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
        "--owner-cash-sensitivity",
        type=Path,
        help="Read-only explicit owner cash valuation and reverse requirement (JPY/USD, YAML/JSON)",
    )
    parser.add_argument(
        "--owner-cash-stress-comparison",
        type=Path,
        help="Compare common owner-cash stresses on reference cases (JPY/USD, YAML/JSON)",
    )
    parser.add_argument(
        "--holding-cash",
        type=Path,
        help="Read-only comparison of one reviewed holding and cash (YAML/JSON)",
    )
    parser.add_argument(
        "--capital-replacement",
        type=Path,
        help="Read-only comparison of holding, cash, and a specified replacement (YAML/JSON)",
    )
    parser.add_argument(
        "--opportunity-fees",
        nargs=3,
        metavar=("ASSESSMENT_JSON", "ENTRY_BPS", "TERMINAL_SALE_BPS"),
        help="Hypothetical fees on an authored or exact reviewed assessment (JPY/USD, before tax)",
    )
    parser.add_argument(
        "--hypothetical-d0-entry-price",
        metavar="PRICE",
        help="Compare a hypothetical entry in the same currency and horizon without distributions",
    )
    parser.add_argument(
        "--target-d0-return-fraction",
        metavar="FRACTION",
        help="Maximum price per scenario at an explicit return, excluding distributions",
    )
    parser.add_argument(
        "--cash-period-return-fraction",
        metavar="FRACTION",
        help="Minimum terminal price to match an explicit cash period return (pretax)",
    )
    parser.add_argument(
        "--yen-cash-period-return-fraction",
        metavar="FRACTION",
        help="D0 comparison to explicitly assumed JPY cash period return (US/USD only)",
    )
    parser.add_argument(
        "--effective-jpy-per-usd-exit-entry-ratio",
        metavar="RATIO",
        help="Hypothetical effective exit/entry JPY per USD rates, not an FX forecast",
    )
    return parser


def _opportunity_fees(
    path: Path,
    entry_bps: str,
    terminal_sale_bps: str,
    *,
    hypothetical_d0_entry_price: str | None = None,
    target_d0_return_fraction: str | None = None,
    cash_period_return_fraction: str | None = None,
    yen_cash_period_return_fraction: str | None = None,
    effective_jpy_per_usd_exit_entry_ratio: str | None = None,
) -> dict[str, object]:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        raise ValueError("could not read assessment JSON") from None
    raw = json.loads(text, object_pairs_hook=unique_json_object)
    reviewed_id = None
    try:
        if isinstance(raw, dict) and ("review" in raw or "assessment" in raw):
            reviewed = ReviewedOpportunity.model_validate(raw)
            assessment = reviewed.assessment
            reviewed_id = reviewed.assessment_id
        else:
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
    hypothetical = (
        finite_decimal(hypothetical_d0_entry_price)
        if hypothetical_d0_entry_price is not None
        else None
    )
    if hypothetical is not None and hypothetical <= 0:
        raise ValueError("hypothetical D0 entry price must be positive")
    target = (
        finite_decimal(target_d0_return_fraction) if target_d0_return_fraction is not None else None
    )
    if target is not None and target <= -1:
        raise ValueError("target D0 return fraction must be greater than -1")
    cash_return = (
        finite_decimal(cash_period_return_fraction)
        if cash_period_return_fraction is not None
        else None
    )
    if cash_return is not None and cash_return <= -1:
        raise ValueError("cash period return fraction must be greater than -1")
    yen_cash_return = (
        finite_decimal(yen_cash_period_return_fraction)
        if yen_cash_period_return_fraction is not None
        else None
    )
    fx_ratio = (
        finite_decimal(effective_jpy_per_usd_exit_entry_ratio)
        if effective_jpy_per_usd_exit_entry_ratio is not None
        else None
    )
    if yen_cash_return is not None and (assessment.market != "US" or assessment.currency != "USD"):
        raise ValueError("yen cash FX comparison requires a US assessment in USD")
    if yen_cash_return is not None and yen_cash_return <= -1:
        raise ValueError("yen cash period return fraction must be greater than -1")
    if fx_ratio is not None and (yen_cash_return is None or fx_ratio <= 0):
        raise ValueError(
            "effective JPY per USD exit/entry ratio requires yen cash and must be positive"
        )
    scenarios: list[dict[str, object]] = []
    with localcontext() as arithmetic:
        arithmetic.prec = 50
        entry_factor, sale_factor = proportional_fee_factors(entry, sale)
        outlay = assessment.quote_price * entry_factor
        hypothetical_outlay = hypothetical * entry_factor if hypothetical is not None else None
        cash_terminal = outlay * (1 + cash_return) if cash_return is not None else None
        for case in assessment.scenarios:
            net_sale = case.terminal_value * sale_factor
            proceeds = net_sale + case.distributions
            row: dict[str, object] = {
                **case.model_dump(mode="json", exclude={"probability"}),
                "return_fraction_after_fees": str((proceeds - outlay) / outlay),
                "break_even_entry_price": str(proceeds / entry_factor),
            }
            if hypothetical_outlay is not None:
                row["hypothetical_d0_return_fraction_after_fees"] = str(
                    (net_sale - hypothetical_outlay) / hypothetical_outlay
                )
            if target is not None:
                # D0 deliberately excludes even an authored conditional distribution.
                row["target_d0_entry_price_max"] = str(net_sale / (entry_factor * (1 + target)))
            if cash_terminal is not None:
                # Same initial outlay and authored distributions, without reinvestment.
                # No sale proceeds are required if distributions alone cover the cash alternative.
                row["minimum_terminal_price_to_match_cash"] = str(
                    max(Decimal(0), (cash_terminal - case.distributions) / sale_factor)
                )
            if yen_cash_return is not None:
                # Fixed USD entry and D0 sale only. The explicit rate ratio
                # may include FX costs; do not convert interim distributions.
                minimum_ratio, yen_return = d0_yen_cash_sensitivity(
                    base_net_usd=outlay,
                    terminal_net_usd=net_sale,
                    yen_cash_period_return=yen_cash_return,
                    effective_jpy_per_usd_ratio=fx_ratio,
                )
                row["minimum_effective_jpy_per_usd_exit_entry_ratio_to_match_yen_cash"] = (
                    str(minimum_ratio) if minimum_ratio is not None else None
                )
                if yen_return is not None:
                    row["d0_yen_return_fraction_after_fees"] = str(yen_return)
                    row["d0_yen_return_fraction_vs_cash"] = str(yen_return - yen_cash_return)
                if fx_ratio is not None:
                    row["maximum_d0_entry_price_to_match_yen_cash_usd"] = str(
                        net_sale * fx_ratio / (entry_factor * (1 + yen_cash_return))
                    )
            scenarios.append(row)
    result: dict[str, object] = {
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
    if hypothetical is not None:
        result["hypothetical_d0_entry_price"] = str(hypothetical)
        result["hypothetical_distributions_per_share"] = "0"
    if reviewed_id is not None:
        result["assessment_id"] = reviewed_id
    if target is not None:
        result["target_d0_return_fraction"] = str(target)
        result["target_d0_distributions_per_share"] = "0"
    if cash_return is not None:
        result["cash_period_return_fraction"] = str(cash_return)
    if yen_cash_return is not None:
        result["yen_cash_period_return_fraction"] = str(yen_cash_return)
        result["yen_cash_d0_distributions_per_share"] = "0"
    if fx_ratio is not None:
        result["effective_jpy_per_usd_exit_entry_ratio"] = str(fx_ratio)
    return result


def _read_reviewed(path: Path) -> ReviewedOpportunity:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_json_object)
        return ReviewedOpportunity.model_validate(raw)
    except (OSError, ValueError):
        raise ValueError("could not read an exact reviewed assessment JSON") from None


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    paths = (
        args.inputs,
        args.cash_share_cb,
        args.earnings_sensitivity,
        args.owner_cash_sensitivity,
        args.owner_cash_stress_comparison,
        args.holding_cash,
        args.capital_replacement,
    )
    fees = args.opportunity_fees
    hypothetical = args.hypothetical_d0_entry_price
    target = args.target_d0_return_fraction
    cash_return = args.cash_period_return_fraction
    yen_cash_return = args.yen_cash_period_return_fraction
    fx_ratio = args.effective_jpy_per_usd_exit_entry_ratio
    if target is not None and fees is None:
        print("error: --target-d0-return-fraction requires --opportunity-fees", file=sys.stderr)
        return 2
    if hypothetical is not None and fees is None:
        print("error: --hypothetical-d0-entry-price requires --opportunity-fees", file=sys.stderr)
        return 2
    if cash_return is not None and fees is None:
        print("error: --cash-period-return-fraction requires --opportunity-fees", file=sys.stderr)
        return 2
    if yen_cash_return is not None and fees is None:
        print(
            "error: --yen-cash-period-return-fraction requires --opportunity-fees", file=sys.stderr
        )
        return 2
    if fx_ratio is not None and yen_cash_return is None:
        print(
            "error: --effective-jpy-per-usd-exit-entry-ratio requires "
            "--yen-cash-period-return-fraction",
            file=sys.stderr,
        )
        return 2
    if sum(path is not None for path in (*paths, fees)) != 1:
        print(
            "error: supply exactly one of inputs, --cash-share-cb, --earnings-sensitivity "
            "or --owner-cash-sensitivity or --owner-cash-stress-comparison "
            "or --holding-cash or --capital-replacement or --opportunity-fees",
            file=sys.stderr,
        )
        return 2
    try:
        if fees is not None:
            path_text, entry, terminal_sale = fees
            result = _opportunity_fees(
                Path(path_text),
                entry,
                terminal_sale,
                hypothetical_d0_entry_price=hypothetical,
                target_d0_return_fraction=target,
                cash_period_return_fraction=cash_return,
                yen_cash_period_return_fraction=yen_cash_return,
                effective_jpy_per_usd_exit_entry_ratio=fx_ratio,
            )
        else:
            path = next(path for path in paths if path is not None)
            raw = parse_authored_yaml(path.read_text(encoding="utf-8"), label="calculation inputs")
            if args.earnings_sensitivity is not None:
                result = calculate_earnings_sensitivity(
                    EarningsSensitivityInput.model_validate(raw)
                )
            elif args.holding_cash is not None:
                hold_terms = HoldingCashInput.model_validate(raw)
                holding = _read_reviewed(path.parent / hold_terms.holding_reviewed)
                result = calculate_holding_cash(hold_terms, holding)
            elif args.capital_replacement is not None:
                terms = CapitalReplacementInput.model_validate(raw)
                holding = _read_reviewed(path.parent / terms.holding_reviewed)
                replacement = _read_reviewed(path.parent / terms.replacement_reviewed)
                result = calculate_capital_replacement(terms, holding, replacement)
            elif args.owner_cash_stress_comparison is not None:
                try:
                    result = compare_owner_cash_stresses(
                        OwnerCashStressComparisonInput.model_validate(raw)
                    )
                except ValidationError as error:
                    # The input can contain private reviewed reports. Preserve
                    # fixed comparison-rule messages, not raw field values.
                    reason = next(
                        (
                            item["msg"]
                            for item in error.errors(
                                include_input=False, include_context=False, include_url=False
                            )
                            if not item["loc"] and item["type"] == "value_error"
                        ),
                        "invalid owner-cash stress comparison input",
                    )
                    raise ValueError(reason) from None
            elif args.owner_cash_sensitivity is not None:
                result = calculate_owner_cash_sensitivity(
                    OwnerCashSensitivityInput.model_validate(raw)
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
