"""保存済み入力の選定contextと初回照合。取得・書込・AI起動は行わない。"""

from __future__ import annotations

from contextlib import closing, nullcontext
from datetime import date, datetime
from math import isfinite
from pathlib import Path
from typing import Any, cast

from pydantic import TypeAdapter

from baibai_engine.investment_judgment.company_research.context import company_context_brief
from baibai_engine.investment_judgment.company_research.query import read_company_contexts
from baibai_engine.investment_judgment.judgment_retrospective.holdings import holding_review_history
from baibai_engine.investment_judgment.market_assessment.projection import assessment_projection
from baibai_engine.investment_judgment.market_assessment.query import latest_assessment
from baibai_engine.investment_judgment.workflow.book_prices import read_book_prices
from baibai_engine.investment_judgment.workflow.case_screening import (
    read_case_screening_from_connection,
)
from baibai_engine.investment_judgment.workflow.discovery import (
    PriceCoordinateMinimum,
    discovery_context,
)
from baibai_engine.investment_judgment.workflow.selection import (
    CaseScreening,
    ResearchRequest,
    validate_japanese_research_codes,
)
from baibai_engine.investment_judgment.workflow.selection_policy import research_capacity
from baibai_engine.machine_analysis.generation.contracts import GenerationMarket, ModelInputSlice
from baibai_engine.machine_analysis.screening.contracts import ScreeningResult
from baibai_engine.machine_analysis.screening.policies.economic_paths import EconomicPathSelection
from baibai_engine.machine_analysis.screening.policies.technical_financial import (
    TechnicalFinancialSelection,
)
from baibai_engine.portfolio.ledger.events import replay_events_through
from baibai_engine.portfolio.ledger.read import load_ledger_document
from baibai_engine.primitives.stocks import normalize_ticker, sector_33_peer_key
from baibai_engine.primitives.time import JST
from baibai_engine.storage.sqlite.application.paths import database_path
from baibai_engine.storage.sqlite.application.read import connect_read_only
from baibai_engine.storage.sqlite.machine_analysis import (
    connect_read_only as connect_runs_read_only,
)


