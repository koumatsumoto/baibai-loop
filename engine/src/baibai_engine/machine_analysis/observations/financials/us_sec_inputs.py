"""Bind fixed SEC issuer evidence to exact Alpaca listing identities for US L2."""

import re
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping, Set
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from hashlib import sha256
from typing import Literal
from zoneinfo import ZoneInfo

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
from baibai_engine.machine_analysis.observations.stocks.listing_master import ListingKey
from baibai_engine.machine_analysis.observations.stocks.listing_master_file import (
    ALPACA_ASSETS_SOURCE,
    CurrentListingMarket,
    active_us_listing_ids,
    encode_current_listing_master,
)

_NY = ZoneInfo("America/New_York")
_SEC_MIC = {
    "nasdaq": "XNAS",
    "nyse": "XNYS",
    "nyse american": "XASE",
    "nyse arca": "ARCX",
    "cboe bzx": "BATS",
    "txse": "TXSE",
}
_CLASS_LABEL = re.compile(r"([A-Z][A-Z0-9]*)[.-]([A-Z])")


type _FamilyBasis = Literal["american_family", "bats_family"]


@dataclass(frozen=True, slots=True)
class _FamilyRule:
    venue: Literal["XASE", "BATS"]
    generic_label: str
    precise_labels: tuple[str, ...]
    basis: _FamilyBasis


# Only these witnessed SEC directory family labels may nominate exact originals.
# They are not aliases for a primary listing venue.
_FAMILY_RULES = (
    _FamilyRule("XASE", "NYSE", ("NYSE American",), "american_family"),
    _FamilyRule(
        "BATS",
        "CBOE",
        ("Cboe BZX", "CboeBZX", "Cboe BZX Exchange", "Cboe BZX Exchange Inc"),
        "bats_family",
    ),
)
_FAMILY_BY_VENUE: dict[str, _FamilyRule] = {rule.venue: rule for rule in _FAMILY_RULES}
_FAMILY_BY_BASIS: dict[str, _FamilyRule] = {rule.basis: rule for rule in _FAMILY_RULES}


@dataclass(frozen=True, slots=True)
class SecListingIssuer:
    listing_key: ListingKey
    directory_pointer: str
    directory_ticker: str
    reported_ticker: SecReportedTicker
    directory_match_basis: Literal["exact_directory"] | _FamilyBasis = "exact_directory"

    @property
    def family_venue(self) -> Literal["XASE", "BATS"] | None:
        """The precise venue a nominated family association must prove by its cover."""
        rule = _FAMILY_BY_BASIS.get(self.directory_match_basis)
        return rule.venue if rule is not None else None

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

    @property
    def compact_filing_cover_symbol(self) -> str | None:
        """Nominate only the observed NYSE A/B spelling for a proven class binding."""
        if self.directory_match_basis != "exact_directory" or self.listing_key[0] != "XNYS":
            return None
        match = _CLASS_LABEL.fullmatch(self.listing_key[1])
        if match is None or match[2] not in {"A", "B"} or not self.filing_cover_symbols:
            return None
        return match[1] + match[2]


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


@dataclass(frozen=True, slots=True)
class _FamilyHint:
    """Generic exchange-family metadata nominates an original, not its listing."""

    row: SecTickerExchangeRow
    rule: _FamilyRule


type _DirectoryCandidate = SecTickerExchangeRow | _FamilyHint | str


def _directory_candidates(
    keys: Iterable[ListingKey], rows: tuple[SecTickerExchangeRow, ...]
) -> dict[ListingKey, _DirectoryCandidate]:
    keys = tuple(keys)
    identities = _identities(rows)
    counts = Counter(_issuer_key(*key) for key in keys)
    symbol_counts = Counter(_class_aliases(symbol)[0] for _, symbol in keys)
    by_symbol: dict[str, list[SecTickerExchangeRow]] = defaultdict(list)
    for row in rows:
        by_symbol[_class_aliases(row.ticker)[0]].append(row)
    candidates: dict[ListingKey, _DirectoryCandidate] = {}
    for key in keys:
        alias = _issuer_key(*key)
        match = identities.get(alias)
        if counts[alias] > 1 or (match is None and alias in identities):
            candidates[key] = "issuer_ambiguous"
        elif match is None:
            same_symbol = by_symbol[alias[1]]
            rule = _FAMILY_BY_VENUE.get(key[0])
            # Only nominate a uniquely identified literal symbol, never a venue alias.
            if (
                rule is not None
                and symbol_counts[alias[1]] == len(same_symbol) == 1
                and same_symbol[0].ticker == key[1]
                and same_symbol[0].exchange.casefold() == rule.generic_label.casefold()
            ):
                candidates[key] = _FamilyHint(same_symbol[0], rule)
            else:
                candidates[key] = "issuer_not_listed"
        else:
            candidates[key] = match
    return candidates


def _issuer_ciks(candidates: Iterable[_DirectoryCandidate]) -> set[str]:
    return {
        (candidate.row if isinstance(candidate, _FamilyHint) else candidate).issuer_cik
        for candidate in candidates
        if not isinstance(candidate, str)
    }


def sec_submissions_request_scope(
    current: CurrentListingMarket, rows: tuple[SecTickerExchangeRow, ...]
) -> set[str]:
    """Exact matches and uniquely nominated family originals may select an issuer."""
    if current.source != ALPACA_ASSETS_SOURCE:
        raise ValueError("SEC capture requires the Alpaca US census")
    return _issuer_ciks(_directory_candidates(active_us_listing_ids(current), rows).values())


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


@dataclass(frozen=True, slots=True)
class SecListingDirectory:
    current: CurrentListingMarket
    cutoff: datetime
    body_sha256: str | None
    received_at: datetime | None
    by_listing: dict[tuple[ListingKey, str], _DirectoryCandidate]

    @property
    def issuer_ciks(self) -> set[str]:
        return _issuer_ciks(self.by_listing.values())


