"""Read and verify explicitly selected US discovery candidates from a pinned Runs."""

from collections import Counter
from contextlib import closing
from datetime import date, datetime
from pathlib import Path
from sqlite3 import Connection
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import JsonValue, TypeAdapter, ValidationError

from baibai_engine.data_collection.providers.alpaca import is_alpaca_symbol
from baibai_engine.data_collection.providers.sec_filing_archive import SecFilingDocumentQuery
from baibai_engine.investment_judgment.workflow.case_screening import (
    SavedUSDiscoverySelection,
    read_latest_us_discovery_id_from_connection,
    read_us_discovery_selection_from_connection,
    reported_us_technical_adjusted_close,
    validate_saved_us_candidate_models,
)
from baibai_engine.investment_judgment.workflow.us_issuer_evidence import (
    CASH_PAYMENT_ROLES,
    ISSUER_OBSERVATIONS_ADAPTER,
    preceding_annual_scope,
    reported_balance_facts,
    reported_cash_issuer,
    reported_cash_payment_note,
    reported_cash_source,
    reported_latest_ytd,
    reported_revenue,
    reported_supplemental_cash_facts,
)
from baibai_engine.machine_analysis.generation.query import (
    read_research_slice,
    stream_generation_subjects_from_connection,
)
from baibai_engine.machine_analysis.observations.financials.sec_companyfacts import (
    SecIssuerUsdObservation,
    SecReportedBalanceFacts,
    SecRevenueAmbiguity,
    sec_filing_index_url,
)
from baibai_engine.machine_analysis.observations.stocks.listing_master import ListingKey
from baibai_engine.machine_analysis.screening.discovery_contract import REPORTED_CASH_GENERATION
from baibai_engine.machine_analysis.screening.us_financial_projection import USFinancialOperands
from baibai_engine.storage.sqlite.machine_analysis import connect_read_only

_PAGE_SIZE = 24
_NY = ZoneInfo("America/New_York")
_OPERANDS = TypeAdapter(USFinancialOperands)
_CANDIDATE_MODEL_IDS = ("technical_analysis", "company_financials")


def _financial_coverage(connection: Connection, saved: SavedUSDiscoverySelection) -> dict[str, Any]:
    # This uses model identity only, not the validity or completeness of its payload.
    subjects = {
        subject
        for (subject,) in connection.execute(
            "SELECT subject FROM generated_model WHERE generation_id=? AND model_id=?",
            (saved.metadata.generation_id, "company_financials"),
        )
    }
    states: Counter[str] = Counter()
    with_model: Counter[str] = Counter()
    without_model: Counter[str] = Counter()
    recovery: Counter[str] = Counter()
    model_count = 0
    for row in saved.result.rows:
        financial = row.financial
        assert financial is not None  # The multi-path selection contract checks every row.
        has_model = row.instrument_id in subjects
        model_count += has_model
        growth = financial.growth
        states[growth.state] += 1
        if growth.state == "input_unresolved":
            reasons = with_model if has_model else without_model
            reasons.update(dict.fromkeys(growth.missing, 1))
        if financial.recovery_input_gap is not None:
            recovery[financial.recovery_input_gap] += 1
    return {
        "models_saved": model_count,
        "models_missing": len(saved.result.rows) - model_count,
        "growth_states": dict(states),
        "reasons_with_model": dict(with_model),
        "reasons_without_model": dict(without_model),
        "recovery_input_gaps": dict(recovery),
    }


