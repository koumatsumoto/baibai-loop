"""一回の固定market/economic snapshotを共有してモデルを生成する読取合成。"""

from __future__ import annotations

import sys
import time
from bisect import bisect_left
from collections import defaultdict
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack, closing, nullcontext
from dataclasses import asdict, dataclass
from datetime import date, datetime
from functools import partial
from hashlib import sha256
from math import isfinite
from pathlib import Path

from baibai_engine.data_collection.providers.edinet.fields import document_period
from baibai_engine.data_collection.receipts.public_pages.receipt_set import SelectedReceiptReader
from baibai_engine.machine_analysis.generation.assembly import CompanyModelInputs, generate_models
from baibai_engine.machine_analysis.generation.comparison_evidence import SavedComparisonEvidence
from baibai_engine.machine_analysis.generation.contracts import InputSnapshot, ModelGenerationStream
from baibai_engine.machine_analysis.generation.economic_inputs import EconomicModelInput
from baibai_engine.machine_analysis.generation.edinet_inputs import (
    EdinetModelInput,
    bind_completed_edinet_capital_action,
    bind_completed_edinet_capital_reports,
    bind_existing_consolidated_exchanges,
)
from baibai_engine.machine_analysis.generation.listing_events import (
    read_effective_delistings,
    read_filing_deadline_extensions,
    read_listing_exit_designations,
    read_nonpublic_events,
    read_special_caution_designations,
)
from baibai_engine.machine_analysis.generation.runners.market_snapshot import (
    PreparedMarketContext,
    build_market_snapshot,
    common_stock_price_tickers,
    market_context_price_start,
    prepare_market_context_from_bars,
)
from baibai_engine.machine_analysis.generation.runners.security_context import (
    SectorPeerSamples,
    build_security_market_contexts,
)
from baibai_engine.machine_analysis.models.company_financials.metrics.models import TTMRules
from baibai_engine.machine_analysis.models.company_growth.models import InputRelease
from baibai_engine.machine_analysis.models.market_context.activity import (
    ETF_PRICE_BENCHMARKS,
    MarketConditions,
    turnover_activity,
)
from baibai_engine.machine_analysis.models.market_context.benchmark import NIKKEI225_ETF_PROXY
from baibai_engine.machine_analysis.models.market_context.price_path import compare_price_path
from baibai_engine.machine_analysis.models.market_context.us_industry import (
    USIndustryMarketObservation,
)
from baibai_engine.machine_analysis.models.technical_analysis.price_path import observe_price_path
from baibai_engine.machine_analysis.observations.disclosures.edinet_document_store import (
    ObservedFilingHistory,
)
from baibai_engine.machine_analysis.observations.external_assessments.history import (
    MonexGenerationWindow,
    latest_monex,
)
from baibai_engine.machine_analysis.observations.external_assessments.monex_generation import (
    MonexEPSSeed,
    read_generation_monex_eps,
)
from baibai_engine.machine_analysis.observations.external_assessments.reader import (
    read_observation_population,
)
from baibai_engine.machine_analysis.observations.financials.capital_action_pdf import (
    combine_completed_capital_witnesses,
    read_capital_action_observations,
)
from baibai_engine.machine_analysis.observations.financials.edinet_cash_bridge import (
    select_cash_bridge_sources,
)
from baibai_engine.machine_analysis.observations.financials.edinet_comparison_reader import (
    read_comparison_population,
)
from baibai_engine.machine_analysis.observations.financials.edinet_reader import EDINETReader
from baibai_engine.machine_analysis.observations.financials.financial_documents import (
    accounting_standard,
    statement_basis,
)
from baibai_engine.machine_analysis.observations.financials.jquants_models import (
    JQuantsFinancialSummary,
)
from baibai_engine.machine_analysis.observations.financials.pdf_statement_reader import (
    read_forecast_pdfs,
    read_pdf_statements,
)
from baibai_engine.machine_analysis.observations.jquants_decode import JQuantsProviderError
from baibai_engine.machine_analysis.observations.prices.adjusted_prices import (
    iter_price_bar_batches,
)
from baibai_engine.machine_analysis.observations.prices.calendar_context import (
    read_price_calendar,
)
from baibai_engine.machine_analysis.observations.prices.price_models import (
    JQuantsAdjustmentFactorEvent,
    PriceBar,
    close_conflicts_with_jquants_row,
)
from baibai_engine.machine_analysis.observations.prices.price_observation import (
    PriceCalendar,
    price_calendar,
)
from baibai_engine.machine_analysis.observations.prices.price_observation_reader import (
    PriceDayStates,
    TurnoverValues,
    read_price_day_inputs,
)
from baibai_engine.machine_analysis.observations.prices.price_reader import (
    read_latest_daily_bar_date,
)
from baibai_engine.machine_analysis.observations.prices.sessions import (
    available_price_through,
    latest_eligible_close_date,
)
from baibai_engine.machine_analysis.observations.stocks.contracts import MasterSnapshot
from baibai_engine.machine_analysis.observations.stocks.current_reader import (
    CurrentListingSection,
    read_current_jp_master,
)
from baibai_engine.machine_analysis.observations.stocks.universe import is_tse_target
from baibai_engine.primitives.json import canonical_json
from baibai_engine.primitives.stocks import normalize_ticker
from baibai_engine.primitives.time import JST
from baibai_engine.storage.snapshots.writer import SealedSQLiteSnapshot
from baibai_engine.storage.sqlite.source_cache.read import connect_read_only