def match_sec_directory(
    current: CurrentListingMarket, directory: SecTickerExchangeReceipt | None, *, cutoff: datetime
) -> SecListingDirectory:
    """Match the current Alpaca scope to one SEC directory available by the cutoff."""
    if cutoff.utcoffset() is None:
        raise ValueError("US SEC binding requires timezone-aware clocks")
    cutoff = cutoff.astimezone(UTC)
    identities = active_us_listing_ids(current)
    rows = (
        "directory_missing"
        if directory is None
        else read_sec_ticker_exchange(directory, cutoff=cutoff)
    )
    candidates = {} if isinstance(rows, str) else _directory_candidates(identities, rows)
    usable = directory if not isinstance(rows, str) else None
    return SecListingDirectory(
        current,
        cutoff,
        usable.body_sha256 if usable is not None else None,
        usable.received_at.astimezone(UTC) if usable is not None else None,
        {
            (key, uid): rows if isinstance(rows, str) else candidates[key]
            for key, uid in identities.items()
        },
    )


def bind_us_sec_inputs(
    directory: SecListingDirectory,
    *,
    price_session: date,
    price_close_at: datetime,
    submissions: Iterable[tuple[str, SecEdgarReceipt | None]],
    filings: Mapping[str, SecFiscalQuarterInput | SecFiscalYearInput],
    deferred_period_ciks: Set[str] = frozenset(),
    on_observed_issuer: Callable[[str, SecEdgarReceipt, int], None] | None = None,
    on_family_hint: Callable[[str, SecListingIssuer], None] | None = None,
) -> USSecInputs:
    """Use Submissions to corroborate directory candidates, keeping each share class distinct."""
    if price_close_at.utcoffset() is None:
        raise ValueError("US SEC binding requires timezone-aware clocks")
    cutoff, close = directory.cutoff, price_close_at.astimezone(UTC)
    if close > cutoff or close.astimezone(_NY).date() != price_session:
        raise ValueError("US SEC inputs require a closed New York price session")
    current = directory.current
    if (
        current.source != ALPACA_ASSETS_SOURCE
        or current.received_at > cutoff
        or current.slice.session != current.received_at.astimezone(_NY).date()
    ):
        raise ValueError("US SEC inputs require the current Alpaca roster")
    if not directory.by_listing:
        raise ValueError("US SEC inputs require a nonempty current Alpaca roster")
    if len({row.key for row in current.slice.rows}) != len(current.slice.rows) or len(
        {uid for _, uid in directory.by_listing}
    ) != len(directory.by_listing):
        raise ValueError("US SEC inputs require unique listing and instrument IDs")
    bindings: dict[str, SecListingIssuer] = {}
    unbound: dict[str, str] = {}
    candidates: dict[str, list[tuple[int, ListingKey, str, SecTickerExchangeRow | _FamilyHint]]] = (
        defaultdict(list)
    )
    for position, ((key, instrument_id), candidate) in enumerate(directory.by_listing.items()):
        if isinstance(candidate, str):
            unbound[instrument_id] = candidate
        else:
            row = candidate.row if isinstance(candidate, _FamilyHint) else candidate
            candidates[row.issuer_cik].append((position, key, instrument_id, candidate))
            unbound[instrument_id] = (
                "periodic_source_missing"
                if row.issuer_cik in deferred_period_ciks
                else "submissions_missing"
            )
    for cik, receipt in submissions:
        if receipt is None:
            continue
        first_position: int | None = None
        for position, key, instrument_id, candidate in candidates.get(cik, ()):
            hint = candidate if isinstance(candidate, _FamilyHint) else None
            row = candidate.row if isinstance(candidate, _FamilyHint) else candidate
            if hint is None:
                ticker = _bound_reported_ticker(receipt, row, cutoff=cutoff)
            else:
                ticker = observe_reported_ticker(
                    receipt,
                    symbol=row.ticker,
                    expected_cik=row.issuer_cik,
                    expected_exchange=hint.rule.generic_label,
                    cutoff=cutoff,
                )
                # A precise venue label can corroborate the generic directory family.
                for label in hint.rule.precise_labels:
                    if ticker != "exchange_not_reported":
                        break
                    ticker = observe_reported_ticker(
                        receipt,
                        symbol=row.ticker,
                        expected_cik=row.issuer_cik,
                        expected_exchange=label,
                        cutoff=cutoff,
                    )
            if isinstance(ticker, str):
                unbound[instrument_id] = ticker
                continue
            association = SecListingIssuer(
                key,
                row.json_pointer,
                row.ticker,
                ticker,
                hint.rule.basis if hint is not None else "exact_directory",
            )
            if hint is not None:
                # Not a security binding until the existing accepted filing cover is read.
                unbound[instrument_id] = "precise_cover_unverified"
                if on_family_hint is None:
                    continue
                on_family_hint(instrument_id, association)
            else:
                del unbound[instrument_id]
                bindings[instrument_id] = association
            if first_position is None:
                first_position = position
        if first_position is not None and on_observed_issuer is not None:
            on_observed_issuer(cik, receipt, first_position)
    # Receipt reads follow CIK order; the prepared market model follows the listing order.
    bindings = {uid: bindings[uid] for _, uid in directory.by_listing if uid in bindings}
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
        us_sec_listing_sha256(current),
        directory.body_sha256,
        directory.received_at,
        bindings,
        {
            issuer.issuer_cik: replace(
                issuer, symbols=tuple(sorted(alpaca_symbols[issuer.issuer_cik]))
            )
            for issuer in periodic
        },
        unbound,
    )
