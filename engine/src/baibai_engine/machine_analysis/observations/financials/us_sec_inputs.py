"""Bind fixed SEC issuer evidence to exact Alpaca listing identities for US L2."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime

from baibai_engine.data_collection.providers.sec_edgar import (
    SecEdgarReceipt,
    SecReportedTicker,
    SecTickerExchangeReceipt,
    SecTickerExchangeRow,
    observe_reported_ticker,
    read_sec_ticker_exchange,
)
from baibai_engine.machine_analysis.observations.financials.sec_fiscal_observations import (
    SecFiscalQuarterInput,
    SecFiscalYearInput,
    SecIssuerFinancialObservations,
    observe_sec_issuer_financials,
)
from baibai_engine.machine_analysis.observations.stocks.alpaca_listing_input import (
    alpaca_research_ids_for_close,
)
from baibai_engine.machine_analysis.observations.stocks.listing_master import ListingKey
from baibai_engine.machine_analysis.observations.stocks.listing_master_file import (
    ALPACA_ASSETS_SOURCE,
    CurrentListingMarket,
)

_SEC_MIC = {
    "nasdaq": "XNAS",
    "nyse": "XNYS",
    "nyse american": "XASE",
    "nyse arca": "ARCX",
    "cboe bzx": "BATS",
}


@dataclass(frozen=True, slots=True)
class SecListingIssuer:
    listing_key: ListingKey
    directory_pointer: str
    reported_ticker: SecReportedTicker

    @property
    def issuer_cik(self) -> str:
        return self.reported_ticker.issuer_cik


@dataclass(frozen=True, slots=True)
class USSecInputs:
    directory_sha256: str | None
    directory_received_at: datetime | None
    by_instrument: dict[str, SecListingIssuer]
    by_issuer: dict[str, SecIssuerFinancialObservations]
    unbound: dict[str, str]


def _identities(
    rows: tuple[SecTickerExchangeRow, ...],
) -> dict[ListingKey, SecTickerExchangeRow | None]:
    matched: dict[ListingKey, SecTickerExchangeRow | None] = {}
    for row in rows:
        mic = _SEC_MIC.get(row.exchange.casefold())
        if mic is not None:
            key = (mic, row.ticker)
            prior = matched.setdefault(key, row)
            if prior is not None and prior.issuer_cik != row.issuer_cik:
                matched[key] = None
    return matched


def bind_us_sec_inputs(
    current: CurrentListingMarket,
    *,
    price_session: date,
    price_close_at: datetime,
    cutoff: datetime,
    directory: SecTickerExchangeReceipt | None,
    submissions: Mapping[str, SecEdgarReceipt],
    filings: Mapping[str, SecFiscalQuarterInput | SecFiscalYearInput],
) -> USSecInputs:
    """Keep stocks by their native UUID, and calculate entity-wide facts once per CIK.

    The SEC search directory proposes a CIK by exact primary venue and symbol.
    A fixed Submissions receipt corroborates that association; neither source
    proves a stock class or applies issuer facts to share-specific metrics.
    The identity evidence cannot predate the listing instance, but a validly
    linked issuer's historical statements only need to be public and received
    by the analysis cutoff.
    """
    if any(stamp.utcoffset() is None for stamp in (price_close_at, cutoff)):
        raise ValueError("US SEC binding requires timezone-aware clocks")
    cutoff, close = cutoff.astimezone(UTC), price_close_at.astimezone(UTC)
    if (
        current.source != ALPACA_ASSETS_SOURCE
        or current.slice.session != price_session
        or current.received_at >= close
        or close > cutoff
    ):
        raise ValueError("US SEC inputs require a fixed preclose master for the price session")
    scope = alpaca_research_ids_for_close(
        current, today_open=False, price_session=price_session, price_close_at=close, cutoff=cutoff
    )
    observed = {row.key: row.identity_observed_at for row in current.slice.rows}
    if len(observed) != len(current.slice.rows) or len(
        {instrument_id for _, instrument_id in scope}
    ) != len(scope):
        raise ValueError("US SEC inputs require unique listing and instrument IDs")

    rows = (
        "directory_missing"
        if directory is None
        else read_sec_ticker_exchange(directory, cutoff=cutoff)
    )
    if isinstance(rows, str):
        return USSecInputs(None, None, {}, {}, dict.fromkeys((i for _, i in scope), rows))
    assert directory is not None
    directory_received = directory.received_at.astimezone(UTC)
    candidates = _identities(rows)
    bindings: dict[str, SecListingIssuer] = {}
    unbound: dict[str, str] = {}
    for key, instrument_id in scope:
        candidate = candidates.get(key)
        if candidate is None:
            unbound[instrument_id] = (
                "issuer_ambiguous" if key in candidates else "issuer_not_listed"
            )
            continue
        submissions_receipt = submissions.get(candidate.issuer_cik)
        if submissions_receipt is None:
            unbound[instrument_id] = "submissions_missing"
            continue
        ticker = observe_reported_ticker(
            submissions_receipt,
            symbol=key[1],
            expected_cik=candidate.issuer_cik,
            expected_exchange=candidate.exchange,
            cutoff=cutoff,
        )
        if isinstance(ticker, str):
            unbound[instrument_id] = ticker
            continue
        first_seen = observed[key]
        assert first_seen is not None  # The price scope only returns verified identities.
        if min(ticker.received_at, directory_received) < first_seen.astimezone(UTC):
            unbound[instrument_id] = "evidence_predates_listing_identity"
            continue
        bindings[instrument_id] = SecListingIssuer(key, candidate.json_pointer, ticker)
    issuers = {binding.issuer_cik for binding in bindings.values()}
    periodic = observe_sec_issuer_financials(
        tuple(binding.reported_ticker for binding in bindings.values()),
        {cik: filings[cik] for cik in issuers if cik in filings},
        cutoff=cutoff,
    )
    return USSecInputs(
        directory.body_sha256,
        directory_received,
        bindings,
        {issuer.issuer_cik: issuer for issuer in periodic},
        unbound,
    )