def _phase_progress(phase: str, started: float | None = None) -> float:
    now = time.perf_counter()
    state = "start" if started is None else f"done elapsed_seconds={now - started:.3f}"
    print(f"model inputs: phase={phase} state={state}", file=sys.stderr, flush=True)
    return now


@dataclass(frozen=True, slots=True)
class FinancialModelInput:
    """A fixed financial selection, independent of the market execution copy."""

    identity: InputSnapshot
    documents: Sequence[JQuantsFinancialSummary]


@dataclass(frozen=True, slots=True)
class PinnedGenerationMaster:
    """The one current JP section read by the integration owner, with its identity."""

    section: CurrentListingSection
    reference: str

    def input_identity(self) -> InputSnapshot:
        # Hash only the selected section, not a simultaneous US update or a saved copy.
        descriptor = {
            "session": self.section.slice.session.isoformat(),
            "received_at": self.section.received_at.isoformat(),
            "slice_sha256": sha256(canonical_json(asdict(self.section.slice)).encode()).hexdigest(),
        }
        return InputSnapshot(
            kind="current_listing_master",
            reference=self.reference,
            descriptor=descriptor,
            sha256=sha256(canonical_json(descriptor).encode()).hexdigest(),
        )


@dataclass(frozen=True, slots=True)
class _MarketPriceInputs:
    calendar: PriceCalendar
    day_states: PriceDayStates
    turnover_values: TurnoverValues
    prepared: PreparedMarketContext
    benchmark_prices: dict[date, float]
    market_conditions: MarketConditions


@dataclass(frozen=True, slots=True)
class _IssuerPrices:
    ticker: str
    bars: Sequence[PriceBar]
    adjustment_events: Sequence[JQuantsAdjustmentFactorEvent]
    price_path: dict[str, object]
    context: dict[str, object]


def _activity_prices(bars: Sequence[PriceBar], calendar: PriceCalendar) -> dict[date, float]:
    # 終値の欠けた銘柄でも、末尾61本ではなく市場共通の起点から切り出す。
    window = calendar.windows[60]
    if window is None:
        return {}
    start = bisect_left(bars, window[0], key=lambda bar: bar.traded_at)
    return {bar.traded_at: bar.price for bar in bars[start:]}


