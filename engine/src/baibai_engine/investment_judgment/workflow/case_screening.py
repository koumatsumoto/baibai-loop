"""米国株の調査で、保存した選抜と同じ世代のモデルを照合する。"""

import sqlite3
from dataclasses import dataclass
from datetime import date, datetime

from baibai_engine.machine_analysis.generation.contracts import GeneratedModel, ModelInputSlice
from baibai_engine.machine_analysis.screening.contracts import (
    USDiscoverySelection,
    USSelectionRow,
)
from baibai_engine.machine_analysis.screening.selection_query import (
    ScreeningGenerationMismatch as ScreeningGenerationMismatch,
)
from baibai_engine.machine_analysis.screening.selection_query import (
    find_publication_header,
    read_case_publication_from_connection,
)


@dataclass(frozen=True, slots=True)
class SavedUSDiscoverySelection:
    selection_id: str
    generation_id: str
    price_session: str
    evaluated_at: str
    published_at: datetime
    sha256: str
    result: USDiscoverySelection


def read_us_discovery_selection_from_connection(
    connection: sqlite3.Connection,
    *,
    selection_id: str | None,
    as_of: date,
    known_at: datetime,
    expected_generation_id: str | None,
) -> SavedUSDiscoverySelection | None:
    """Bind typed US screening evidence in the caller's Runs read transaction."""
    header = find_publication_header(
        connection,
        selection_id=selection_id,
        as_of=as_of,
        known_at=known_at,
        market="US",
        expected_generation_id=expected_generation_id,
    )
    if header is None:
        return None
    identity, _, generation, price_session, evaluated_at = header
    saved = read_case_publication_from_connection(
        connection,
        selection_id=identity,
        known_at=known_at,
        expected_generation_id=generation,
        market="US",
    )
    if saved is None:
        raise ValueError("US discovery publication unavailable")
    published, digest, selection = saved
    if not isinstance(selection.result, USDiscoverySelection):
        raise ValueError("saved selection is not a US discovery publication")
    return SavedUSDiscoverySelection(
        identity, generation, price_session, evaluated_at, published, digest, selection.result
    )


def read_latest_us_discovery_id_from_connection(
    connection: sqlite3.Connection, *, as_of: date, known_at: datetime
) -> str | None:
    """Read only the latest eligible US publication's ID in the same Runs snapshot."""
    header = find_publication_header(connection, market="US", as_of=as_of, known_at=known_at)
    return header[0] if header is not None else None


def validate_saved_us_candidate_models(
    evidence: ModelInputSlice | None, row: USSelectionRow
) -> tuple[GeneratedModel | None, GeneratedModel | None]:
    """Verify the evidence claimed by a saved row at either L3 entrance."""
    if evidence is None:
        raise ValueError("selected US model generation is unavailable")
    model = evidence.result("technical_analysis", row.instrument_id)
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
    financial = evidence.result("company_financials", row.instrument_id)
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
    return model, financial
