"""一社の正準モデル列から通常探索の観測だけを残す。旧カードは生成しない。"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import date
from typing import cast

from pydantic import JsonValue

from baibai_engine.machine_analysis.generation.contracts import GeneratedModel, GenerationMetadata
from baibai_engine.machine_analysis.models.market_context.listed_successor_plan import (
    parse_listed_successor_plan,
)
from baibai_engine.machine_analysis.models.market_context.listing_exit_designation import (
    parse_listing_exit_designation,
    parse_special_caution_designation,
)
from baibai_engine.machine_analysis.models.market_context.nonpublic_event import (
    parse_nonpublic_event,
)
from baibai_engine.machine_analysis.models.market_context.sector_observation import (
    observed_sector_33,
    operating_cash_sector,
)
from baibai_engine.machine_analysis.screening.contracts import ScreeningSelection
from baibai_engine.machine_analysis.screening.discovery_contract import (
    REPORTED_CASH_GENERATION,
    BookEquity,
    DiscoveryPolicy,
    DiscoveryRow,
    DiscoverySelection,
    require_discovery_stock_plan,
)
from baibai_engine.machine_analysis.screening.policies.economic_path_inputs import (
    project_economic_coordinates,
)
from baibai_engine.machine_analysis.screening.policies.financial_growth import (
    read_growth_discovery,
)
from baibai_engine.machine_analysis.screening.policies.technical_discovery import (
    evaluate_technical_strategy,
)
from baibai_engine.machine_analysis.screening.policies.technical_financial import (
    financial_screening_lane,
)
from baibai_engine.primitives.stocks import normalize_ticker, sector_33_peer_key


def _object(value: JsonValue | None) -> dict[str, JsonValue]:
    return value if isinstance(value, dict) else {}


def _text(value: JsonValue | None) -> str | None:
    return value if isinstance(value, str) else None


def project_discovery_row(
    ticker: str, *, models: tuple[GeneratedModel, ...], metadata: GenerationMetadata
) -> DiscoveryRow:
    ticker = normalize_ticker(ticker)
    source: dict[str, dict[str, JsonValue]] = {}
    for model in models:
        if model.subject != ticker:
            raise ValueError("discovery requires models for one matching subject")
        if model.model_id in source:
            raise ValueError("discovery requires unique model IDs")
        source[model.model_id] = model.payload

    market = source.get("market_context", {})
    listing_exit = parse_listing_exit_designation(
        market.get("listing_exit_designation"),
        as_of=metadata.as_of,
        cutoff=metadata.evaluation_time,
    )
    special_caution = parse_special_caution_designation(
        market.get("special_caution_designation"),
        as_of=metadata.as_of,
        cutoff=metadata.evaluation_time,
    )
    nonpublic_event = parse_nonpublic_event(
        market.get("nonpublic_event"), as_of=metadata.as_of, cutoff=metadata.evaluation_time
    )
    successor_plan = parse_listed_successor_plan(
        market.get("listed_successor_plan"),
        ticker=ticker,
        as_of=metadata.as_of,
        cutoff=metadata.evaluation_time,
    )
    financial = source.get("company_financials", {})
    technical = evaluate_technical_strategy(
        source.get("technical_analysis", {}), market, as_of=metadata.as_of
    )
    # 財務による独立発見をTAの合否・欠測で止めない。
    earnings = _object(financial.get("earnings_price"))
    scope_value = _text(earnings.get("consolidation_scope_boundary_on"))
    scope_reason = _text(earnings.get("consolidation_scope_reason"))
    scope_on = date.fromisoformat(scope_value) if scope_value is not None else None
    gate, path_growth = read_growth_discovery(
        ticker,
        source.get("company_growth"),
        as_of=metadata.as_of,
        scope_on=scope_on,
        scope_reason=scope_reason,
    )
    master = _object(market.get("master"))
    sector = sector_33_peer_key(master.get("sector_33"))
    confirmed_sector, _ = observed_sector_33(market, ticker=ticker, known_on=metadata.as_of)
    coordinates, review_reason = project_economic_coordinates(
        financial,
        sector=sector,
        as_of=metadata.as_of,
        growth=path_growth,
        review_independent_price_gap=master.get("is_common_stock") is True,
        reported_cash_cutoff=(
            metadata.evaluation_time if operating_cash_sector(confirmed_sector) else None
        ),
    )
    price = _object(market.get("price"))
    close = price.get("close")
    amount = close if isinstance(close, (int, float)) and not isinstance(close, bool) else None
    book = _object(financial.get("financial")).get("book_equity")
    actions = financial.get("capital_action_evidence")
    adjustments = earnings.get("share_basis_adjustments")
    f_routes = sorted({path["path_id"] for path in coordinates})
    g_state, t_state = gate.state, technical.state
    financial_gap = (
        review_reason
        if g_state in {"input_unresolved", "not_selected"}
        and not any(path != REPORTED_CASH_GENERATION for path in f_routes)
        else None
    )
    if (
        review_reason == "indeterminate_treasury_after_capital_action"
        and isinstance(actions, list)
        and any(
            _object(action).get("description")
            in {
                "completed_ordinary_treasury_purchase",
                "completed_post_period_treasury_disposal",
                "completed_edinet_ordinary_paid_pair",
                "completed_edinet_ordinary_issue_total",
                "edinet_paid_pair_correction_unresolved",
            }
            for action in actions
        )
    ):
        financial_gap = review_reason
    if scope_on is not None and scope_reason in gate.missing:
        financial_gap = scope_reason
    if earnings.get("unavailable_reason") == "post_exchange_ordinary_attribution_unobserved":
        financial_gap = "post_exchange_ordinary_attribution_unobserved"
    missing = {"growth:" + item for item in gate.missing}
    if technical.expected_session_no_trade:
        missing.add("price:no_trade")
    if financial_gap is not None:
        missing.add("financial:" + financial_gap)
    expected = technical.expected_price_date
    day = _text(price.get("resolved_date"))
    basis = _text(price.get("price_basis"))
    row = DiscoveryRow(
        ticker=ticker,
        models_recorded=bool(models),
        name=_text(master.get("name")),
        sector=sector,
        screening_lane=financial_screening_lane(
            growth_state=g_state,
            technical_match=t_state == "matched",
            financial_path_match=bool(f_routes),
            financial_input_review=financial_gap is not None,
            conditional_event=nonpublic_event is not None or listing_exit is not None,
        ),
        financial_state=g_state,
        technical_state=t_state,
        matched_paths={"financial": f_routes, "growth": list(gate.matched_paths)},
        missing=sorted(missing),
        coordinates=coordinates,
        price=amount,
        price_date=day,
        expected_price_date=expected,
        basis=basis,
        price_ready=(
            amount is not None
            and amount > 0
            and basis == "price_adjusted_close"
            and day is not None
            and day == expected
            and technical.price_ready
        ),
        book_equity=(
            cast(
                BookEquity,
                {
                    k: book[k]
                    for k in (
                        "amount_yen",
                        "method",
                        "measurement_date",
                        "statement_basis",
                        "disclosed_at",
                    )
                    if k in book
                },
            )
            if isinstance(book, dict)
            else None
        ),
        capital_action=(
            {
                "observations": len(actions) if isinstance(actions, list) else None,
                "share_basis_adjustments": len(adjustments)
                if isinstance(adjustments, list)
                else None,
            }
            if "capital_action_evidence" in financial or "share_basis_adjustments" in earnings
            else None
        ),
    )
    if listing_exit is not None:
        row["listing_exit_designation"] = listing_exit
    if special_caution is not None:
        row["special_caution_designation"] = special_caution
    if nonpublic_event is not None:
        row["nonpublic_event"] = nonpublic_event
    if successor_plan is not None:
        row["listed_successor_plan"] = successor_plan
    return row


def evaluate_discovery_rows(
    metadata: GenerationMetadata, *, tickers: Sequence[str], rows: Mapping[str, DiscoveryRow]
) -> ScreeningSelection:
    subjects = tuple(sorted(normalize_ticker(ticker) for ticker in tickers))
    if len(set(subjects)) != len(subjects) or not rows.keys() <= set(subjects):
        raise ValueError("discovery requires unique planned companies")
    require_discovery_stock_plan(metadata, subjects)
    complete = tuple(
        rows[t] if t in rows else project_discovery_row(t, models=(), metadata=metadata)
        for t in subjects
    )
    if any(row["ticker"] != ticker for row, ticker in zip(complete, subjects, strict=True)):
        raise ValueError("discovery observation differs from its subject")
    days = Counter(row["price_date"] or "missing" for row in complete)
    expected = Counter(row["expected_price_date"] or "missing" for row in complete)
    valid = sum(row["price_ready"] for row in complete)
    prices: dict[str, JsonValue] = {
        "basis": "saved_market_adjusted_close_not_an_order_quote",
        "universe_count": len(complete),
        "valid_count": valid,
        "invalid_count": len(complete) - valid,
        "date_mismatch_count": sum(
            row["price_date"] is not None
            and row["expected_price_date"] is not None
            and row["price_date"] != row["expected_price_date"]
            for row in complete
        ),
        "price_dates": dict(sorted(days.items())),
        "expected_price_dates": dict(sorted(expected.items())),
    }
    return ScreeningSelection(
        metadata.generation_id,
        subjects,
        DiscoverySelection(
            DiscoveryPolicy(),
            complete,
            {
                "planned_stocks": len(complete),
                "financial_gate": dict(Counter(row["financial_state"] for row in complete)),
                "technical": dict(Counter(row["technical_state"] for row in complete)),
                "screening_lanes": dict(Counter(row["screening_lane"] for row in complete)),
            },
        ),
        prices,
    )