def _read_market_price_inputs(
    path: Path, *, as_of: date, subjects: Sequence[str], master: MasterSnapshot | None
) -> _MarketPriceInputs:
    with closing(connect_read_only(path)) as connection:
        connection.execute("BEGIN")
        calendar = read_price_calendar(connection, as_of=as_of)
        path_calendar = price_calendar(calendar, as_of=as_of)
        state_start = min(
            (window[0] for window in path_calendar.windows.values() if window is not None),
            default=path_calendar.expected_price_date or as_of,
        )
        turnover_start = min(
            (window[0] for size in (20, 60) if (window := path_calendar.windows[size]) is not None),
            default=path_calendar.expected_price_date or as_of,
        )
        day_states, turnover_values = read_price_day_inputs(
            connection,
            start=state_start,
            end=as_of,
            tickers=(*subjects, NIKKEI225_ETF_PROXY),
            turnover_start=turnover_start,
            turnover_tickers=subjects,
        )
    phase_started = _phase_progress("price_series")
    benchmarks: dict[str, list[PriceBar]] = {}
    # Use actual calendar endpoints for relative prices and turnover, even if a
    # calendar window begins before the ordinary market context.
    shared_start = min(state_start, market_context_price_start(as_of))

    def market_bars() -> Iterator[tuple[str, list[PriceBar]]]:
        # Price adjustments only use factors after the quote through as_of.
        # The later full-issuer pass retains corporate actions from those same raw rows.
        tickers = (*subjects, *ETF_PRICE_BENCHMARKS, *common_stock_price_tickers(master))
        for batch in iter_price_bar_batches(path, start=shared_start, end=as_of, tickers=tickers):
            for ticker, bars in batch.bars.items():
                if ticker in ETF_PRICE_BENCHMARKS:
                    benchmarks[ticker] = bars
                yield ticker, bars

    prepared = prepare_market_context_from_bars(
        sqlite_path=path,
        asof_date=as_of,
        master=master,
        bars_by_ticker=market_bars(),
        subjects=subjects,
    )
    _phase_progress("price_series", phase_started)
    # Long-path endpoints require independently priced Nikkei rows.
    # Market-conditioned returns never substitute one ETF for the other.
    benchmark_prices = {
        bar.traded_at: bar.price
        for bar in benchmarks.get(prepared.benchmark_ticker, [])
        if day_states.get(prepared.benchmark_ticker, {}).get(bar.traded_at) == "priced"
    }
    activity_benchmarks = {
        ticker: _activity_prices(benchmarks.get(ticker, []), path_calendar)
        for ticker in ETF_PRICE_BENCHMARKS
    }
    return _MarketPriceInputs(
        calendar=path_calendar,
        day_states=day_states,
        turnover_values=turnover_values,
        prepared=prepared,
        benchmark_prices=benchmark_prices,
        market_conditions=MarketConditions(
            benchmark_prices=activity_benchmarks, calendar=path_calendar
        ),
    )


def _issuer_prices(
    path: Path, *, subjects: Sequence[str], shared: _MarketPriceInputs
) -> Iterator[_IssuerPrices]:
    as_of = shared.calendar.as_of
    peer_samples: SectorPeerSamples = {}
    for batch in iter_price_bar_batches(
        path, start=date.min, end=as_of, tickers=subjects, include_adjustment_events=True
    ):
        contexts = build_security_market_contexts(
            sqlite_path=path,
            tickers=batch.tickers,
            asof_date=as_of,
            prepared=shared.prepared,
            price_bars_by_ticker=batch.bars,
            calendar=shared.calendar,
            peer_samples=peer_samples,
        )
        for ticker in batch.tickers:
            bars: Sequence[PriceBar] = batch.bars.get(ticker, [])
            context = contexts[ticker]
            observation = observe_price_path(
                bars,
                calendar=shared.calendar,
                day_states=shared.day_states.get(ticker, {}),
            )
            context["price_path_relative"] = compare_price_path(
                observation.comparison_pairs,
                benchmark_prices=shared.benchmark_prices,
                as_of=as_of,
                benchmark_ticker=shared.prepared.benchmark_ticker,
            )
            turnover = shared.turnover_values.get(ticker, {})
            relative = context.get("relative")
            # An observation-only block must not invent a close, price date or return.
            if relative is None and turnover:
                relative = context["relative"] = {}
            if isinstance(relative, dict):
                relative["market_conditioned_60d"] = shared.market_conditions.observe(
                    prices=_activity_prices(bars, shared.calendar),
                    turnover=turnover,
                )
            price = context.get("price")
            if price is None and turnover:
                price = context["price"] = {}
            if isinstance(price, dict):
                price["turnover_activity_20d"] = turnover_activity(
                    turnover=turnover,
                    calendar=shared.calendar,
                )
            yield _IssuerPrices(
                ticker, bars, batch.adjustment_events.get(ticker, ()), observation.payload, context
            )


