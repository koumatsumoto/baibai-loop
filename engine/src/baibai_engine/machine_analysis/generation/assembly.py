"""固定した入力から現行の日次モデルを組み立てる。取得・選定・保存はしない。"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime

from baibai_engine.machine_analysis.generation.contracts import (
    GeneratedModel,
    GenerationMetadata,
    GenerationSubject,
    InputSnapshot,
    ModelGenerationStream,
)
from baibai_engine.machine_analysis.generation.financial_models import (
    generate_financial_and_price_models,
)
from baibai_engine.machine_analysis.generation.runners.external_assessment import (
    generate_external_assessment,
)
from baibai_engine.machine_analysis.models.company_financials.metrics.models import TTMRules
from baibai_engine.machine_analysis.models.company_growth.models import InputRelease
from baibai_engine.machine_analysis.observations.external_assessments.history import (
    ObservationHistory,
)
from baibai_engine.machine_analysis.observations.external_assessments.models import (
    MonexEPSReceipt,
)
from baibai_engine.machine_analysis.observations.financials.capital_action_pdf import (
    CompletedCapitalAction,
)
from baibai_engine.machine_analysis.observations.financials.edinet_cash_bridge import (
    CashBridgeSources,
)
from baibai_engine.machine_analysis.observations.financials.edinet_comparison_models import (
    FilingComparisons,
)
from baibai_engine.machine_analysis.observations.financials.edinet_models import EdinetMetricRecord
from baibai_engine.machine_analysis.observations.financials.forecast_pdf import ForecastPdfEvidence
from baibai_engine.machine_analysis.observations.financials.jquants_models import (
    JQuantsFinancialSummary,
)
from baibai_engine.machine_analysis.observations.financials.pdf_statements import PdfStatement
from baibai_engine.machine_analysis.observations.prices.price_models import (
    JQuantsAdjustmentFactorEvent,
    PriceBar,
)
from baibai_engine.primitives.json import normalize_json_object
from baibai_engine.primitives.stocks import normalize_ticker


@dataclass(frozen=True, slots=True)
class CompanyModelInputs:
    ticker: str
    financial_documents: Sequence[JQuantsFinancialSummary]
    adjusted_bars: Sequence[PriceBar]
    adjustment_events: Sequence[JQuantsAdjustmentFactorEvent]
    sector: str | None
    edinet: EdinetMetricRecord | None = None
    price_path: dict[str, object] | None = None
    comparisons: Sequence[FilingComparisons] = ()
    pdf_statements: Sequence[PdfStatement] = ()
    forecast_pdfs: Sequence[ForecastPdfEvidence] = ()
    capital_actions: Sequence[CompletedCapitalAction] = ()
    cash_bridge_sources: CashBridgeSources | None = None
    market_context: dict[str, object] | None = None


def generate_models(
    *,
    generation_id: str,
    as_of: date,
    evaluation_time: datetime,
    inputs: dict[str, InputSnapshot],
    financial_release: InputRelease,
    subjects: Sequence[str],
    companies: Iterable[CompanyModelInputs],
    trading_dates: Sequence[date],
    expected_price_date: date | None,
    ttm_rules: TTMRules,
    external_observations: Mapping[str, ObservationHistory],
    monex_fiscal_eps: Mapping[str, MonexEPSReceipt] | None = None,
    market_context: dict[str, object] | None,
    market_context_revision: str,
    shared_market_context_revision: str | None = None,
    growth_start: date | None = None,
    producer_recipe_sha256: str | None = None,
) -> ModelGenerationStream:
    """各ownerへ共有入力を渡す。参照母集団を候補集合へ縮めない。

    市場/業種の参照母集団と価格basisは読取ownerが確定する。ここで個社queryを
    反復しない。外部/市場の入力が渡されない場合は未生成であり、0や正常値で埋めない。
    """
    tickers = tuple(normalize_ticker(ticker) for ticker in subjects)
    if len(tickers) != len(set(tickers)):
        raise ValueError("model generation requires unique companies")
    if not any(
        item.kind
        == (
            "native_l1"
            if financial_release.collection_boundary == "fixed_source_head"
            else "lake_release"
        )
        and item.reference == financial_release.release_id
        and item.sha256 == financial_release.manifest_sha256
        for item in inputs.values()
    ):
        raise ValueError("financial release must belong to the fixed generation inputs")
    # Model participation is owned by generation, not copied into L3 or Screening.
    company_model_ids = (
        "company_financials",
        "company_growth",
        "technical_analysis",
        "external_assessment",
        "market_context",
    )
    metadata = GenerationMetadata(
        schema_version=2,
        subject_plan={
            **{
                ticker: GenerationSubject(scope="stock", model_ids=company_model_ids)
                for ticker in tickers
            },
            "market": GenerationSubject(scope="market", model_ids=("market_context",)),
        },
        generation_id=generation_id,
        as_of=as_of,
        evaluation_time=evaluation_time,
        inputs=inputs,
        producer_recipe_sha256=producer_recipe_sha256,
    )

    def models() -> Iterator[GeneratedModel]:
        for ticker, company in zip(tickers, companies, strict=True):
            if normalize_ticker(company.ticker) != ticker:
                raise ValueError("company model stream differs from planned ticker order")
            yield from generate_financial_and_price_models(
                ticker=ticker,
                documents=company.financial_documents,
                adjusted_bars=company.adjusted_bars,
                adjustment_events=company.adjustment_events,
                trading_dates=trading_dates,
                expected_price_date=expected_price_date,
                sector=company.sector,
                as_of=as_of,
                input_release=financial_release,
                ttm_rules=ttm_rules,
                growth_start=growth_start,
                edinet=company.edinet,
                cash_bridge_sources=company.cash_bridge_sources,
                price_path=company.price_path,
                comparisons=company.comparisons,
                pdf_statements=company.pdf_statements,
                forecast_pdfs=company.forecast_pdfs,
                capital_actions=company.capital_actions,
            )
            history = external_observations.get(ticker)
            if history is not None:
                if history.ticker != ticker or history.cutoff > evaluation_time:
                    raise ValueError("external observation identity or cutoff differs")
                external = generate_external_assessment(
                    history,
                    evaluated_at=evaluation_time,
                    monex_fiscal_eps=monex_fiscal_eps.get(ticker) if monex_fiscal_eps else None,
                )
                yield GeneratedModel(
                    model_id="external_assessment",
                    subject=ticker,
                    calculation_revision=external.method_version,
                    payload=external.model_dump(mode="json"),
                )
            if company.market_context is not None:
                yield _market_model(ticker, company.market_context, market_context_revision)
        if market_context is not None:
            yield _market_model(
                "market",
                market_context,
                market_context_revision
                if shared_market_context_revision is None
                else shared_market_context_revision,
            )

    return ModelGenerationStream(metadata, tickers, models())


def _market_model(subject: str, payload: dict[str, object], revision: str) -> GeneratedModel:
    return GeneratedModel(
        model_id="market_context",
        subject=subject,
        calculation_revision=revision,
        payload=normalize_json_object(payload),
    )