def load_generated_selection_context(
    *,
    request: ResearchRequest,
    generation_id: str | None,
    screening_selection_id: str | None,
    research_as_of: date | None,
    known_at: datetime,
    runs_path: Path,
    db_path: Path | None,
    market: GenerationMarket = "JP",
    comparison_tickers: tuple[str, ...] = (),
    screening_page: int = 0,
    discovery_question: str | None = None,
    price_coordinate_min: PriceCoordinateMinimum | None = None,
    reported_pbr_max: float | None = None,
) -> dict[str, Any]:
    """保存された政策結果と同じ生成を読む。contextの取得で再選定しない。"""
    from baibai_engine.machine_analysis.generation.query import (
        read_research_model_inputs,
        read_research_model_inputs_from_connection,
    )
    from baibai_engine.machine_analysis.screening.discovery_index import (
        read_discovery_index_from_connection,
    )

    if known_at.utcoffset() is None:
        raise ValueError("input cutoff must have a timezone")
    if screening_page < 0:
        raise ValueError("screening page must be nonnegative")
    if market == "US":
        from baibai_engine.investment_judgment.workflow.us_selection_context import (
            read_us_discovery_context,
        )

        if (
            request.scope != "discover_new"
            or request.requested_tickers
            or comparison_tickers
            or price_coordinate_min is not None
            or reported_pbr_max is not None
        ):
            raise ValueError(
                "US selection-context expects discover_new without price or subject filters"
            )
        return read_us_discovery_context(
            path=runs_path,
            as_of=research_as_of,
            known_at=known_at,
            generation_id=generation_id,
            selection_id=screening_selection_id,
            page=screening_page,
            question=discovery_question,
        )
    comparison_tickers = tuple(normalize_ticker(ticker) for ticker in comparison_tickers)
    validate_japanese_research_codes((*request.requested_tickers, *comparison_tickers))
    as_of = research_as_of or known_at.astimezone(JST).date()
    if as_of > known_at.astimezone(JST).date():
        raise ValueError("Research date/cutoff is invalid")
    overview = request.scope == "discover_new"
    if reported_pbr_max is not None and (
        discovery_question != "reported_assets"
        or price_coordinate_min is not None
        or isinstance(reported_pbr_max, bool)
        or not isfinite(reported_pbr_max)
        or reported_pbr_max <= 0
    ):
        raise ValueError(
            "reported PBR needs a positive finite maximum and only the reported_assets question"
        )
    if price_coordinate_min is not None and discovery_question is None:
        raise ValueError("a price-coordinate comparison needs an explicit discovery question")
    if discovery_question is not None and (not overview or comparison_tickers):
        raise ValueError("discovery question requires new discovery without other views")
    if overview and screening_page and discovery_question is None:
        raise ValueError("choose a discovery question before paging")
    if (
        request.scope == "discover_new"
        and generation_id is not None
        and screening_selection_id is None
    ):
        raise ValueError("discovery requires an explicit saved screening selection")
    # 同じ応答に必要なRuns根拠を揃える。Appの保有と判断は別の正本・時計。
    resolve_publication = screening_selection_id is not None or generation_id is None
    with (
        closing(connect_runs_read_only(runs_path))
        if resolve_publication and runs_path.is_file()
        else nullcontext()
    ) as runs:
        if runs is not None:
            runs.execute("BEGIN")
        # 最新は一度だけ解決する。旧本文を読む権限を暗黙の最新IDに引き継がない。
        if resolve_publication:
            index = read_discovery_index_from_connection(
                runs,
                selection_id=screening_selection_id,
                as_of=as_of,
                known_at=known_at,
                expected_generation_id=generation_id,
            )
            if index.status == "no_publication" and screening_selection_id is not None:
                raise ValueError("unknown or not yet published screening selection")
            if index.status != "publication_without_index" or not (
                screening_selection_id is not None and (not overview or comparison_tickers)
            ):
                app = database_path(db_path)
                held, history = (
                    _ledger_positions(app, known_at, as_of, request.requested_tickers)
                    if index.status == "indexed" and request.scope == "review_positions"
                    else (None, None)
                )
                requested, comparisons = _evidence_subjects(request, held, comparison_tickers)
                detail = bool(comparison_tickers) or request.scope != "discover_new"
                if detail and screening_page:
                    raise ValueError(
                        "choose explicit company detail or one discovery question page"
                    )
                book_prices = None
                if index.status == "indexed" and reported_pbr_max is not None:
                    assert index.generation_id is not None
                    assert index.as_of is not None
                    assert runs is not None
                    book_prices = read_book_prices(
                        runs,
                        generation_id=index.generation_id,
                        as_of=index.as_of,
                        maximum=reported_pbr_max,
                        listings=index.listing_dates(),
                    )
                indexed = discovery_context(
                    index,
                    request=request,
                    as_of=as_of,
                    known_at=known_at,
                    path=runs_path,
                    db_path=db_path,
                    minimum=price_coordinate_min,
                    book_prices=book_prices,
                    question=discovery_question,
                    page=screening_page,
                    comparisons=comparisons if detail else None,
                )
                if indexed["status"] != "ready" or not detail:
                    return indexed
                assert index.generation_id is not None
                assert runs is not None
                models = read_research_model_inputs_from_connection(
                    runs, index.generation_id, targets=comparisons
                )
                if models is None:
                    raise ValueError("chosen model generation is unavailable")
                _validate_model_cutoff(models, as_of, known_at)
                indexed["model_inputs"] = _model_context(models, set(comparisons))
                indexed.update(_judgments(app, comparisons, as_of, known_at))
                indexed["requested_tickers"] = requested
                if request.scope == "review_positions":
                    indexed["capacity"] = research_capacity(
                        request.scope, len(held or ())
                    ).model_dump(mode="json")
                    indexed.update(_holding_context(request, held, history))
                return indexed
            generation_id = index.generation_id
        if generation_id is None:
            raise ValueError("an explicit generation is required")
        if screening_page:
            raise ValueError("choose explicit company detail or one discovery question page")
        app_path = database_path(db_path)
        held, history = (
            _ledger_positions(app_path, known_at, as_of, request.requested_tickers)
            if request.scope == "review_positions"
            else (None, None)
        )
        requested, comparisons = _evidence_subjects(request, held, comparison_tickers)
        detail_targets = set(comparisons)

        finite_evidence = None
        if screening_selection_id is not None:
            assert runs is not None
            fixed = read_case_screening_from_connection(
                runs,
                screening_selection_id,
                subjects=tuple(sorted(detail_targets)),
                known_at=known_at,
                expected_generation_id=generation_id,
            )
            if fixed is None:
                raise ValueError("screening publication unavailable for the chosen generation")
            finite_evidence = _archived_subject_evidence(fixed[0], fixed[1], detail_targets)
        models = (
            read_research_model_inputs(generation_id, targets=comparisons, path=runs_path)
            if runs is None
            else read_research_model_inputs_from_connection(
                runs, generation_id, targets=comparisons
            )
        )
        if models is None:
            raise ValueError("chosen model generation is unavailable")
        _validate_model_cutoff(models, as_of, known_at)
        model_inputs = _model_context(models, detail_targets)
        return {
            "schema_version": 3,
            "status": "ready",
            **(
                {"read_cost": "explicit_full_saved_publication"}
                if screening_selection_id is not None
                else {}
            ),
            "request": request.model_dump(mode="json"),
            "research_as_of": as_of.isoformat(),
            "input_known_at": known_at.isoformat(),
            "generation_id": generation_id,
            "screening_selection_id": screening_selection_id,
            "capacity": research_capacity(request.scope, len(held or ())).model_dump(mode="json"),
            "screening": finite_evidence,
            "candidate_tickers": [],
            "candidate_order_semantics": "explicit_subjects_not_screening_candidates",
            "requested_tickers": requested,
            **(
                _holding_context(request, held, history)
                if request.scope == "review_positions"
                else {}
            ),
            "model_inputs": model_inputs,
            **_judgments(app_path, comparisons, as_of, known_at),
        }