def read_us_discovery_context(
    *,
    path: Path,
    as_of: date | None,
    known_at: datetime,
    generation_id: str | None,
    selection_id: str | None,
    page: int,
    question: str | None = None,
    inspection_symbols: tuple[str, ...] = (),
    all_rows: bool = False,
) -> dict[str, Any]:
    if question not in (
        None,
        "earning_power",
        "operating_recovery",
        "financial_only",
        REPORTED_CASH_GENERATION,
        "input_gap",
        "universe",
    ):
        raise ValueError("unsupported US discovery question")
    if question == REPORTED_CASH_GENERATION and not all_rows:
        raise ValueError("US reported_cash_generation requires --all-screening-rows")
    if all_rows and (
        page
        or inspection_symbols
        or question not in ("universe", "input_gap", REPORTED_CASH_GENERATION)
    ):
        # Bulk export uses the existing compact inspection view, not candidate model bodies.
        raise ValueError(
            "full US export requires a compact inspection question without company detail"
        )
    if inspection_symbols:
        if question != "universe" or selection_id is None or page:
            raise ValueError("US --ticker requires a pinned universe inspection without paging")
        if not all(is_alpaca_symbol(symbol) for symbol in inspection_symbols):
            raise ValueError("US --ticker requires an exact Alpaca symbol")
    cutoff_day = known_at.astimezone(_NY).date()
    as_of = as_of or cutoff_day
    if as_of > cutoff_day:
        raise ValueError("US Research date exceeds the New York cutoff date")
    if (page or generation_id is not None) and selection_id is None:
        raise ValueError("pin --screening-selection-id for a later page or explicit generation")
    base = {
        "market": "US",
        "research_as_of": as_of.isoformat(),
        "input_known_at": known_at.isoformat(),
    }
    if path.is_file():
        with closing(connect_read_only(path)) as connection:
            connection.execute("BEGIN")
            saved = read_us_discovery_selection_from_connection(
                connection,
                selection_id=selection_id,
                as_of=as_of,
                known_at=known_at,
                expected_generation_id=generation_id,
            )
            if saved is not None:
                return {
                    **base,
                    **_read_page(
                        connection,
                        saved,
                        page,
                        question,
                        frozenset(inspection_symbols),
                        all_rows=all_rows,
                    ),
                }
    if selection_id is not None:
        raise ValueError("unknown or not yet published US screening selection")
    return {
        **base,
        "status": "inputs_required",
        "reason": "no_saved_us_selection",
        "discovery_question": question,
    }


