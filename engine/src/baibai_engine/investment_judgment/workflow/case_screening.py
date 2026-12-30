"""米国株の調査が実際に使う、同じ世代の保存選抜とモデルを読む。"""

import sqlite3
from dataclasses import dataclass
from datetime import date, datetime
from math import isfinite

from baibai_engine.machine_analysis.generation.contracts import (
    GeneratedModel,
    GenerationMetadata,
    ModelInputSlice,
)
from baibai_engine.machine_analysis.screening.contracts import (
    USDiscoverySelection,
    USSelectionRow,
)
from baibai_engine.machine_analysis.screening.selection_query import (
    find_publication_header,
    read_case_for_header,
)


@dataclass(frozen=True, slots=True)
class SavedUSDiscoverySelection:
    selection_id: str
    metadata: GenerationMetadata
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
    saved = read_case_for_header(connection, header, market="US")
    if saved is None:
        raise ValueError("US discovery publication unavailable")
    publication, digest = saved
    result = publication.selection.result
    if not isinstance(result, USDiscoverySelection):
        raise ValueError("saved selection is not a US discovery publication")
    _, _, _, price_session, evaluated_at = header
    return SavedUSDiscoverySelection(
        publication.selection_id,
        publication.generation,
        price_session,
        evaluated_at,
        publication.published_at,
        digest,
        result,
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
    if model is None and row.technical_state == "matched":
        raise ValueError("US candidate differs from its saved technical evidence")
    if model is not None:
        _require_saved_us_technical_identity(model, row)
    financial = evidence.result("company_financials", row.instrument_id)
    if (financial is None and row.financial_candidate) or (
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


def _require_saved_us_technical_identity(model: GeneratedModel, row: USSelectionRow) -> None:
    if (
        model.model_id,
        model.subject,
        model.payload.get("market"),
        model.payload.get("primary_mic"),
        model.payload.get("ticker"),
        model.payload.get("price_source"),
    ) != (
        "technical_analysis",
        row.instrument_id,
        "US",
        row.primary_mic,
        row.symbol,
        "alpaca_sip_daily_split",
    ):
        raise ValueError("US candidate differs from its saved technical evidence")


def reported_us_technical_adjusted_close(
    model: GeneratedModel | None, row: USSelectionRow, *, price_session: str
) -> dict[str, object]:
    """Read the fixed model's adjusted close, not an unadjusted quote or a new selection."""
    result: dict[str, object] = {
        "status": "unavailable",
        "expected_price_date": price_session,
        "adjusted_close": None,
        "price_date": None,
    }
    if model is None:
        return {**result, "unavailable_reason": "technical_model_missing"}
    _require_saved_us_technical_identity(model, row)
    payload = model.payload
    result["price_source"] = payload["price_source"]
    path = payload.get("price_path")
    if not isinstance(path, dict):
        return {**result, "unavailable_reason": "price_path_missing"}
    state = path.get("current_row_state")
    result["current_row_state"] = state if isinstance(state, str) else None
    # The US producer explicitly records an unknown vendor adjustment vintage.
    if (
        payload.get("price_unit") != "USD_per_share"
        or payload.get("as_of") != price_session
        or payload.get("price_basis") != "price_adjusted_close"
        or payload.get("read_semantics") != "fixed_vendor_split_at_receipt_not_original_vintage"
        or path.get("as_of") != price_session
        or path.get("expected_price_date") != price_session
        or path.get("price_basis") != "price_adjusted_close"
        or path.get("row_state_basis") != "alpaca_sip_split_daily_ohlcv_and_trade_count"
        or path.get("read_semantics") != payload.get("read_semantics")
        or "adjustment_as_of" not in path
        or path["adjustment_as_of"] is not None
    ):
        return {**result, "unavailable_reason": "price_path_invalid"}
    result.update(
        price_basis=path["price_basis"],
        price_unit=payload["price_unit"],
        adjustment_as_of=path["adjustment_as_of"],
        read_semantics=path["read_semantics"],
    )
    if (
        not row.price_ready
        or row.missing_current
        or state != "priced"
        or path.get("freshness") != "current"
    ):
        return {**result, "unavailable_reason": "current_close_unavailable"}
    price = path.get("current_price")
    if (
        not isinstance(price, (int, float))
        or isinstance(price, bool)
        or (isinstance(price, float) and not isfinite(price))
        or price <= 0
        or path.get("latest_observed_price_date") != price_session
    ):
        return {**result, "unavailable_reason": "price_path_invalid"}
    return {
        **result,
        "status": "available",
        "unavailable_reason": None,
        "adjusted_close": price,
        "price_date": price_session,
    }
