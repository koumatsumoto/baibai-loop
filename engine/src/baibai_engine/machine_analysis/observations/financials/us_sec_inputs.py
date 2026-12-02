"""Bind fixed SEC issuer evidence to exact Alpaca listing identities for US L2."""

import re
from collections import Counter
from collections.abc import Iterable, Mapping, Set
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from hashlib import sha256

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
    matches_alpaca_preclose_listing,
    matches_alpaca_previous_listing,
)
from baibai_engine.machine_analysis.observations.stocks.listing_master import ListingKey
from baibai_engine.machine_analysis.observations.stocks.listing_master_file import (
    ALPACA_ASSETS_SOURCE,
    CurrentListingMarket,
    active_us_listing_ids,
    encode_current_listing_master,
)

_SEC_MIC = {
    "nasdaq": "XNAS",
    "nyse": "XNYS",
    "nyse american": "XASE",
    "nyse arca": "ARCX",
    "cboe bzx": "BATS",
    "txse": "TXSE",
}
_CLASS_LABEL = re.compile(r"([A-Z][A-Z0-9]*)[.-]([A-Z])")


@dataclass(frozen=True, slots=True)
class SecListingIssuer:
    listing_key: ListingKey
    directory_pointer: str
    directory_ticker: str
    reported_ticker: SecReportedTicker

    @property
    def issuer_cik(self) -> str:
        return self.reported_ticker.issuer_cik

    @property
    def filing_cover_symbols(self) -> tuple[str, ...]:
        """Permit only the two exact spellings witnessed by this class binding."""
        listed = self.listing_key[1]
        reported = self.reported_ticker.symbol
        aliases = _class_aliases(listed)
        if reported not in aliases or self.directory_ticker not in aliases:
            return ()
        return (reported,) if listed == reported else (reported, listed)


@dataclass(frozen=True, slots=True)
class USSecInputs:
    price_session: date
    price_close_at: datetime
    cutoff: datetime
    listing_sha256: str
    directory_sha256: str | None
    directory_received_at: datetime | None
    by_instrument: dict[str, SecListingIssuer]
    by_issuer: dict[str, SecIssuerFinancialObservations]
    unbound: dict[str, str]


def _class_aliases(symbol: str) -> tuple[str, ...]:
    match = _CLASS_LABEL.fullmatch(symbol)
    if match is None:
        return (symbol,)
    base, share_class = match.groups()
    return (f"{base}-{share_class}", f"{base}.{share_class}")


def _issuer_key(mic: str, symbol: str) -> ListingKey:
    return (mic, _class_aliases(symbol)[0])


def _identities(
    rows: tuple[SecTickerExchangeRow, ...],
) -> dict[ListingKey, SecTickerExchangeRow | None]:
    matched: dict[ListingKey, SecTickerExchangeRow | None] = {}
    for row in rows:
        mic = _SEC_MIC.get(row.exchange.casefold())
        if mic is not None:
            key = _issuer_key(mic, row.ticker)
            prior = matched.setdefault(key, row)
            if prior is not None and (prior.issuer_cik, prior.ticker) != (
                row.issuer_cik,
                row.ticker,
            ):
                matched[key] = None
    return matched


def _directory_candidates(
    keys: Iterable[ListingKey], rows: tuple[SecTickerExchangeRow, ...]
) -> dict[ListingKey, SecTickerExchangeRow | str]:
    keys = tuple(keys)
    identities = _identities(rows)
    counts = Counter(_issuer_key(*key) for key in keys)
    candidates: dict[ListingKey, SecTickerExchangeRow | str] = {}
    for key in keys:
        alias = _issuer_key(*key)
        match = identities.get(alias)
        if counts[alias] > 1 or (match is None and alias in identities):
            candidates[key] = "issuer_ambiguous"
        elif match is None:
            candidates[key] = "issuer_not_listed"
        else:
            candidates[key] = match
    return candidates


def sec_submissions_request_scope(
    current: CurrentListingMarket, rows: tuple[SecTickerExchangeRow, ...]
) -> dict[str, datetime]:
    """Plan only unique native candidates; reuse must cover their newest UUID clock."""
    if current.source != ALPACA_ASSETS_SOURCE:
        raise ValueError("SEC capture requires the Alpaca US census")
    candidates = _directory_candidates(active_us_listing_ids(current), rows)
    scope: dict[str, datetime] = {}
    for row in current.slice.rows:
        candidate = candidates.get(row.key)
        first_seen = row.identity_observed_at
        if isinstance(candidate, SecTickerExchangeRow) and first_seen is not None:
            cik = candidate.issuer_cik
            scope[cik] = max(scope.get(cik, first_seen), first_seen)
    return scope


def _bound_reported_ticker(
    receipt: SecEdgarReceipt, candidate: SecTickerExchangeRow, *, cutoff: datetime
) -> SecReportedTicker | str:
    def observe(symbol: str) -> SecReportedTicker | str:
        return observe_reported_ticker(
            receipt,
            symbol=symbol,
            expected_cik=candidate.issuer_cik,
            expected_exchange=candidate.exchange,
            cutoff=cutoff,
        )

    observed = observe(candidate.ticker)
    if isinstance(observed, str) and observed != "ticker_not_reported":
        return observed
    for alias in _class_aliases(candidate.ticker):
        if alias == candidate.ticker:
            continue
        alternate = observe(alias)
        if isinstance(observed, str):
            return alternate
        if not isinstance(alternate, str):
            return "issuer_ambiguous"
    return observed


