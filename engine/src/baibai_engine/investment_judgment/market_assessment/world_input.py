"""Read a pinned world observation for market or individual issuer research."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime
from urllib.parse import urlsplit

from pydantic import ValidationError

from baibai_engine.data_collection.catalog import SourceDefinition, require_source
from baibai_engine.data_collection.providers.world_industrial_production_document import (
    SOURCE_ID as INDUSTRIAL_PRODUCTION,
)
from baibai_engine.data_collection.providers.world_macro_document import (
    OECD_HOUSEHOLD_CONSUMPTION,
    OECD_TRADE_VOLUME,
)
from baibai_engine.data_collection.providers.world_retail_volume_document import (
    SOURCE_ID as RETAIL_VOLUME,
)
from baibai_engine.investment_judgment.market_assessment.models import (
    AssessmentInput,
    require_aware,
)
from baibai_engine.machine_analysis.observations.economic_indicators.definitions import (
    load_definitions,
)
from baibai_engine.machine_analysis.observations.world_economy.contracts import WorldReceipt
from baibai_engine.machine_analysis.observations.world_economy.fx import WorldFxFrame
from baibai_engine.opportunities.model import Evidence
from baibai_engine.strategy_lab.market_observation import select_market_observation
from baibai_engine.world_economy.publication_receipt import WorldViewReceipt
from baibai_engine.world_economy.view import WorldView, require_world_publication_ready


def _bound_view(
    body: bytes, receipt: WorldViewReceipt, *, as_of: date, known_at: datetime
) -> WorldView:
    require_aware(known_at)
    view = receipt.bind(body)
    require_world_publication_ready(view)
    if view.as_of > as_of or receipt.verified_at > known_at:
        raise ValueError("fixed world observation was unavailable at the assessment cutoff")
    return view


def _assessment_input(
    view: WorldView, receipt: WorldViewReceipt, sources: set[str]
) -> AssessmentInput:
    return AssessmentInput(
        input_id=f"world-{view.generation[:16]}",
        reference=(
            f"baibai-serving/views/world.json#generation={view.generation}"
            f"&sha256={receipt.view_sha256}"
        ),
        layer="L2",
        observation_as_of=view.as_of,
        available_at=receipt.verified_at,
        series_ids=tuple(sorted(sources)),
        method_revision="world-view-v1",
    )


def world_assessment_input(
    body: bytes, receipt: WorldViewReceipt, *, as_of: date, known_at: datetime
) -> AssessmentInput:
    """Do not infer early availability, rerun a strategy, or write an assessment."""
    view = _bound_view(body, receipt, as_of=as_of, known_at=known_at)
    credit = view.market_observation.credit_conditions if view.market_observation else None
    order_rows = view.market_observation.capital_goods_orders if view.market_observation else ()
    wage_power = view.market_observation.wage_purchasing_power if view.market_observation else None
    market = view.market_observation
    sources = (
        {row.receipt.source_id for row in view.macro if row.status == "observed" and row.receipt}
        | {row.receipt.source_id for row in view.capital if row.net_inflow is not None}
        | {event.receipt.source_id for event in view.policies}
        | {row.receipt.source_id for row in view.tic}
        | ({row.series_id for row in credit.series if row.latest is not None} if credit else set())
        | {row.source_id for row in order_rows if row.latest is not None}
        | ({source for source, _ in _WAGE_SERIES.values()} if wage_power else set())
        | ({"fred-dspic96"} if market and market.us_real_disposable_income else set())
        | ({"fred-pcec96"} if market and market.us_real_consumption else set())
        | {
            frame.source_id
            for frame in view.fx
            if any(q.jpy_per_currency is not None for q in frame.quotes)
        }
        | {
            row.receipt.source_id
            for row in view.trade
            if row.value_million_jpy is not None or row.quantity is not None
        }
        | {
            row.receipt.source_id
            for row in view.trade_indices
            if any(
                level is not None
                for level in (row.value_index, row.quantity_index, row.price_index)
            )
        }
    )
    return _assessment_input(view, receipt, sources)


_MACRO_LABELS = {
    "real_gdp_qoq": "実質GDP前期比（非年率）",
    "real_gdp_yoy": "実質GDP前年同期比",
    "real_gdp_acceleration_pp": "実質GDP前期比の変化幅",
    "real_exports_qoq": "財・サービス実質輸出前期比（季調・非年率）",
    "real_exports_yoy": "財・サービス実質輸出前年同期比",
    "real_imports_qoq": "財・サービス実質輸入前期比（季調・非年率）",
    "real_imports_yoy": "財・サービス実質輸入前年同期比",
    "real_household_consumption_qoq": "家計・NPISH実質最終消費支出前期比（季調・非年率）",
    "real_household_consumption_yoy": "家計・NPISH実質最終消費支出前年同期比",
    "headline_cpi_yoy": "消費者物価前年比",
    "policy_rate": "政策金利",
    "policy_rate_change_bp": "政策金利の変化幅",
    "industrial_production_yoy": "鉱工業生産（建設除く）前年比",
    "manufacturing_production_yoy": "製造業生産前年比",
    "retail_trade_volume_yoy": "小売数量（自動車・二輪車除く）前年比",
    "pmi_manufacturing": "製造業PMI",
    "pmi_services": "サービス業PMI",
}
_CREDIT_LABELS = {
    "boj-stock-short-loan-rate": "日銀 既存短期貸出約定平均金利（年率）",
    "boj-stock-long-loan-rate": "日銀 既存長期貸出約定平均金利（年率）",
    "boj-tankan-sme-funding-position": "日銀短観 中小企業 資金繰りDI（楽−苦）",
    "boj-tankan-sme-lending-attitude": "日銀短観 中小企業 貸出態度DI（緩い−厳しい）",
    "fred-drtscilm": "米SLOOS 大・中堅企業向けC&I貸出基準（厳格化超過）",
}
_ORDER_LABELS = {
    "jp.machinery_orders": "日本 民需機械受注（船舶・電力を除く、名目・季調、百万円）",
    "us.core_capex_orders": "米国 非国防資本財受注（航空機を除く、名目・季調、百万ドル）",
}
_WAGE_SERIES = {
    "nominal": ("estat-dashboard-nominal-wage-index", "日本 名目賃金指数（現金給与総額）"),
    "real": ("estat-dashboard-real-wage-index", "日本 実質賃金指数（現金給与総額）"),
}
_PERSONAL_AMOUNT_SERIES = {
    "dpi": ("fred-dspic96", "米国 BEA実質可処分個人所得（2017年連鎖ドル・十億ドル・季調年率）"),
    "pce": ("fred-pcec96", "米国 BEA実質個人消費（2017年連鎖ドル・十億ドル・季調年率）"),
}
_CAPITAL_LABELS = {"direct": "直接投資", "portfolio": "証券投資", "other": "その他投資"}
_TIC_BASIS_LABELS = {
    "foreign_net_us_acquisition": "外国投資家の米国証券純取得",
    "us_net_foreign_sales": "米国投資家の外国証券純売却",
    "net_long_term_inflow": "長期証券・取得調整の純流入",
    "foreign_liability_increase": "外国向け保管債務の変化",
    "bank_net_liability_increase": "銀行の純ドル債務の変化",
    "net_dollar_portfolio_inflow": "長期取得・保管債務・銀行債務の混合純流入",
}


def _evidence(
    label: str, original: WorldReceipt | WorldFxFrame | SourceDefinition
) -> dict[str, object]:
    # Keep the official original citation in the draft when valid. The
    # existing public view alone decides whether it may appear as a link.
    label = f"{urlsplit(original.source_url).hostname}：{label}"
    try:
        evidence = Evidence(label=label, public_url=original.source_url)
    except ValidationError:
        # Query-bearing data downloads, for example, remain in the selected
        # original receipt rather than an invalid authored public permalink.
        evidence = Evidence(label=label)
    return evidence.model_dump(mode="json")


def _period(label: str, start: date, end: date) -> str:
    return f"{label}（{start}）" if start == end else f"{label}（{start}〜{end}）"


def world_research_input(
    body: bytes,
    receipt: WorldViewReceipt,
    *,
    as_of: date,
    known_at: datetime,
    macro: tuple[tuple[str, str, str], ...] = (),
    capital: tuple[tuple[str, str, str], ...] = (),
    policy: tuple[tuple[str, str], ...] = (),
    trade: tuple[tuple[str, str, str, str, str], ...] = (),
    trade_index: tuple[tuple[str, str, str, str], ...] = (),
    tic: tuple[tuple[str, str], ...] = (),
    fx: tuple[tuple[str, str], ...] = (),
    credit: tuple[tuple[str, str], ...] = (),
    orders: tuple[tuple[str, str], ...] = (),
    wage: tuple[tuple[str, str], ...] = (),
    personal_amount: tuple[tuple[str, str], ...] = (),
    market: tuple[tuple[str, str], ...] = (),
) -> dict[str, object]:
    """Select exact observations; no inferred company exposure or valuation.

    The selected originals and the existing Evidence labels travel together to
    author/reviewer. A missing observation and a later period cannot substitute
    for the explicitly requested fact.
    """
    view = _bound_view(body, receipt, as_of=as_of, known_at=known_at)
    if not (
        macro
        or capital
        or policy
        or trade
        or trade_index
        or tic
        or fx
        or credit
        or orders
        or wage
        or personal_amount
        or market
    ):
        raise ValueError("world research input requires an explicit observation or policy fact")
    if any(
        len(keys) != len(set(keys))
        for keys in (
            macro,
            capital,
            policy,
            trade,
            trade_index,
            tic,
            fx,
            credit,
            orders,
            wage,
            personal_amount,
            market,
        )
    ):
        raise ValueError("duplicate world research selection")
    areas = {area.area_id: area.name for area in view.areas}
    sources: set[str] = set()
    selections: list[dict[str, object]] = []
    for key in macro:
        rows = [
            row
            for row in view.macro
            if (row.area_id, row.metric, row.period_start.isoformat()) == key
        ]
        if len(rows) != 1 or rows[0].status != "observed" or rows[0].receipt is None:
            raise ValueError(f"world macro observation is unavailable: {key}")
        row = rows[0]
        original = row.receipt
        assert original is not None
        sources.add(original.source_id)
        area = (
            "ユーロ圏20か国（EA20）"
            if row.area_id == "EA" and original.source_id in (INDUSTRIAL_PRODUCTION, RETAIL_VOLUME)
            else areas[row.area_id]
        )
        if row.area_id == "EA" and original.source_id in (
            OECD_TRADE_VOLUME,
            OECD_HOUSEHOLD_CONSUMPTION,
        ):
            area = "ユーロ圏21か国（EA21）"
        label = _period(f"{area} {_MACRO_LABELS[row.metric]}", row.period_start, row.period_end)
        selections.append(
            {
                "kind": "macro",
                "observation": row.model_dump(mode="json"),
                "evidence": _evidence(label, original),
            }
        )
    for key in capital:
        flows = [
            flow
            for flow in view.capital
            if (flow.area_id, flow.category, flow.period_start.isoformat()) == key
        ]
        if len(flows) != 1 or flows[0].net_inflow is None:
            raise ValueError(f"world capital observation is unavailable: {key}")
        flow = flows[0]
        sources.add(flow.receipt.source_id)
        label = _period(
            f"{areas[flow.area_id]} 国際収支・{_CAPITAL_LABELS[flow.category]}純流入",
            flow.period_start,
            flow.period_end,
        )
        selections.append(
            {
                "kind": "capital",
                "observation": flow.model_dump(mode="json"),
                "evidence": _evidence(label, flow.receipt),
            }
        )
    for trade_key in trade:
        transactions = [
            row
            for row in view.trade
            if (
                row.reporter_area_id,
                row.partner_code,
                row.direction,
                row.commodity_id,
                row.period_start.isoformat(),
            )
            == trade_key
        ]
        if len(transactions) != 1 or (
            transactions[0].value_million_jpy is None and transactions[0].quantity is None
        ):
            raise ValueError(f"world trade observation is unavailable: {trade_key}")
        transaction = transactions[0]
        sources.add(transaction.receipt.source_id)
        partner = areas.get(transaction.partner_code, transaction.partner_label)
        direction = (
            f"{partner}向け輸出" if transaction.direction == "export" else f"{partner}からの輸入"
        )
        label = _period(
            f"{areas[transaction.reporter_area_id]} {direction}・{transaction.commodity_label}",
            transaction.period_start,
            transaction.period_end,
        )
        selections.append(
            {
                "kind": "trade",
                "observation": transaction.model_dump(mode="json"),
                "evidence": _evidence(label, transaction.receipt),
            }
        )
    for index_key in trade_index:
        index_rows = [
            row
            for row in view.trade_indices
            if (row.reporter_area_id, row.partner_code, row.direction, row.period_start.isoformat())
            == index_key
        ]
        if len(index_rows) != 1 or all(
            level is None
            for level in (
                index_rows[0].value_index,
                index_rows[0].quantity_index,
                index_rows[0].price_index,
            )
        ):
            raise ValueError(f"world trade index observation is unavailable: {index_key}")
        index_row = index_rows[0]
        sources.add(index_row.receipt.source_id)
        partner = (
            "世界"
            if index_row.partner_code == "WORLD"
            else areas.get(index_row.partner_code, index_row.partner_label)
        )
        direction = (
            f"{partner}向け輸出" if index_row.direction == "export" else f"{partner}からの輸入"
        )
        label = _period(
            f"{areas[index_row.reporter_area_id]} {direction}・貿易指数"
            f"（{index_row.base_year}年=100）",
            index_row.period_start,
            index_row.period_end,
        )
        selections.append(
            {
                "kind": "trade_index",
                "observation": index_row.model_dump(mode="json"),
                "evidence": _evidence(label, index_row.receipt),
            }
        )
    for tic_key in tic:
        tic_rows = [
            row for row in view.tic if (row.series_id, row.period_start.isoformat()) == tic_key
        ]
        if len(tic_rows) != 1:
            raise ValueError(f"world TIC observation is unavailable: {tic_key}")
        tic_row = tic_rows[0]
        sources.add(tic_row.receipt.source_id)
        label = _period(
            f"米国TIC {_TIC_BASIS_LABELS[tic_row.basis]}・原表{tic_row.source_line} "
            f"{tic_row.source_label}（10億USD）",
            tic_row.period_start,
            tic_row.period_end,
        )
        selections.append(
            {
                "kind": "tic",
                "observation": tic_row.model_dump(mode="json"),
                "evidence": _evidence(label, tic_row.receipt),
            }
        )
    for currency, observed in fx:
        frames = [frame for frame in view.fx if frame.observed_at.isoformat() == observed]
        quotes = [
            quote
            for frame in frames
            for quote in frame.quotes
            if quote.currency == currency and quote.jpy_per_currency is not None
        ]
        if len(frames) != 1 or len(quotes) != 1:
            raise ValueError(
                f"world ECB reference observation is unavailable: {currency} {observed}"
            )
        frame = frames[0]
        quote = quotes[0]
        sources.add(frame.source_id)
        selections.append(
            {
                "kind": "fx",
                "observation": frame.model_dump(mode="json", exclude={"quotes"})
                | {"quote": quote.model_dump(mode="json")},
                "evidence": _evidence(
                    f"ECB {currency}/JPY参照値（{observed}、円/通貨単位、約定値ではない）", frame
                ),
            }
        )
    credit_conditions = (
        view.market_observation.credit_conditions if view.market_observation else None
    )
    for series_id, observed in credit:
        credit_rows = (
            [row for row in credit_conditions.series if row.series_id == series_id]
            if credit_conditions
            else []
        )
        points = [
            point
            for credit_row in credit_rows
            for point in (credit_row.latest, credit_row.comparison)
            if point is not None and point.observed_at.isoformat() == observed
        ]
        if len(credit_rows) != 1 or len(points) != 1:
            raise ValueError(
                f"world native credit observation is unavailable: {series_id} {observed}"
            )
        credit_row = credit_rows[0]
        definition = require_source(series_id)
        sources.add(series_id)
        selections.append(
            {
                "kind": "credit",
                "observation": credit_row.model_dump(
                    mode="json", exclude={"latest", "comparison", "change_pp"}
                )
                | {"point": points[0].model_dump(mode="json"), "source_url": definition.source_url},
                "evidence": _evidence(
                    f"{_CREDIT_LABELS[series_id]}（観測座標 {observed}）", definition
                ),
            }
        )
    order_rows = view.market_observation.capital_goods_orders if view.market_observation else ()
    for series_id, observed in orders:
        matching = [row for row in order_rows if row.series_id == series_id]
        points = [
            point
            for order_row in matching
            for point in order_row.all_points()
            if point.observed_at.isoformat() == observed
        ]
        if len(matching) != 1 or len(points) != 1:
            raise ValueError(
                f"world native capital goods order is unavailable: {series_id} {observed}"
            )
        order_row = matching[0]
        definition = require_source(order_row.source_id)
        sources.add(order_row.source_id)
        selections.append(
            {
                "kind": "orders",
                "observation": order_row.model_dump(
                    mode="json",
                    exclude={
                        "latest",
                        "previous_month",
                        "previous_year",
                        "month_on_month_pct",
                        "year_on_year_pct",
                    },
                )
                | {"point": points[0].model_dump(mode="json"), "source_url": definition.source_url},
                "evidence": _evidence(
                    f"{_ORDER_LABELS[series_id]}（観測月 {observed}）", definition
                ),
            }
        )
    wage_power = view.market_observation.wage_purchasing_power if view.market_observation else None
    for basis, observed in wage:
        if wage_power is None or basis not in _WAGE_SERIES:
            raise ValueError(f"world native wage observation is unavailable: {basis} {observed}")
        pair = (
            (wage_power.nominal_latest, wage_power.nominal_previous_year)
            if basis == "nominal"
            else (wage_power.real_latest, wage_power.real_previous_year)
        )
        points = [
            point
            for point in pair
            if point is not None and point.observed_at.isoformat() == observed
        ]
        if len(points) != 1:
            raise ValueError(f"world native wage observation is unavailable: {basis} {observed}")
        source_id, label = _WAGE_SERIES[basis]
        definition = require_source(source_id)
        sources.add(source_id)
        selections.append(
            {
                "kind": "wage",
                "observation": {
                    "basis": basis,
                    "source_id": source_id,
                    "source_url": definition.source_url,
                    "unit": "index",
                    "point": points[0].model_dump(mode="json"),
                },
                "evidence": _evidence(f"{label}（観測月 {observed}）", definition),
            }
        )
    market_observation = view.market_observation
    for basis, observed in personal_amount:
        if market_observation is None or basis not in _PERSONAL_AMOUNT_SERIES:
            raise ValueError(f"world native personal amount is unavailable: {basis} {observed}")
        amount = (
            market_observation.us_real_disposable_income
            if basis == "dpi"
            else market_observation.us_real_consumption
        )
        if amount is None:
            raise ValueError(f"world native personal amount is unavailable: {basis} {observed}")
        matched = [
            point
            for point in (amount.latest, amount.previous_year)
            if point is not None and point.observed_at.isoformat() == observed
        ]
        if len(matched) != 1:
            raise ValueError(f"world native personal amount is unavailable: {basis} {observed}")
        source_id, label = _PERSONAL_AMOUNT_SERIES[basis]
        definition = require_source(source_id)
        sources.add(source_id)
        selections.append(
            {
                "kind": "personal_amount",
                "observation": amount.model_dump(
                    mode="json", exclude={"latest", "previous_year", "year_on_year_pct"}
                )
                | {
                    "basis": basis,
                    "source_id": source_id,
                    "source_url": definition.source_url,
                    "point": matched[0].model_dump(mode="json"),
                },
                "evidence": _evidence(f"{label}（観測月 {observed}）", definition),
            }
        )
    if market:
        if market_observation is None:
            raise ValueError("world native market observation is unavailable")
        registry = load_definitions().by_id()
        for market_key, observed in market:
            day = date.fromisoformat(observed)
            if day.isoformat() != observed:
                raise ValueError("world native market observation requires an ISO date")
            actual, identities = select_market_observation(market_observation, market_key, day)
            sources.update(identities)
            label = f"市場観測 {market_key}（実観測座標 {observed}）"
            references = []
            citations = []
            for identity in identities:
                registered = registry.get(identity)
                definition = require_source(registered.source_id if registered else identity)
                # A base logical series is fixed by the World body; its native
                # URL is the current registration, not a historical raw receipt.
                original_url = actual.get("source_url")
                retained = actual.get("source_id") == definition.source_id and isinstance(
                    original_url, str
                )
                if retained and isinstance(original_url, str):
                    definition = replace(definition, source_url=original_url)
                references.append(
                    {
                        "series_id": identity,
                        "registered_source_id": definition.source_id,
                        "source_url": definition.source_url,
                        "reference_basis": "retained_document"
                        if retained
                        else "registered_definition",
                    }
                )
                citations.append(_evidence(label, definition))
            selections.append(
                {
                    "kind": "market",
                    "observation": {
                        "key": market_key,
                        "observed_at": observed,
                        "economic_sha256": market_observation.economic_sha256,
                        "data": actual,
                        "source_references": references,
                    },
                    "evidence": citations[0]
                    if len(citations) == 1
                    else Evidence(label=label).model_dump(mode="json"),
                }
            )
    for event_id, fact_label in policy:
        events = [event for event in view.policies if event.event_id == event_id]
        if len(events) != 1:
            raise ValueError(f"world policy event is unavailable: {event_id}")
        event = events[0]
        facts = [fact for fact in event.facts if fact.label == fact_label]
        if len(facts) != 1:
            raise ValueError(
                f"world policy fact is unavailable or ambiguous: {event_id} {fact_label}"
            )
        sources.add(event.receipt.source_id)
        selections.append(
            {
                "kind": "policy",
                "event": event.model_dump(mode="json", exclude={"facts"}),
                "fact": facts[0].model_dump(mode="json"),
                "evidence": _evidence(
                    f"{event.title}・{fact_label}（{event.published_on}公表）", event.receipt
                ),
            }
        )
    return {
        "input": _assessment_input(view, receipt, sources).model_dump(mode="json"),
        "selections": selections,
    }
