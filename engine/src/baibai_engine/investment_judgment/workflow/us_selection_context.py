"""Read and verify explicitly selected US discovery candidates from a pinned Runs."""

from contextlib import closing
from datetime import date, datetime
from pathlib import Path
from sqlite3 import Connection
from typing import Any
from zoneinfo import ZoneInfo

from baibai_engine.investment_judgment.workflow.case_screening import (
    SavedUSTechnicalSelection,
    read_us_technical_selection_from_connection,
)
from baibai_engine.machine_analysis.generation.query import (
    read_research_model_inputs_from_connection,
)
from baibai_engine.machine_analysis.observations.stocks.listing_master import ListingKey
from baibai_engine.storage.sqlite.machine_analysis import connect_read_only

_PAGE_SIZE = 24
_NY = ZoneInfo("America/New_York")


def read_us_discovery_context(
    *,
    path: Path,
    as_of: date | None,
    known_at: datetime,
    generation_id: str | None,
    selection_id: str | None,
    page: int,
    question: str | None = None,
) -> dict[str, Any]:
    if question not in (None, "earning_power", "operating_recovery", "input_gap", "universe"):
        raise ValueError("unsupported US discovery question")
    cutoff_day = known_at.astimezone(_NY).date()
    as_of = as_of or cutoff_day
    if as_of > cutoff_day:
        raise ValueError("US Research date exceeds the New York cutoff date")
    if (page or generation_id is not None) and selection_id is None:
        raise ValueError("pin --screening-selection-id for a later page or explicit generation")
    base = {
        "market": "US",
        "purpose": "screening_input_inspection"
        if question in ("input_gap", "universe")
        else "technical_discovery_only",
        "research_as_of": as_of.isoformat(),
        "input_known_at": known_at.isoformat(),
    }
    if path.is_file():
        with closing(connect_read_only(path)) as connection:
            connection.execute("BEGIN")
            saved = read_us_technical_selection_from_connection(
                connection,
                selection_id=selection_id,
                as_of=as_of,
                known_at=known_at,
                expected_generation_id=generation_id,
            )
            if saved is not None:
                return {**base, **_read_page(connection, saved, page, question)}
    if selection_id is not None:
        raise ValueError("unknown or not yet published US screening selection")
    return {**base, "status": "inputs_required", "reason": "no_saved_us_selection"}


def _read_page(
    connection: Connection, saved: SavedUSTechnicalSelection, page: int, question: str | None
) -> dict[str, Any]:
    multi = saved.result.includes_financial_screening
    inspection = question in ("input_gap", "universe")
    if question is not None and not inspection and not multi:
        raise ValueError("the saved US selection contains no financial screening")
    admitted = (row for row in saved.result.rows if row.admits_research)
    if question == "universe":
        matched = saved.result.rows
    elif question == "input_gap":
        # An ordinary negative is not missing data. A technical-only publication
        # never promised any financial inputs; do not turn that into a per-stock gap.
        matched = tuple(
            row
            for row in saved.result.rows
            if row.technical_state == "unavailable"
            or (
                row.financial is not None
                and (
                    row.financial.growth.state == "input_unresolved"
                    or row.financial.recovery_input_gap is not None
                )
            )
        )
    elif question is None:
        matched = tuple(admitted)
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
    rows = matched[start : start + _PAGE_SIZE]
    fixed_page = {
        "generation_id": saved.generation_id,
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
            "subject_count": len(matched),
            "subjects": [
                {**row.model_dump(mode="json"), "admits_research": row.admits_research}
                for row in rows
            ],
        }
    evidence = (
        read_research_model_inputs_from_connection(
            connection,
            saved.generation_id,
            targets=tuple(r.instrument_id for r in rows),
            market="US",
        )
        if rows
        else None
    )
    candidates = []
    for row in rows:
        model = evidence.result("technical_analysis", row.instrument_id) if evidence else None
        if (model is None and row.technical_state == "matched") or (
            model is not None
            and (
                model.payload.get("market"),
                model.payload.get("primary_mic"),
                model.payload.get("ticker"),
                model.payload.get("price_source"),
            )
            != ("US", row.primary_mic, row.symbol, "alpaca_sip_daily_split")
        ):
            raise ValueError("US candidate differs from its saved technical evidence")
        financial = evidence.result("company_financials", row.instrument_id) if evidence else None
        if (financial is None and row.financial is not None and row.financial.admits_research) or (
            financial is not None
            and (
                financial.payload.get("market"),
                financial.payload.get("primary_mic"),
                financial.payload.get("ticker"),
                financial.payload.get("source"),
            )
            != ("US", row.primary_mic, row.symbol, "sec_edgar")
        ):
            raise ValueError("US financial candidate differs from its saved SEC model")
        candidates.append(
            {
                "instrument_id": row.instrument_id,
                "primary_mic": row.primary_mic,
                "symbol": row.symbol,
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
        **(
            {
                "purpose": "multi_path_discovery_only",
                "discovery_question": question,
                "technical_matched_count": sum(
                    r.technical_state == "matched" for r in saved.result.rows
                ),
                "financial_candidate_count": sum(
                    bool(r.financial and r.financial.admits_research) for r in saved.result.rows
                ),
                "financial_input_unresolved_count": sum(
                    bool(r.financial and r.financial.growth.state == "input_unresolved")
                    for r in saved.result.rows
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


def require_saved_us_candidate(
    path: Path,
    *,
    generation_id: str,
    selection_id: str,
    selection_sha256: str,
    session: date,
    known_at: datetime,
    listing: ListingKey,
    instrument_id: str,
    issuer_cik: str,
) -> None:
    """Verify an explicitly selected subject and its evidence using one fixed Runs read."""
    with closing(connect_read_only(path)) as connection:
        connection.execute("BEGIN")
        saved = read_us_technical_selection_from_connection(
            connection,
            selection_id=selection_id,
            as_of=session,
            known_at=known_at,
            expected_generation_id=generation_id,
        )
        if (
            saved is None
            or saved.price_session != session.isoformat()
            or saved.sha256 != selection_sha256
        ):
            raise ValueError("report differs from its fixed US screening publication")
        row = next(
            (item for item in saved.result.rows if item.instrument_id == instrument_id), None
        )
        if (
            row is None
            or (row.primary_mic, row.symbol) != listing
            or instrument_id not in saved.result.tickers
        ):
            raise ValueError("report does not describe the selected US screening candidate")
        models = read_research_model_inputs_from_connection(
            connection, generation_id, targets=(instrument_id,), market="US"
        )
        if models is None:
            raise ValueError("selected US model generation is unavailable")
        technical = models.result("technical_analysis", instrument_id)
        if row.technical_state == "matched" and (
            technical is None
            or (
                technical.payload.get("market"),
                technical.payload.get("primary_mic"),
                technical.payload.get("ticker"),
                technical.payload.get("price_source"),
            )
            != ("US", *listing, "alpaca_sip_daily_split")
        ):
            raise ValueError("report differs from its selected US technical evidence")
        financial = models.result("company_financials", instrument_id)
        if financial is None:
            if row.technical_state != "matched":
                raise ValueError("financial candidate requires its saved SEC evidence")
            return
        payload = financial.payload
        if (
            payload.get("market"),
            payload.get("source"),
            payload.get("primary_mic"),
            payload.get("ticker"),
            payload.get("issuer_cik"),
        ) != ("US", "sec_edgar", *listing, issuer_cik):
            raise ValueError("report issuer differs from its selected SEC evidence")