def us_sec_listing_sha256(current: CurrentListingMarket) -> str:
    """Bind the eligible US scope, not JP changes or non-SIP inventory metadata."""
    scope = current.without_alpaca_inventory()
    return sha256(encode_current_listing_master({"US": scope})).hexdigest()


def bind_us_sec_inputs(
    current: CurrentListingMarket,
    *,
    price_session: date,
    price_close_at: datetime,
    cutoff: datetime,
    directory: SecTickerExchangeReceipt | None,
    submissions: Mapping[str, SecEdgarReceipt],
    filings: Mapping[str, SecFiscalQuarterInput | SecFiscalYearInput],
    deferred_period_ciks: Set[str] = frozenset(),
    previous_session: date | None = None,
) -> USSecInputs:
    """Keep stocks by their native UUID, and calculate entity-wide facts once per CIK.

    The SEC search directory proposes a CIK by exact primary venue and full
    class identity. Only a single-letter class's dot/dash spelling can differ.
    A fixed Submissions receipt corroborates that association; neither source
    proves a stock class or applies issuer facts to share-specific metrics.
    Bindings must be observed between the listing identity and the verified
    price close. The master retains its receipt and digest; later SEC receipts
    can identify a different issuer following symbol reuse.
    A bound issuer's statements only need to be public and received by the
    analysis cutoff, which is separate from the price close. Deferred issuers
    with no eligible period remain unresolved without opening Submissions.
    """
    if any(stamp.utcoffset() is None for stamp in (price_close_at, cutoff)):
        raise ValueError("US SEC binding requires timezone-aware clocks")
    cutoff, close = cutoff.astimezone(UTC), price_close_at.astimezone(UTC)
    matches = (
        matches_alpaca_preclose_listing(current, session=price_session, close_at=close)
        if previous_session is None
        else matches_alpaca_previous_listing(
            current, session=price_session, previous_session=previous_session, close_at=close
        )
    )
    if close > cutoff or not matches:
        raise ValueError("US SEC inputs require a fixed preclose master for the price session")
    scope = alpaca_research_ids_for_close(
        current,
        require_today_roster=False,
        price_session=price_session,
        previous_session=previous_session,
        price_close_at=close,
        cutoff=cutoff,
    )
    observed = {row.key: row.identity_observed_at for row in current.slice.rows}
    if len(observed) != len(current.slice.rows) or len(
        {instrument_id for _, instrument_id in scope}
    ) != len(scope):
        raise ValueError("US SEC inputs require unique listing and instrument IDs")

    listing_sha256 = us_sec_listing_sha256(current)
    rows = (
        "directory_missing"
        if directory is None
        else read_sec_ticker_exchange(directory, cutoff=close)
    )
    if isinstance(rows, str):
        return USSecInputs(
            price_session,
            close,
            cutoff,
            listing_sha256,
            None,
            None,
            {},
            {},
            dict.fromkeys((i for _, i in scope), rows),
        )
    assert directory is not None
    directory_received = directory.received_at.astimezone(UTC)
    candidates = _directory_candidates((key for key, _ in scope), rows)
    bindings: dict[str, SecListingIssuer] = {}
    unbound: dict[str, str] = {}
    for key, instrument_id in scope:
        candidate = candidates[key]
        if isinstance(candidate, str):
            unbound[instrument_id] = candidate
            continue
        submissions_receipt = submissions.get(candidate.issuer_cik)
        if submissions_receipt is None:
            unbound[instrument_id] = (
                "periodic_source_missing"
                if candidate.issuer_cik in deferred_period_ciks
                else "submissions_missing"
            )
            continue
        ticker = _bound_reported_ticker(submissions_receipt, candidate, cutoff=close)
        if isinstance(ticker, str):
            unbound[instrument_id] = ticker
            continue
        first_seen = observed[key]
        assert first_seen is not None  # The price scope only returns verified identities.
        if min(ticker.received_at, directory_received) < first_seen.astimezone(UTC):
            unbound[instrument_id] = "evidence_predates_listing_identity"
            continue
        bindings[instrument_id] = SecListingIssuer(
            key, candidate.json_pointer, candidate.ticker, ticker
        )
    alpaca_symbols: dict[str, list[str]] = {}
    for link in bindings.values():
        alpaca_symbols.setdefault(link.issuer_cik, []).append(link.listing_key[1])
    periodic = observe_sec_issuer_financials(
        tuple(binding.reported_ticker for binding in bindings.values()),
        {cik: filings[cik] for cik in alpaca_symbols if cik in filings},
        cutoff=cutoff,
    )
    return USSecInputs(
        price_session,
        close,
        cutoff,
        listing_sha256,
        directory.body_sha256,
        directory_received,
        bindings,
        {
            issuer.issuer_cik: replace(
                issuer, symbols=tuple(sorted(alpaca_symbols[issuer.issuer_cik]))
            )
            for issuer in periodic
        },
        unbound,
    )