def _schedule_price_read(
    reads: ExitStack, read_prices: Callable[[], _MarketPriceInputs]
) -> Future[_MarketPriceInputs]:
    # The caller owns the SQLite seal until the worker is joined. Cancel if it has not
    # started; never let a running read outlive the seal on a disclosure failure.
    worker = reads.enter_context(ThreadPoolExecutor(max_workers=1))
    pending = worker.submit(read_prices)
    reads.callback(pending.cancel)
    return pending


def us_industry_input(context: dict[str, object]) -> InputSnapshot:
    # Digest-bound provenance only. Do not promise replay from an old current packet.
    descriptor = {
        field: context[field]
        for field in (
            "split_sha256",
            "previous_session",
            "latest_session",
            "us_session_close_at",
            "received_at",
            "price_basis",
        )
    }
    return InputSnapshot.model_validate(
        {
            "kind": "native_l1",
            "reference": f"alpaca-sip-split-{descriptor['split_sha256']}",
            "sha256": sha256(canonical_json(descriptor).encode()).hexdigest(),
            "descriptor": descriptor,
        }
    )


def _priced_unlisted_issuers(
    path: Path,
    *,
    as_of: date,
    price_through: date,
    documents: Mapping[str, Sequence[JQuantsFinancialSummary]],
    classified: Collection[str],
    effective_delistings: Mapping[str, date],
) -> set[str]:
    """Use independent company reports and current prices only for unclassified issuers."""
    issuers = sorted(
        ticker
        for ticker, rows in documents.items()
        if ticker not in classified
        and any(
            effective_delistings.get(ticker, date.min) <= doc.disclosed_at <= as_of
            and accounting_standard(doc) is not None
            and statement_basis(doc) in {"consolidated", "nonconsolidated"}
            for doc in rows
        )
    )
    if not issuers:
        return set()
    with closing(connect_read_only(path)) as connection:
        connection.execute("BEGIN")
        # Use the market's common price date, not each candidate's latest date.
        day = read_latest_daily_bar_date(connection, date.min, price_through)
        if day is None:
            return set()
        return {
            ticker
            for ticker, close, high, low, volume, turnover in connection.execute(
                "SELECT ticker,close,high,low,volume,turnover_value "
                "FROM jquants_daily_bars WHERE traded_at=? AND close>0 "
                "AND ticker IN (SELECT value FROM json_each(?))",
                (day.isoformat(), canonical_json(issuers)),
            )
            if day >= effective_delistings.get(ticker, date.min)
            and isinstance(close, int | float)
            and isfinite(close)
            and not close_conflicts_with_jquants_row(
                close, high=high, low=low, volume=volume, turnover_value=turnover
            )
        }


