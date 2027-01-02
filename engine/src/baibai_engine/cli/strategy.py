"""Prepare a private, fixed Strategy input and its comparison without live IO."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import date, datetime
from pathlib import Path

from baibai_engine.primitives.json import encode_json, unique_json_object
from baibai_engine.storage.filesystem import write_private_bytes_new
from baibai_engine.strategy_lab.comparison import StrategyCost, StrategyProposal, compare_strategy
from baibai_engine.strategy_lab.definition import (
    current_strategy_map,
    initial_research_proposal,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="baibai-engine strategy")
    commands = parser.add_subparsers(dest="command", required=True)
    bind = commands.add_parser(
        "bind",
        help="bind an explicitly reviewed scenario set from retained source and serving bytes",
    )
    bind.add_argument("--reviewed-source", type=Path, required=True)
    bind.add_argument("--serving-source", type=Path, required=True)
    bind.add_argument("--bindings", type=Path, required=True, help="private StrategyBindingPlan")
    bind.add_argument("--out", type=Path, required=True, help="new private input outside Git")
    observe = commands.add_parser(
        "observe-market", help="reduce the fixed economic copy into market observations"
    )
    observe.add_argument("--db", required=True, type=Path)
    observe.add_argument("--asof", required=True, type=date.fromisoformat)
    observe.add_argument(
        "--out", required=True, type=Path, help="new private observation outside Git"
    )
    cost = commands.add_parser(
        "price-cost", help="read-only fee and downside comparison on a fixed price observation"
    )
    cost.add_argument(
        "--input", type=Path, required=True, help="fixed private HistoricalPriceInput JSON"
    )
    cost.add_argument(
        "--buy-fraction", required=True, help="proportional buy cost (0.003 means 0.3%%)"
    )
    cost.add_argument(
        "--sell-fraction", required=True, help="proportional sale cost (0.003 means 0.3%%)"
    )
    build = commands.add_parser(
        "build", help="compare a proposed rule and create a private artifact"
    )
    base = build.add_mutually_exclusive_group(required=True)
    base.add_argument("--input", type=Path, help="validated private StrategyInput")
    base.add_argument(
        "--base-artifact",
        type=Path,
        help="current-schema private artifact; preserve comparisons and refresh the current map",
    )
    build.add_argument("--proposal", type=Path, help="explicit finite StrategyProposal JSON")
    build.add_argument(
        "--discovery-input", type=Path, help="fixed private DiscoveryMethodInput JSON"
    )
    build.add_argument(
        "--price-observation-input", type=Path, help="fixed private HistoricalPriceInput JSON"
    )
    build.add_argument(
        "--price-cash-assumptions",
        type=Path,
        help="explicit assumptions for a new cash benchmark on the same fixed price input",
    )
    build.add_argument(
        "--price-cash-review",
        type=Path,
        help="add only the new comparison-bound review to a private base artifact",
    )
    build.add_argument("--yen-cash-input", type=Path, help="fixed private YenCashInput JSON")
    build.add_argument(
        "--market-observation", type=Path, help="fixed private MarketObservation JSON"
    )
    build.add_argument(
        "--market-context-db", type=Path, help="fixed App copy with a reviewed market judgment"
    )
    build.add_argument("--market-context-asof", type=date.fromisoformat)
    build.add_argument("--market-context-known-at", type=datetime.fromisoformat)
    build.add_argument(
        "--reviews", type=Path, help="authored comparison-bound StrategyReviews JSON"
    )
    build.add_argument("--out", required=True, type=Path, help="new private artifact outside Git")
    return parser


def _require_private_output(path: Path) -> None:
    # The source checkout is public; private inputs and artifacts must stay outside Git.
    if any((parent / ".git").exists() for parent in path.resolve().parents):
        raise ValueError("strategy output destination must be outside Git")
    if path.exists():
        raise FileExistsError("strategy output already exists")


def _bind(args: argparse.Namespace) -> None:
    from baibai_engine.strategy_lab.source import bind_strategy_input, read_strategy_binding_plan

    plan = read_strategy_binding_plan(args.bindings)
    fixed = bind_strategy_input(
        args.reviewed_source.read_bytes(),
        args.serving_source.read_bytes(),
        receipt=plan.receipt,
        scope=plan.scope,
        role_bindings=plan.role_bindings,
    )
    write_private_bytes_new(args.out, encode_json(fixed.model_dump(mode="json")).encode())


def _observe_market(args: argparse.Namespace) -> None:
    from baibai_engine.strategy_lab.market_observation import read_market_observation

    observation = read_market_observation(args.db, as_of=args.asof)
    write_private_bytes_new(args.out, encode_json(observation.model_dump(mode="json")).encode())


def _build(args: argparse.Namespace) -> None:
    from baibai_engine.strategy_lab.artifact import (
        StrategyReviews,
        TrialReview,
        artifact_bytes,
        build_strategy_artifact,
        decode_artifact,
    )
    from baibai_engine.strategy_lab.discovery_method import DiscoveryMethodInput
    from baibai_engine.strategy_lab.historical_price import (
        HistoricalPriceCashAssumptions,
        read_historical_price_input,
    )
    from baibai_engine.strategy_lab.market_observation import read_market_observation_input
    from baibai_engine.strategy_lab.source import read_strategy_input
    from baibai_engine.strategy_lab.yen_cash import YenCashInput

    reviews: StrategyReviews | None
    retained_market = None
    market_assessment = None
    price_cash = (
        HistoricalPriceCashAssumptions.model_validate(
            json.loads(
                args.price_cash_assumptions.read_bytes(), object_pairs_hook=unique_json_object
            )
        )
        if args.price_cash_assumptions is not None
        else None
    )
    if args.base_artifact is not None:
        if any(
            value is not None
            for value in (
                args.proposal,
                args.discovery_input,
                args.price_observation_input,
                args.yen_cash_input,
                args.reviews,
            )
        ):
            raise ValueError("a base artifact cannot replace its fixed comparison inputs")
        base = decode_artifact(args.base_artifact.read_bytes())
        retained_market = base.market_observation
        market_assessment = base.market_assessment
        fixed, result = base.source_input, base.experiment
        yen_cash = base.yen_cash_input
        discovery, observation, reviews = (
            base.discovery_input,
            base.price_observation_input,
            base.reviews,
        )
        if base.historical_price_cash_comparison is not None:
            if price_cash is not None:
                raise ValueError("a base artifact cannot replace its historical cash benchmark")
            price_cash = base.historical_price_cash_comparison.assumptions
        if args.price_cash_review is not None:
            if price_cash is None or reviews.price_cash is not None:
                raise ValueError(
                    "historical cash benchmark review requires an unreviewed comparison"
                )
            review = TrialReview.model_validate(
                json.loads(
                    args.price_cash_review.read_bytes(), object_pairs_hook=unique_json_object
                )
            )
            reviews = reviews.model_copy(update={"price_cash": review})
    else:
        if args.price_cash_review is not None:
            raise ValueError("a separate historical cash review requires a base artifact")
        fixed = read_strategy_input(args.input)
        proposal = (
            initial_research_proposal()
            if args.proposal is None
            else StrategyProposal.model_validate(
                json.loads(args.proposal.read_bytes(), object_pairs_hook=unique_json_object)
            )
        )
        result = compare_strategy(fixed.subjects, proposal, fixed.scope)
        discovery = (
            DiscoveryMethodInput.model_validate(
                json.loads(args.discovery_input.read_bytes(), object_pairs_hook=unique_json_object)
            )
            if args.discovery_input is not None
            else None
        )
        observation = (
            read_historical_price_input(args.price_observation_input)
            if args.price_observation_input is not None
            else None
        )
        yen_cash = (
            YenCashInput.model_validate(
                json.loads(args.yen_cash_input.read_bytes(), object_pairs_hook=unique_json_object)
            )
            if args.yen_cash_input is not None
            else None
        )
        reviews = (
            StrategyReviews.model_validate(
                json.loads(args.reviews.read_bytes(), object_pairs_hook=unique_json_object)
            )
            if args.reviews is not None
            else None
        )
    context_options = (
        args.market_context_db,
        args.market_context_asof,
        args.market_context_known_at,
    )
    if any(value is not None for value in context_options):
        if not all(value is not None for value in context_options):
            raise ValueError("market context requires a fixed App copy and both cutoff inputs")
        from baibai_engine.investment_judgment.market_assessment.query import latest_assessment
        from baibai_engine.strategy_lab.market_assessment import strategy_market_assessment

        record = latest_assessment(
            args.market_context_db,
            as_of=args.market_context_asof,
            known_at=args.market_context_known_at,
        )
        if record is None:
            raise ValueError("market judgment is unavailable at the selected cutoff")
        market_assessment = strategy_market_assessment(record)
    artifact = build_strategy_artifact(
        current_strategy_map(),
        result,
        fixed,
        discovery_input=discovery,
        price_observation_input=observation,
        price_cash_assumptions=price_cash,
        yen_cash_input=yen_cash,
        reviews=reviews,
        market_observation=read_market_observation_input(args.market_observation)
        if args.market_observation is not None
        else retained_market,
        market_assessment=market_assessment,
    )
    write_private_bytes_new(args.out, artifact_bytes(artifact))


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "price-cost":
            from baibai_engine.strategy_lab.historical_price import (
                historical_price_cost_sensitivity,
                read_historical_price_input,
            )

            cost = StrategyCost.model_validate(
                {"buy_fraction": args.buy_fraction, "sell_fraction": args.sell_fraction}
            )
            result = historical_price_cost_sensitivity(
                read_historical_price_input(args.input), cost
            )
            print(encode_json(result))
            return 0
        _require_private_output(args.out)
        if args.command == "bind":
            _bind(args)
        elif args.command == "observe-market":
            _observe_market(args)
        else:
            _build(args)
    except (OSError, RuntimeError, ValueError, sqlite3.Error):
        # Validation errors may contain private report values or identities. Do not print them.
        print("error: strategy preparation failed; check private input and output", file=sys.stderr)
        return 2
    print(
        "prepared private strategy input"
        if args.command == "bind"
        else "prepared private market observation"
        if args.command == "observe-market"
        else "prepared private strategy artifact"
    )
    return 0