def _read_page(
    connection: Connection,
    saved: SavedUSDiscoverySelection,
    page: int,
    question: str | None,
    inspection_symbols: frozenset[str],
    *,
    all_rows: bool = False,
) -> dict[str, Any]:
    multi = saved.result.includes_financial_screening
    cash_question = question == REPORTED_CASH_GENERATION
    inspection = question in ("input_gap", "universe") or cash_question
    if question is not None and (not inspection or cash_question) and not multi:
        raise ValueError("the saved US selection contains no financial screening")
    admitted = (row for row in saved.result.rows if row.admits_research)
    cash_details: dict[str, dict[str, object]] | None = None
    cash_scope: dict[str, int] | None = None
    cash_prices: dict[str, dict[str, object]] = {}
    if cash_question:
        cash_details, cash_scope = _read_reported_annual_cash(connection, saved)
        matched = tuple(row for row in saved.result.rows if row.instrument_id in cash_details)
    elif question == "universe":
        matched = (
            tuple(row for row in saved.result.rows if row.symbol in inspection_symbols)
            if inspection_symbols
            else saved.result.rows
        )
    elif question == "input_gap":
        # An ordinary negative is not missing data. A technical-only publication
        # never promised any financial inputs; do not turn that into a per-stock gap.
        matched = tuple(
            row
            for row in saved.result.rows
            if row.technical_state == "unavailable" or row.financial_input_unresolved
        )
    elif question is None:
        matched = tuple(admitted)
    elif question == "financial_only":
        # テクニカル未判定でも財務から調べられる。未判定を不成立には変えない。
        matched = tuple(row for row in admitted if row.technical_state != "matched")
    elif question == "earning_power":
        matched = tuple(
            row
            for row in admitted
            if row.financial and "profit_growth" in row.financial.growth.matched_paths
        )
    else:
        matched = tuple(
            row
            for row in admitted
            if row.financial
            and (
                "operating_recovery" in row.financial.growth.matched_paths
                or row.financial.operating_recovery is not None
            )
        )
    start = page * _PAGE_SIZE
    if page and start >= len(matched):
        raise ValueError("US discovery page exceeds the saved selection")
    rows = matched if inspection_symbols or all_rows else matched[start : start + _PAGE_SIZE]
    if cash_details is not None and rows:
        # Only returned inspection subjects need another model; don't re-read their finances.
        technical = read_research_slice(
            connection,
            saved.metadata,
            targets=tuple(row.instrument_id for row in rows),
            stock_model_ids=("technical_analysis",),
        )
        models = {model.subject: model for model in technical.models}
        cash_prices = {
            row.instrument_id: reported_us_technical_adjusted_close(
                models.get(row.instrument_id), row, price_session=saved.price_session
            )
            for row in rows
        }
    fixed_page = {
        "generation_id": saved.metadata.generation_id,
        "screening_selection_id": saved.selection_id,
        "selection_sha256": saved.sha256,
        "published_at": saved.published_at.isoformat(),
        "price_session": saved.price_session,
        "model_evaluated_at": saved.evaluated_at,
        "universe_count": len(saved.result.rows),
        "page": page,
        "next_page": page + 1 if start + len(rows) < len(matched) else None,
    }
    if inspection:
        # A view over the saved index, not a new selection. In particular, it
        # must not lend a non-admitted stock the provenance of a formal candidate.
        return {
            **fixed_page,
            "status": "ready",
            "purpose": "screening_input_inspection",
            "discovery_question": question,
            "financial_screening_included": multi,
            **(
                {"financial_coverage": _financial_coverage(connection, saved)}
                if multi and not inspection_symbols and not cash_question
                else {}
            ),
            **({"reported_cash_inspection_scope": cash_scope} if cash_scope is not None else {}),
            "subject_count": len(matched),
            **(
                {"outside_universe": sorted(inspection_symbols - {row.symbol for row in matched})}
                if inspection_symbols
                else {}
            ),
            "subjects": [
                {
                    **row.model_dump(mode="json"),
                    "admits_research": row.admits_research,
                    **(
                        {
                            "reported_annual_cash_generation": cash_details[row.instrument_id],
                            "reported_technical_adjusted_close": cash_prices[row.instrument_id],
                        }
                        if cash_details is not None
                        else {}
                    ),
                }
                for row in rows
            ],
        }
    evidence = (
        read_research_slice(
            connection,
            saved.metadata,
            targets=tuple(r.instrument_id for r in rows),
            stock_model_ids=_CANDIDATE_MODEL_IDS,
        )
        if rows
        else None
    )
    candidates = []
    for row in rows:
        model, financial = validate_saved_us_candidate_models(evidence, row)
        candidates.append(
            {
                "instrument_id": row.instrument_id,
                "primary_mic": row.primary_mic,
                "symbol": row.symbol,
                "technical_state": row.technical_state,
                # A retained split mark does not establish a traded close.
                "price_ready": row.price_ready,
                "missing_current": row.missing_current,
                "technical_model": model.model_dump(mode="json") if model else None,
                **(
                    {
                        "financial_screening": row.financial.model_dump(mode="json"),
                        "financial_model": financial.model_dump(mode="json") if financial else None,
                    }
                    if row.financial
                    else {}
                ),
            }
        )
    return {
        "status": "ready",
        "purpose": "multi_path_discovery_only" if multi else "technical_discovery_only",
        **(
            {
                "discovery_question": question,
                "technical_matched_count": sum(
                    r.technical_state == "matched" for r in saved.result.rows
                ),
                "financial_candidate_count": sum(r.financial_candidate for r in saved.result.rows),
                "financial_input_unresolved_count": sum(
                    r.financial_input_unresolved for r in saved.result.rows
                ),
            }
            if multi
            else {}
        ),
        **fixed_page,
        "matched_count": len(matched),
        ("technical_not_matched_count" if multi else "not_matched_count"): sum(
            r.technical_state == "not_matched" for r in saved.result.rows
        ),
        ("technical_unavailable_count" if multi else "unavailable_count"): sum(
            r.technical_state == "unavailable" for r in saved.result.rows
        ),
        "price_ready_count": sum(r.price_ready for r in saved.result.rows),
        "missing_current_count": sum(r.missing_current for r in saved.result.rows),
        "candidates": candidates,
    }


