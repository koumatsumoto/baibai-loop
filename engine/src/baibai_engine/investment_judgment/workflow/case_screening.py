"""一度発行された探索から、Caseが実際に使った行と当時の母集団を固定する。"""

import sqlite3
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import date, datetime
from pathlib import Path

from pydantic import TypeAdapter

from baibai_engine.investment_judgment.workflow.selection import CaseScreening, PopulationGroup
from baibai_engine.machine_analysis.generation.contracts import GeneratedModel, ModelInputSlice
from baibai_engine.machine_analysis.screening.contracts import (
    JPScreeningResult,
    USDiscoverySelection,
    USSelectionRow,
)
from baibai_engine.machine_analysis.screening.discovery_contract import DiscoverySelection
from baibai_engine.machine_analysis.screening.policies.economic_paths import EconomicPathSelection
from baibai_engine.machine_analysis.screening.policies.technical_financial import (
    TechnicalFinancialSelection,
)
from baibai_engine.machine_analysis.screening.selection_query import (
    ScreeningGenerationMismatch as ScreeningGenerationMismatch,
)
from baibai_engine.machine_analysis.screening.selection_query import (
    find_publication_header,
    read_case_publication_from_connection,
)
from baibai_engine.primitives.json import encode_json
from baibai_engine.storage.sqlite.machine_analysis import connect_read_only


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


def _state(value: object) -> str | None:
    return value if isinstance(value, str) else None


def read_case_screening(
    selection_id: str, *, subjects: tuple[str, ...], known_at: datetime, path: Path
) -> tuple[datetime, CaseScreening] | None:
    if not path.is_file():
        return None
    with closing(connect_read_only(path)) as connection:
        connection.execute("BEGIN")
        return read_case_screening_from_connection(
            connection, selection_id, subjects=subjects, known_at=known_at
        )


def read_case_screening_from_connection(
    connection: sqlite3.Connection,
    selection_id: str,
    *,
    subjects: tuple[str, ...],
    known_at: datetime,
    expected_generation_id: str | None = None,
) -> tuple[datetime, CaseScreening] | None:
    published = read_case_publication_from_connection(
        connection,
        selection_id=selection_id,
        known_at=known_at,
        expected_generation_id=expected_generation_id,
    )
    if published is None:
        return None
    published_at, digest, source = published
    used = set(subjects)
    result = source.result
    if isinstance(result, USDiscoverySelection):
        raise ValueError("Japanese case does not accept a US selection")
    finite: JPScreeningResult
    states: dict[tuple[str, str | None, str | None, bool | None], list[str]] = defaultdict(list)
    if isinstance(result, DiscoverySelection):
        # A planned row can explicitly have no models; absence of its identity is not equivalent.
        for entry in result.rows:
            states[
                entry["screening_lane"],
                entry["technical_state"],
                entry["financial_state"],
                entry["models_recorded"],
            ].append(entry["ticker"])
        finite = replace(result, rows=tuple(row for row in result.rows if row["ticker"] in used))
    elif isinstance(result, TechnicalFinancialSelection):
        for row in result.rows:
            states[
                row.screening_lane,
                _state(row.technical.get("state")),
                _state(row.financial_gate.get("state")),
                None,
            ].append(row.ticker)
        finite = replace(
            result,
            rows=tuple(row for row in result.rows if row.ticker in used),
            display_order=tuple(t for t in result.display_order if t in used),
        )
    elif isinstance(result, EconomicPathSelection):
        for card in result.cards:
            states["saved_card", None, None, None].append(card.ticker)
        finite = replace(result, cards=tuple(card for card in result.cards if card.ticker in used))
    else:
        for view in result.views:
            states[view.view_id, None, None, None].extend(row.ticker for row in view.companies)
        finite = replace(
            result,
            views=tuple(
                replace(view, companies=tuple(row for row in view.companies if row.ticker in used))
                for view in result.views
            ),
        )
    return published_at, CaseScreening(
        generation_id=source.generation_id,
        universe_tickers=source.universe_tickers,
        result=finite,
        price_inputs=source.price_inputs,
        source_sha256=digest,
        population_groups=tuple(
            PopulationGroup(scope, tech, fin, tuple(value), models)
            for (scope, tech, fin, models), value in states.items()
        ),
        legacy_candidate_count=None
        if isinstance(result, DiscoverySelection)
        else len(result.tickers),
    )


_CASE = TypeAdapter(CaseScreening)


def same_case_screening(saved: CaseScreening, canonical: CaseScreening) -> bool:
    # Python equality alone equates a true boolean with a numeric one in untyped evidence.
    return encode_json(_CASE.dump_python(saved, mode="json")) == encode_json(
        _CASE.dump_python(canonical, mode="json")
    )