def read_and_generate_models(
    *,
    generation_id: str,
    market_snapshot: SealedSQLiteSnapshot,
    market_release: InputRelease,
    economic_input: EconomicModelInput | None,
    financial_input: FinancialModelInput,
    as_of: date,
    evaluation_time: datetime,
    ttm_rules: TTMRules,
    current_master: PinnedGenerationMaster | None = None,
    tickers: Sequence[str] | None = None,
    growth_start: date | None = None,
    edinet_input: EdinetModelInput | None = None,
    comparison_evidence: SavedComparisonEvidence | None = None,
    price_identity: InputSnapshot | None = None,
    calendar_identity: InputSnapshot | None = None,
    margin_alerts_identity: InputSnapshot | None = None,
    short_sale_reports_identity: InputSnapshot | None = None,
    us_industry: USIndustryMarketObservation | None = None,
    producer_recipe_sha256: str | None = None,
    selected_receipts: SelectedReceiptReader | None = None,
) -> ModelGenerationStream:
    """callerは同じmarket sealと保存した経済selectionから入力を固定する。

    seal内に残る旧originでなく、今回exportしたreleaseを入力identityとする。
    ここでは原本取得・候補選択・公開をせず、業種参照は全masterを維持する。
    Consume the returned one-shot stream before releasing the Market seal.
    記事に基づく業種・社会の調査はL3で行い、日次モデルには含めない。
    """
    if economic_input is not None and (
        economic_input.as_of != as_of or economic_input.evaluation_time != evaluation_time
    ):
        raise ValueError("economic input clocks differ from the generation")
    if edinet_input is not None and (
        edinet_input.selected_at > market_snapshot.sealed_at
        or edinet_input.selected_at > evaluation_time
    ):
        raise ValueError("EDINET input was selected after the generation seal or clock")
    # Optional US evidence is as of the JP generation, not proven before Tokyo opened.
    if us_industry is not None and (
        us_industry.received_at > evaluation_time
        or us_industry.us_session_close_at.astimezone(JST).date() > as_of
    ):
        us_industry = None
    us_industry_context = us_industry.to_dict() if us_industry is not None else None
    path = market_snapshot.path
    cutoff = min(evaluation_time, market_snapshot.sealed_at)
    if as_of > cutoff.astimezone(JST).date():
        raise ValueError("model date follows its fixed generation cutoff")
    try:
        master = read_current_jp_master(
            current_master.section if current_master is not None else None,
            as_of=as_of,
            evaluation_time=evaluation_time,
        )
    except JQuantsProviderError:
        # An unreadable optional classification must not invalidate independently sealed inputs.
        master = None
    price_through = min(as_of, latest_eligible_close_date(cutoff))
    if price_identity is not None and (
        as_of == cutoff.astimezone(JST).date() or as_of == latest_eligible_close_date(cutoff)
    ):
        with closing(connect_read_only(path)) as connection:
            price_through = available_price_through(connection, through=price_through, at=cutoff)
    documents: dict[str, list[JQuantsFinancialSummary]] = defaultdict(list)
    for row in financial_input.documents:
        documents[row.ticker].append(row)
    if tickers is not None:
        subjects = tuple(sorted({normalize_ticker(ticker) for ticker in tickers}))
    else:
        classifications = master.securities if master is not None else {}
        # An absent listing is not negative issuer evidence; a known ETF is not a company.
        eligible = {
            ticker for ticker, security in classifications.items() if is_tse_target(security)
        }
        with closing(connect_read_only(path)) as connection:
            connection.execute("BEGIN")
            effective_delistings = read_effective_delistings(connection, as_of=as_of, cutoff=cutoff)
        # A dated exchange event can supersede an older roster or holiday close.
        # Reused codes need independent listing or both price and company filing
        # observations on/after the event, not the previous issuer's old report.
        stale_listings = {
            ticker
            for ticker in eligible
            if master is not None
            and ticker in effective_delistings
            and master.as_of < effective_delistings[ticker]
        }
        observed = _priced_unlisted_issuers(
            path,
            as_of=as_of,
            price_through=price_through,
            documents=documents,
            classified=classifications.keys() - stale_listings,
            effective_delistings=effective_delistings,
        )
        subjects = tuple(sorted((eligible - stale_listings) | observed))
    read_prices = partial(
        _read_market_price_inputs, path, as_of=price_through, subjects=subjects, master=master
    )
    monex_seeds: dict[str, MonexEPSSeed] = {}
    with ExitStack() as reads, closing(connect_read_only(path)) as connection:
        connection.execute("BEGIN")
        # Only fixed native EDINET waits on archives. The other lane reads the same
        # private seal, with its own read-only connections and no remote requests.
        price_read = _schedule_price_read(reads, read_prices) if edinet_input is not None else None
        phase_started = _phase_progress("edinet_comparisons")
        filing_history = ObservedFilingHistory.read(connection, through=as_of)
        comparisons = read_comparison_population(
            connection,
            filing_history=filing_history,
            as_of=as_of,
            tickers=subjects,
            known_at=evaluation_time,
            archives=edinet_input.archives if edinet_input is not None else None,
            prior_observations=comparison_evidence.observations(
                tickers=subjects, known_at=evaluation_time, monex_seeds=monex_seeds
            )
            if comparison_evidence is not None
            else (),
            diagnostics=sys.stderr,
        )
        _phase_progress("edinet_comparisons", phase_started)
        edinet = EDINETReader(path).load_metric_records(as_of, filing_history=filing_history)
        cash_bridge_sources = (
            select_cash_bridge_sources(filing_history, edinet, edinet_input.archives, cutoff)
            if edinet_input is not None
            else {}
        )
        phase_started = _phase_progress("pdf_financials")
        pdf_statements = read_pdf_statements(
            connection, as_of=as_of, tickers=subjects, known_at=evaluation_time
        )
        forecast_pdfs = read_forecast_pdfs(
            connection, as_of=as_of, tickers=subjects, known_at=evaluation_time
        )
        capital_action_observations = read_capital_action_observations(
            connection,
            as_of=as_of,
            tickers=subjects,
            known_at=cutoff,
            issuer_names=(
                {ticker: security.name for ticker, security in master.securities.items()}
                if master is not None
                else None
            ),
        )
        completed_actions = capital_action_observations.completed
        if edinet_input is not None and completed_actions:
            # Reuse the already selected current/preceding annual family.
            # Do not search or retrieve unrelated issuers' original archives.
            prior_ids = {
                cash_bridge_sources[ticker].annual.doc_id
                for ticker in completed_actions
                if ticker in cash_bridge_sources
            }
            prior_periods = {}
            for filing in filing_history.filings:
                if filing["docID"] in prior_ids:
                    start, end = document_period(filing)
                    if start is not None and end is not None:
                        prior_periods[filing["docID"]] = (start, end)
            completed_actions = {
                ticker: bind_existing_consolidated_exchanges(
                    actions,
                    edinet.get(ticker),
                    edinet_input.archives,
                    cutoff=cutoff,
                    as_of=as_of,
                    preceding_annual=(
                        cash_bridge_sources[ticker].annual
                        if ticker in cash_bridge_sources
                        else None
                    ),
                    preceding_period=(
                        prior_periods.get(cash_bridge_sources[ticker].annual.doc_id)
                        if ticker in cash_bridge_sources
                        else None
                    ),
                )
                for ticker, actions in completed_actions.items()
            }
        if edinet_input is not None:
            capital_reports = bind_completed_edinet_capital_reports(
                edinet_input,
                filing_history,
                connection,
                tickers=subjects,
                as_of=as_of,
                cutoff=cutoff,
            )
            for ticker, reports in capital_reports.items():
                completed_actions[ticker] = (*completed_actions.get(ticker, ()), *reports)
        # Keep the results, not the full filing graph, through model assembly.
        del filing_history
        nonpublic_events = read_nonpublic_events(connection, as_of=as_of, cutoff=cutoff)
        listing_exits = read_listing_exit_designations(connection, as_of=as_of, cutoff=cutoff)
        special_cautions = read_special_caution_designations(connection, as_of=as_of, cutoff=cutoff)
        filing_deadlines = read_filing_deadline_extensions(connection, as_of=as_of, cutoff=cutoff)
        _phase_progress("pdf_financials", phase_started)
        # Observe the price error only after all preceding disclosures succeeded.
        price_inputs = read_prices() if price_read is None else price_read.result()
    monex_window = MonexGenerationWindow(as_of=as_of, received_through=cutoff)
    histories = read_observation_population(
        path,
        tickers=subjects,
        cutoff=evaluation_time,
        monex_window=monex_window,
    )
    latest = {
        ticker: price_anchor
        for ticker, history in histories.items()
        if (price_anchor := latest_monex(history.model_valuations)) is not None
    }
    # Both reads refer to this same sealed model input. Its on-disk origin can still
    # name the prior lake release; the generation records this seal and its new export.
    with (
        closing(connect_read_only(path))
        if selected_receipts is None
        else nullcontext(selected_receipts.connection)
    ) as connection:
        if selected_receipts is None:
            connection.execute("BEGIN")
        else:
            main = next(
                row[2] for row in connection.execute("PRAGMA database_list") if row[1] == "main"
            )
            if not main or Path(main).resolve() != path.resolve() or not connection.in_transaction:
                raise ValueError("selected receipts require the same sealed Market transaction")
        fiscal_eps = read_generation_monex_eps(
            connection,
            latest=latest,
            cutoff=monex_window.received_through,
            as_of=monex_window.as_of,
            prior_observed=monex_seeds,
            selected_receipts=selected_receipts,
        )

    def companies() -> Iterator[CompanyModelInputs]:
        for prices in _issuer_prices(path, subjects=subjects, shared=price_inputs):
            ticker = prices.ticker
            if (extensions := filing_deadlines.get(ticker)) is not None:
                prices.context["filing_deadline_extensions"] = extensions
            if (caution := special_cautions.get(ticker)) is not None:
                prices.context["special_caution_designation"] = caution
            if (designation := listing_exits.get(ticker)) is not None:
                prices.context["listing_exit_designation"] = designation
            if (event := nonpublic_events.get(ticker)) is not None:
                prices.context["nonpublic_event"] = event
            if (plan := capital_action_observations.listed_successor_plans.get(ticker)) is not None:
                prices.context["listed_successor_plan"] = asdict(plan)
            yield CompanyModelInputs(
                ticker=ticker,
                financial_documents=documents.get(ticker, ()),
                adjusted_bars=prices.bars,
                adjustment_events=prices.adjustment_events,
                sector=(
                    master.securities[ticker].sector_33
                    if master is not None and ticker in master.securities
                    else None
                ),
                edinet=edinet.get(ticker),
                cash_bridge_sources=cash_bridge_sources.get(ticker),
                comparisons=comparisons.get(ticker, ()),
                pdf_statements=pdf_statements.get(ticker, ()),
                forecast_pdfs=forecast_pdfs.get(ticker, ()),
                capital_actions=combine_completed_capital_witnesses(
                    completed_actions.get(ticker, ()),
                    bind_completed_edinet_capital_action(
                        edinet.get(ticker),
                        edinet_input.archives if edinet_input is not None else None,
                        cutoff,
                    ),
                ),
                price_path=prices.price_path,
                market_context=prices.context,
            )

    return generate_models(
        generation_id=generation_id,
        as_of=as_of,
        evaluation_time=evaluation_time,
        producer_recipe_sha256=producer_recipe_sha256,
        inputs={
            "market_snapshot": InputSnapshot(
                kind="sqlite_snapshot",
                reference=market_snapshot.ref.source_id,
                sha256=market_snapshot.ref.sha256,
            ),
            "market": InputSnapshot(
                kind="lake_release",
                reference=market_release.release_id,
                sha256=market_release.manifest_sha256,
            ),
            **({"economic": economic_input.identity} if economic_input is not None else {}),
            **(
                {"us_industry": us_industry_input(us_industry_context)}
                if us_industry_context is not None
                else {}
            ),
            **({"edinet": edinet_input.identity} if edinet_input is not None else {}),
            **({"calendar": calendar_identity} if calendar_identity is not None else {}),
            **(
                {"margin_alerts": margin_alerts_identity}
                if margin_alerts_identity is not None
                else {}
            ),
            **(
                {"short_sale_reports": short_sale_reports_identity}
                if short_sale_reports_identity is not None
                else {}
            ),
            **(
                {"master": current_master.input_identity()}
                if current_master is not None and master is not None
                else {}
            ),
            **({"price": price_identity} if price_identity is not None else {}),
            "financial": financial_input.identity,
        },
        financial_release=InputRelease(
            release_id=financial_input.identity.reference,
            manifest_sha256=financial_input.identity.sha256,
            collection_boundary="fixed_source_head",
        ),
        subjects=subjects,
        companies=companies(),
        trading_dates=price_inputs.calendar.trading_dates,
        expected_price_date=price_inputs.calendar.expected_price_date,
        ttm_rules=ttm_rules,
        external_observations=histories,
        monex_fiscal_eps=fiscal_eps,
        market_context={
            "market": build_market_snapshot(
                sqlite_path=path,
                asof_date=price_through,
                prepared=price_inputs.prepared,
            ),
            "benchmark_trend": None
            if price_inputs.prepared.benchmark_trend is None
            else price_inputs.prepared.benchmark_trend.to_dict(),
            **(
                {"reading": None, "tradingview_market": None}
                if economic_input is None
                else economic_input.context
            ),
            **({"us_industry": us_industry_context} if us_industry_context is not None else {}),
        },
        market_context_revision="shared-market-context-v26-filing-deadline-extensions",
        shared_market_context_revision="shared-market-context-v28-direct-job-openings",
        growth_start=growth_start,
    )