def _reported_annual_cash_detail(
    payload: dict[str, JsonValue], *, price_session: date
) -> dict[str, object] | None:
    issuer = reported_cash_issuer(payload)
    if issuer is None or not isinstance(issuer.periodic, tuple):
        return None
    try:
        operands = _OPERANDS.validate_python(payload.get("operands"))
    except ValidationError:
        return None
    if operands.common_stock is not True or operands.issuer_cik != issuer.issuer_cik:
        return None
    if any(row.basis == "annual" for row in issuer.periodic):
        comparisons = issuer.periodic
        accession = issuer.periodic_accession
        report_end = issuer.periodic_period_end
        role = "selected_annual"
    elif (preceding := preceding_annual_scope(issuer)) is not None:
        comparisons, accession, report_end = preceding
        role = "preceding_annual"
    else:
        return None
    if not accession or report_end is None:
        return None
    rows = [
        r
        for r in comparisons
        if r.metric in ("operating_cash_flow", "ppe_cash_paid", "revenue") and r.basis == "annual"
    ]
    if len(rows) != 3:
        return None
    by_metric = {row.metric: row for row in rows}
    cash, paid, revenue = (
        by_metric.get("operating_cash_flow"),
        by_metric.get("ppe_cash_paid"),
        by_metric.get("revenue"),
    )
    if cash is None or paid is None or revenue is None:
        return None
    period = cash.current_period
    source = cash.current
    if (
        not period.fits_regular_fiscal_year
        or revenue.current_period != period
        or not isinstance(source, SecIssuerUsdObservation)
        or not isinstance(paid.current, SecIssuerUsdObservation)
    ):
        return None
    reported = reported_revenue(revenue.current, period, source=source)
    if reported is None:
        # A known missing or unresolved revenue definition cannot establish a
        # sales margin, but it need not discard the independent same-filing cash
        # and equipment payments. Contradictory source identities still fail.
        if isinstance(revenue.current, SecRevenueAmbiguity):
            if len(revenue.current.candidates) < 2 or any(
                reported_revenue(candidate, period, source=source) is None
                for candidate in revenue.current.candidates
            ):
                return None
            reason: str = revenue.current.reason
        elif revenue.current in ("no_fact_for_scope", "unmapped_concept_or_unit"):
            reason = revenue.current
        else:
            return None
        reported = {
            "revenue_usd": None,
            "revenue_concept": None,
            "revenue_unavailable_reason": reason,
        }
    elif not isinstance(amount := reported["revenue_usd"], int) or amount <= 0:
        return None
    kind, concept, interpretation = CASH_PAYMENT_ROLES[0]
    detail = reported_cash_payment_note(
        comparisons,
        issuer_cik=issuer.issuer_cik,
        accession=accession,
        report_end=report_end,
        kind=kind,
        concept=concept,
        interpretation=interpretation,
    )
    if not isinstance(detail, dict) or detail.get("period_kind") != "annual":
        return None
    net = detail.get("operating_cash_flow_after_ppe")
    if not isinstance(net, int) or net <= 0:
        return None
    prior = detail.get("prior")
    prior_period = cash.prior_period
    if (
        isinstance(prior, dict)
        and prior_period.fits_regular_fiscal_year
        and isinstance(cash.prior, SecIssuerUsdObservation)
        and isinstance(paid.prior, SecIssuerUsdObservation)
    ):
        prior_revenue = (
            reported_revenue(revenue.prior, prior_period, source=source)
            if revenue.prior_period == prior_period
            else None
        )
        prior = {**prior, **(prior_revenue or {"revenue_usd": None, "revenue_concept": None})}
    else:
        prior = None
    cap = operands.capitalization
    capitalization = (
        str(cap.amount_usd)
        if cap is not None
        and (cap.issuer_cik, cap.price_session) == (issuer.issuer_cik, price_session)
        and cap.amount_usd.is_finite()
        and cap.amount_usd > 0
        else None
    )
    shares = issuer.reported_common_shares
    reported_shares = (
        ISSUER_OBSERVATIONS_ADAPTER.dump_python(
            issuer, mode="json", include={"reported_common_shares"}
        )["reported_common_shares"]
        if shares is not None and shares.filing.issuer_cik == issuer.issuer_cik
        else None
    )
    balance = reported_balance_facts(issuer)
    supplemental = reported_supplemental_cash_facts(
        comparisons, cash=cash, source=source, role=role
    )
    return {
        **detail,
        **reported,
        "annual_source_role": role,
        "prior": prior,
        "reported_common_shares": reported_shares,
        **({"latest_ytd": reported_latest_ytd(issuer)} if role == "preceding_annual" else {}),
        **({"reported_balance_facts": balance} if balance is not None else {}),
        **({"reported_supplemental_cash_facts": supplemental} if supplemental is not None else {}),
        **reported_cash_source(source),
        "operating_margin_applicable": operands.operating_margin_applicable,
        "issuer_capitalization_usd": capitalization,
    }