def _evidence_subjects(
    request: ResearchRequest, held: tuple[str, ...] | None, comparisons: tuple[str, ...]
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    requested = request.requested_tickers or held or ()
    targets = set(requested)
    if request.scope == "review_positions":
        targets.intersection_update(held or ())
    # A named contrast is not a requested holding and never changes its status.
    return requested, tuple(sorted(targets.union(comparisons)))


def _holding_context(
    request: ResearchRequest, held: tuple[str, ...] | None, history: dict[str, object] | None
) -> dict[str, Any]:
    return {
        "held_tickers": held,
        "holding_review_history": history,
        "holding_scope": "no_ledger_record"
        if held is None
        else "current_ledger_replayed_to_fact_cutoff",
        **(
            {
                "requested_not_held": None
                if held is None
                else sorted(set(request.requested_tickers) - set(held))
            }
            if request.requested_tickers
            else {}
        ),
    }


def _archived_subject_evidence(
    published_at: datetime, selection: CaseScreening, tickers: set[str]
) -> dict[str, Any]:
    """固定の旧原本は一つの圧縮本文。証拠は指定銘柄分だけ、保存時のまま返す。"""
    result = selection.result
    # read_case_screening already retained only the subjects actually requested.
    original = TypeAdapter[ScreeningResult](ScreeningResult).dump_python(result, mode="json")
    if isinstance(result, TechnicalFinancialSelection):
        present = {row.ticker for row in result.rows}
        evidence = {
            "comparison_rows": sorted(original["rows"], key=lambda row: row["ticker"]),
            "technical_policy_id": result.technical_policy_id,
            "financial_policy_id": result.financial_policy_id,
        }
    elif isinstance(result, EconomicPathSelection):
        present = set(result.tickers)
        evidence = {"cards": original["cards"]}
    elif "views" in original:  # Other retained pre-index form: the two as-published views.
        present = set(result.tickers)
        evidence = {"views": original["views"]}
    else:
        raise ValueError("expected an unindexed historical screening publication")
    return {
        "source_sha256": selection.source_sha256,
        "published_at": published_at.isoformat(),
        "scope": "explicit_subjects_of_saved_publication",
        "policy": original["policy"],
        "not_in_saved_rows": sorted(tickers - present),
        "outside_universe": sorted(tickers.difference(selection.universe_tickers)),
        **evidence,
    }


def _judgments(
    app: Path, tickers: tuple[str, ...], as_of: date, known_at: datetime
) -> dict[str, Any]:
    market = latest_assessment(app, as_of=as_of, known_at=known_at)
    return {
        "saved_company_context": {
            ticker: company_context_brief(item)
            for ticker, item in read_company_contexts(
                app, tickers=tickers, as_of=as_of, known_at=known_at
            ).items()
        },
        "saved_market_context_assessment": None
        if market is None
        else assessment_projection(market, as_of=as_of),
    }


def _ledger_positions(
    app_path: Path, known_at: datetime, review_as_of: date, requested: tuple[str, ...]
) -> tuple[tuple[str, ...] | None, dict[str, object] | None]:
    if not app_path.exists():
        return None, None
    with closing(connect_read_only(app_path)) as connection:
        connection.execute("BEGIN")
        ledger = load_ledger_document(connection)
        if ledger is None:
            return None, None
        state = replay_events_through(ledger.events, known_at)
        held = tuple(
            sorted(t for t, lots in state.lots.items() if any(lot.quantity > 0 for lot in lots))
        )
        selected = set(held).intersection(requested) if requested else set(held)
        return held, holding_review_history(
            connection, ledger, selected, as_of=review_as_of, known_at=known_at
        )


def _validate_model_cutoff(models: ModelInputSlice, as_of: date, known_at: datetime) -> None:
    if models.as_of > as_of or models.evaluation_time > known_at:
        raise ValueError("chosen generation is after the research cutoff")


def _withhold_unclassified_sector_peer(payload: dict[str, Any]) -> bool:
    master = payload.get("master")
    sector = master.get("sector_33") if isinstance(master, dict) else None
    relative = payload.get("relative")
    if sector_33_peer_key(sector) is not None or not isinstance(relative, dict):
        return False
    if not isinstance(relative.get("sector"), dict):
        return False
    # 旧保存に架空の「その他同業」があっても、比較未成立を相対騰落にしない。
    relative["sector"] = None
    relative["sector_unavailable_reason"] = "unclassified_sector"
    return True


def _valuation_price_warning(model: dict[str, Any]) -> dict[str, str] | None:
    if not isinstance(price := model.get("earnings_price"), dict):
        return None
    observed, expected = price.get("price_date"), model.get("expected_price_date")
    if not isinstance(observed, str) or not isinstance(expected, str):
        return None
    try:
        observed_day, expected_day = date.fromisoformat(observed), date.fromisoformat(expected)
    except ValueError:
        return None
    if observed_day == expected_day:
        return None
    return {
        "observed_price_date": observed_day.isoformat(),
        "expected_price_date": expected_day.isoformat(),
        "interpretation": "The recorded price is from the observed session, not the expected one; "
        "do not compare any price-based valuation metrics as same-session ratios.",
    }


def _valuation_scope_warning(model: dict[str, Any]) -> dict[str, object] | None:
    financial = model.get("financial")
    if not isinstance(financial, dict):
        return None
    balances, book = financial.get("edinet_reported_balances"), financial.get("book_equity")
    if not isinstance(balances, dict) or not isinstance(book, dict):
        return None
    edinet, jquants = balances.get("consolidation_basis"), book.get("statement_basis")
    if edinet == "non_consolidated":
        edinet = "nonconsolidated"
    scopes = ("consolidated", "nonconsolidated")
    if edinet not in scopes or jquants not in scopes or edinet == jquants:
        return None
    ratios = [
        name
        for name in ("ev_ebitda", "net_cash_to_market_cap")
        if type(value := financial.get(name)) is int or (type(value) is float and isfinite(value))
    ]
    if not ratios:
        return None
    return {
        "edinet_balance_scope": edinet,
        "jquants_book_scope": jquants,
        "affected_ratios": ratios,
        "interpretation": (
            "EDINETの現金・負債と短信の簿価で連結範囲が異なります。"
            "記録された倍率を同じ範囲の資産・債務評価として比較しないでください。"
        ),
    }


def _label_selected_annual_ratios(payload: dict[str, Any]) -> None:
    financial = payload.get("financial")
    if not isinstance(financial, dict):
        return
    flows = financial.get("edinet_reported_flows")
    if not isinstance(flows, dict) or flows.get("period_kind") != "annual":
        return
    scope = flows.get("consolidation_basis")
    scope_fields = (
        {"consolidation_basis": scope} if scope in ("consolidated", "non_consolidated") else {}
    )
    ratios = financial.get("reported_cash_flow_basis", financial)
    annual = ratios.get("reported_annual_fcf_yield")
    if isinstance(annual, dict):
        annual.update(scope_fields)
    period = flows.get("filing_fiscal_period")
    if (
        financial.get("ev_ebitda") is not None
        and isinstance(period, dict)
        and period.get("start")
        and period.get("end")
    ):
        # The multiple uses today's EV; only EBITDA is from this filing year.
        financial["ev_ebitda_denominator"] = {
            "filing_fiscal_period": period,
            "reported_period_quality": financial.pop("ttm_quality_ev_ebitda", None),
            **scope_fields,
        }


def _model_context(models: ModelInputSlice, detail_targets: set[str]) -> dict[str, Any]:
    from baibai_engine.investment_judgment.workflow.generated_inputs import project_generated_inputs

    model_inputs = cast(
        dict[str, Any],
        project_generated_inputs(models, full_growth_tickers=detail_targets),
    )
    # Selection未保存のcontextは、現存する固定generationを参照する。
    # prepare後の投影だけがapplication DB内のSelectionを参照できる。
    for name, identity in models.inputs.items():
        if identity.kind == "native_l1":
            entry = model_inputs["analysis_source"]["inputs"][name]
            entry["generation_input_ref"] = {
                "generation_id": models.generation_id,
                "json_pointer": entry.pop("full_result_ref").removeprefix("/inputs/generation"),
            }
    for model in models.models:
        if model.model_id == "company_growth" and model.subject in detail_targets:
            # 明示詳細は完全な原文で、省略した表示への参照はない。
            continue
        if model.model_id not in {"company_financials", "company_growth", "market_context"}:
            continue
        if models.subject_plan is None:
            payload = (
                model_inputs["market_context"]
                if model.subject == "market"
                else model_inputs["securities"][model.subject][model.model_id]
            )
        else:
            group = (
                "securities"
                if models.subject_plan[model.subject].scope == "stock"
                else "shared_subjects"
            )
            payload = model_inputs[group][model.subject]["models"][model.model_id]
        if (
            model.model_id == "company_financials"
            and models.market == "JP"
            and model.subject in detail_targets
            and (security := model_inputs["securities"].get(model.subject)) is not None
        ):
            # These notes belong only to selection; the fixed workspace projection
            # must stay byte-identical when resumed against the same saved inputs.
            _label_selected_annual_ratios(payload)
            warning = _valuation_price_warning(model.payload)
            if warning is not None:
                security["valuation_price_warning"] = warning
            scope_warning = _valuation_scope_warning(model.payload)
            if scope_warning is not None:
                security["valuation_scope_warning"] = scope_warning
        projected = payload.pop("full_result_ref", None) is not None
        if model.model_id == "market_context" and model.subject in detail_targets:
            projected |= _withhold_unclassified_sector_peer(payload)
        if projected:
            # A slice index need not match the full Generation's model order.
            payload["generation_model_ref"] = {
                "generation_id": models.generation_id,
                "subject": model.subject,
                "model_id": model.model_id,
            }
    return model_inputs
