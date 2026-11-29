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
) -> dict[str, Any]:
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
                return {**base, **_read_page(connection, saved, page)}
    if selection_id is not None:
        raise ValueError("unknown or not yet published US screening selection")
    return {**base, "status": "inputs_required", "reason": "no_saved_us_selection"}


def _read_page(
    connection: Connection, saved: SavedUSTechnicalSelection, page: int
) -> dict[str, Any]:
    matched = tuple(row for row in saved.result.rows if row.technical_state == "matched")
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
        if model is None or (
            model.payload.get("market"),
            model.payload.get("primary_mic"),
            model.payload.get("ticker"),
            model.payload.get("price_source"),
        ) != ("US", row.primary_mic, row.symbol, "alpaca_sip_daily_split"):
            raise ValueError("US candidate differs from its saved technical evidence")
        candidates.append(
            {
                "instrument_id": row.instrument_id,
                "primary_mic": row.primary_mic,
                "symbol": row.symbol,
                "technical_model": model.model_dump(mode="json"),
            }
        )
    return {
        "status": "ready",
        "generation_id": saved.generation_id,
        "screening_selection_id": saved.selection_id,
        "selection_sha256": saved.sha256,
        "published_at": saved.published_at.isoformat(),
        "price_session": saved.price_session,
        "model_evaluated_at": saved.evaluated_at,
        "universe_count": len(saved.result.rows),
        "matched_count": len(matched),
        "not_matched_count": sum(r.technical_state == "not_matched" for r in saved.result.rows),
        "unavailable_count": sum(r.technical_state == "unavailable" for r in saved.result.rows),
        "price_ready_count": sum(r.price_ready for r in saved.result.rows),
        "missing_current_count": sum(r.missing_current for r in saved.result.rows),
        "page": page,
        "next_page": page + 1 if start + len(rows) < len(matched) else None,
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