def _read_reported_annual_cash(
    connection: Connection, saved: SavedUSDiscoverySelection
) -> tuple[dict[str, dict[str, object]], dict[str, int]]:
    # Only this explicit compact inspection scans the existing financial models.
    # It never re-admits a security or infers current capitalization from a cover count.
    scope = {
        row.instrument_id: row
        for row in saved.result.rows
        if row.price_ready and row.financial is not None and row.financial.common_stock is True
    }
    details: dict[str, dict[str, object]] = {}
    models_read = 0
    if scope:
        with stream_generation_subjects_from_connection(
            connection,
            saved.metadata.generation_id,
            subjects=tuple(scope),
            model_ids=("company_financials",),
            market="US",
        ) as generated:
            if generated is None or generated[0] != saved.metadata:
                raise ValueError("US cash inspection differs from its saved generation")
            for subject, (model,) in generated[1]:
                row = scope[subject]
                payload = model.payload
                if (
                    payload.get("market"),
                    payload.get("primary_mic"),
                    payload.get("ticker"),
                    payload.get("source"),
                ) != ("US", row.primary_mic, row.symbol, "sec_edgar"):
                    raise ValueError("US cash inspection differs from its saved SEC model")
                models_read += 1
                if detail := _reported_annual_cash_detail(
                    payload, price_session=saved.metadata.as_of
                ):
                    details[subject] = detail
    return details, {"common_price_ready": len(scope), "financial_models_read": models_read}


def _earliest_sec_filing_citation(
    issuer_cik: str, accession: str, citations: tuple[tuple[str, datetime], ...]
) -> datetime | None:
    # A canonical document path supplies only the known accession's acceptance
    # floor, not proof that the cited file or financial claim was verified.
    matching = []
    for source, at in citations:
        try:
            query = SecFilingDocumentQuery(issuer_cik, accession, source.rsplit("/", 1)[-1])
        except ValueError:
            continue
        if source == query.url:
            matching.append(at)
    return min(matching, default=None)


