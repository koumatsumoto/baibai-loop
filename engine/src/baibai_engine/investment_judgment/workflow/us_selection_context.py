"""Research intake of saved US technical candidates. This is not formal US report admission."""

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
from baibai_engine.machine_analysis.screening.contracts import USMultiPathPolicy, USSelectionRow
from baibai_engine.machine_analysis.screening.us_financial_projection import US_FINANCIAL_REVISION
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
    if question not in (None, "earning_power", "operating_recovery"):
        raise ValueError("unsupported US discovery question")
    cutoff_day = known_at.astimezone(_NY).date()
    as_of = as_of or cutoff_day
    if as_of > cutoff_day:
        raise ValueError("US Research date exceeds the New York cutoff date")
    if (page or generation_id is not None) and selection_id is None:
        raise ValueError("pin --screening-selection-id for a later page or explicit generation")
    base = {
        "market": "US",
        "purpose": "technical_discovery_only",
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


def _select(row: USSelectionRow, question: str | None) -> bool:
    if question is None:
        return row.admits_research
    if row.financial is None:
        return False
    if question == "earning_power":
        return "profit_growth" in row.financial.growth.matched_paths
    return (
        "operating_recovery" in row.financial.growth.matched_paths
        or row.financial.operating_recovery is not None
    )


def _read_page(
    connection: Connection, saved: SavedUSTechnicalSelection, page: int, question: str | None
) -> dict[str, Any]:
    multi = isinstance(saved.result.policy, USMultiPathPolicy)
    if question is not None and not multi:
        raise ValueError("the saved US selection contains no financial screening")
    matched = tuple(row for row in saved.result.rows if _select(row, question))
    start = page * _PAGE_SIZE
    if page and start >= len(matched):
        raise ValueError("US discovery page exceeds the saved selection")
    rows = matched[start : start + _PAGE_SIZE]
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
        if (
            row.financial is not None
            and row.financial.admits_research
            and (
                financial is None
                or financial.calculation_revision != US_FINANCIAL_REVISION
                or (
                    financial.payload.get("market"),
                    financial.payload.get("primary_mic"),
                    financial.payload.get("ticker"),
                )
                != ("US", row.primary_mic, row.symbol)
            )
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
        "generation_id": saved.generation_id,
        "screening_selection_id": saved.selection_id,
        "selection_sha256": saved.sha256,
        "published_at": saved.published_at.isoformat(),
        "price_session": saved.price_session,
        "model_evaluated_at": saved.evaluated_at,
        "universe_count": len(saved.result.rows),
        "matched_count": len(matched),
        ("technical_not_matched_count" if multi else "not_matched_count"): sum(
            r.technical_state == "not_matched" for r in saved.result.rows
        ),
        ("technical_unavailable_count" if multi else "unavailable_count"): sum(
            r.technical_state == "unavailable" for r in saved.result.rows
        ),
        "price_ready_count": sum(r.price_ready for r in saved.result.rows),
        "missing_current_count": sum(r.missing_current for r in saved.result.rows),
        "page": page,
        "next_page": page + 1 if start + len(rows) < len(matched) else None,
        "candidates": candidates,
    }