def _check_selected_filing_clock(
    issuer_cik: str,
    raw: JsonValue,
    citations: tuple[tuple[str, datetime], ...],
) -> None:
    # A fragment locates text inside the same exact selected SEC archive document.
    citations = tuple((source.partition("#")[0], at) for source, at in citations)
    if not isinstance(raw, dict) or raw.get("issuer_cik") != issuer_cik:
        return
    accession = raw.get("periodic_accession")
    if not isinstance(accession, str):
        return
    observations = (
        ISSUER_OBSERVATIONS_ADAPTER.validate_python(raw)
        if raw.get("year_end_release") is not None or raw.get("preceding_annual_cash") is not None
        else None
    )
    if observations is not None and (release := observations.year_end_release) is not None:
        release_sources = (
            sec_filing_index_url(issuer_cik, release.release_accession),
            release.exhibit_url,
        )
        if any(source in release_sources and at < release.accepted_at for source, at in citations):
            raise ValueError("SEC filing citation precedes EDGAR acceptance")
    # A preceding annual source used in the cash research is independently
    # pinned. Its known EDGAR acceptance is also a floor for a same-filing citation.
    if observations is not None and (preceding := preceding_annual_scope(observations)):
        annual, prior_accession, _ = preceding
        prior_url = sec_filing_index_url(issuer_cik, prior_accession)
        prior_observed = _earliest_sec_filing_citation(issuer_cik, prior_accession, citations)
        if prior_observed is not None:
            prior_source = next(
                fact
                for row in annual
                for fact in (row.current, row.prior)
                if isinstance(fact, SecIssuerUsdObservation)
            )
            witness = prior_source.publicly_observed_by
            if (
                witness is not None
                and witness.index_url == prior_url
                and prior_observed < prior_source.filing.accepted_at
            ):
                raise ValueError("SEC filing citation precedes EDGAR acceptance")
    url = sec_filing_index_url(issuer_cik, accession)
    observed = _earliest_sec_filing_citation(issuer_cik, accession, citations)
    if observed is None:
        return
    if observations is None:
        observations = ISSUER_OBSERVATIONS_ADAPTER.validate_python(raw)
    periodic = observations.periodic
    if not isinstance(periodic, tuple):
        return
    columns = (column for pair in periodic for column in (pair.current, pair.prior))
    for column in columns:
        for fact in column.candidates if isinstance(column, SecRevenueAmbiguity) else (column,):
            if not isinstance(fact, SecIssuerUsdObservation):
                continue
            filing = fact.filing
            if (filing.issuer_cik, filing.accession) == (issuer_cik, accession):
                if observed < filing.accepted_at:
                    raise ValueError("SEC filing citation precedes EDGAR acceptance")
                return

    # A short comparative fiscal year may leave no comparable columns while
    # retaining the selected 10-K's independent balance or DEI share evidence.
    # Only its exact current filing/index witness supplies the acceptance floor.
    for evidence in (observations.reported_balance_facts, observations.reported_common_shares):
        if evidence is None:
            continue
        filing = evidence.filing
        witness = evidence.publicly_observed_by
        if (
            (filing.issuer_cik, filing.accession) != (issuer_cik, accession)
            or (witness.issuer_cik, witness.accession, witness.report_end, witness.index_url)
            != (issuer_cik, accession, observations.periodic_period_end, url)
            or (
                isinstance(evidence, SecReportedBalanceFacts)
                and evidence.measurement_date != observations.periodic_period_end
            )
            or not filing.receipt_id
            or not evidence.companyfacts_receipt_id
            or not witness.receipt_id
            or filing.accepted_at.utcoffset() is None
        ):
            continue
        if observed < filing.accepted_at:
            raise ValueError("SEC filing citation precedes EDGAR acceptance")
        return


def require_saved_us_candidate(
    path: Path,
    *,
    generation_id: str,
    selection_id: str,
    selection_sha256: str,
    session: date,
    selection_session: date | None = None,
    checked_at: datetime | None = None,
    known_at: datetime,
    listing: ListingKey,
    issuer_cik: str,
    financial_citations: tuple[tuple[str, datetime], ...] = (),
) -> str:
    """Verify the signed selection. Only the latest known selection may bridge a price-day lag."""
    with closing(connect_read_only(path)) as connection:
        connection.execute("BEGIN")
        saved = read_us_discovery_selection_from_connection(
            connection,
            selection_id=selection_id,
            as_of=session,
            known_at=known_at,
            expected_generation_id=generation_id,
        )
        if (
            saved is None
            or saved.selection_id != selection_id
            or saved.price_session != (selection_session or session).isoformat()
            or saved.sha256 != selection_sha256
        ):
            raise ValueError("report differs from its fixed US screening publication")
        if selection_session is not None and selection_session != session:
            # The original evidence must be knowable at the report cutoff. A later
            # publication in the supplied Runs may supersede it before a new save.
            latest_id = read_latest_us_discovery_id_from_connection(
                connection, as_of=session, known_at=checked_at or known_at
            )
            if latest_id != selection_id:
                raise ValueError("a newer US screening publication supersedes the delayed basis")
        # The selected row owns the model key. The current target list is not an
        # authority over the issuer, class or price observations already collected.
        matches = [item for item in saved.result.rows if (item.primary_mic, item.symbol) == listing]
        if len(matches) != 1 or not matches[0].admits_research:
            raise ValueError("report does not describe the selected US screening candidate")
        row = matches[0]
        models = read_research_slice(
            connection,
            saved.metadata,
            targets=(row.instrument_id,),
            stock_model_ids=_CANDIDATE_MODEL_IDS,
        )
        _, financial = validate_saved_us_candidate_models(models, row)
        if financial is not None:
            if financial.payload.get("issuer_cik") != issuer_cik:
                raise ValueError("report issuer differs from its selected SEC evidence")
            if financial_citations:
                _check_selected_filing_clock(
                    issuer_cik, financial.payload.get("issuer_observations"), financial_citations
                )
        return row.instrument_id
