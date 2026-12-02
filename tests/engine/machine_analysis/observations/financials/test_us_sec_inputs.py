"""Exercise the source-to-stock binding with recorded-shape SEC receipts."""

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from json import dumps
from uuid import UUID

import pytest
from httpx2 import ByteStream, MockTransport, Response

from baibai_engine.data_collection.providers.sec_edgar import (
    SEC_TICKER_EXCHANGE_URL,
    SecEdgarQuery,
    capture_sec_edgar,
    capture_sec_ticker_exchange,
)
from baibai_engine.machine_analysis.observations.financials.sec_companyfacts import (
    SecCompanyFactsCapture,
    SecFilingWitness,
    SecIssuerUsdObservation,
    SecReportedDuration,
)
from baibai_engine.machine_analysis.observations.financials.sec_fiscal_observations import (
    SecFiscalQuarterInput,
)
from baibai_engine.machine_analysis.observations.financials.us_sec_inputs import (
    bind_us_sec_inputs,
    us_sec_listing_sha256,
)
from baibai_engine.machine_analysis.observations.stocks.listing_master import (
    ListingMasterRow,
    ListingSlice,
)
from baibai_engine.machine_analysis.observations.stocks.listing_master_file import (
    ALPACA_ASSETS_SOURCE,
    CurrentListingMarket,
)

_SESSION = date(2026, 11, 27)
_CLOSE = datetime(2026, 11, 27, 18, tzinfo=UTC)
_FIRST = _CLOSE - timedelta(hours=3)
_RECEIVED = _CLOSE - timedelta(minutes=10)
_CUTOFF = _CLOSE + timedelta(hours=1)
_CIK = "0001652044"
_OTHER = "0000123456"
_ALPHABET = [
    [int(_CIK), "Alphabet Inc.", "GOOG", "Nasdaq"],
    [int(_CIK), "Alphabet Inc.", "GOOGL", "Nasdaq"],
]
_CONTACT = "team@baibai.test"
_STAMP = datetime(2026, 10, 27, 20, tzinfo=UTC)
_STANDARD_LISTINGS = (
    ("XNAS", "GOOG", "us:alpaca:class-c"),
    ("XNAS", "GOOGL", "us:alpaca:class-a"),
)


def _transport(document, *, status=200):
    raw = dumps(document).encode()
    return MockTransport(
        lambda req: Response(
            status,
            request=req,
            stream=ByteStream(raw),
            headers={"Content-Type": "application/json"},
        )
    )


def _directory(rows=_ALPHABET, *, at=_RECEIVED, status=200):
    receipt = capture_sec_ticker_exchange(
        transport=_transport(
            {"fields": ["cik", "name", "ticker", "exchange"], "data": rows}, status=status
        ),
        contact_email=_CONTACT,
        attempt_id=UUID(int=10),
        clock=lambda: at,
    )
    assert not isinstance(receipt, str)
    return receipt


def _submissions(*labels, venue="Nasdaq", cik=_CIK, at=_RECEIVED):
    receipt = capture_sec_edgar(
        SecEdgarQuery("submissions", cik),
        transport=_transport(
            {
                "cik": int(cik),
                "tickers": labels,
                "exchanges": [venue],
                "filings": {
                    "recent": {"accessionNumber": [], "form": [], "acceptanceDateTime": []},
                    "files": [],
                },
            }
        ),
        contact_email=_CONTACT,
        attempt_id=UUID(int=11),
        clock=lambda: at,
    )
    assert not isinstance(receipt, str)
    return receipt


def _master(*, seen=_FIRST, received=_FIRST, listings=_STANDARD_LISTINGS, session=_SESSION):
    # GOOG/GOOGL are distinct securities even when both map to one SEC filer.
    return CurrentListingMarket(
        ListingSlice(
            "US",
            session,
            tuple(
                ListingMasterRow(
                    key=(mic, symbol),
                    security_name="Alphabet Inc.",
                    issue_type=None,
                    listing_state="listed",
                    instrument_id=instrument,
                    identity_since=seen.date(),
                    identity_observed_at=seen,
                )
                for mic, symbol, instrument in listings
            ),
        ),
        ALPACA_ASSETS_SOURCE,
        received,
        len(listings),
        alpaca_assets_sha256="a" * 64,
    )


def _filing(
    *,
    received=_STAMP,
    published=_STAMP - timedelta(minutes=30),
    cik=_CIK,
    accepted=_STAMP - timedelta(hours=1),
):
    accession = f"{cik}-26-000001"
    period = SecReportedDuration(date(2026, 7, 1), date(2026, 9, 30))
    prior = SecReportedDuration(date(2025, 7, 1), date(2025, 9, 30))
    body = dumps(
        {
            "cik": int(cik),
            "facts": {
                "us-gaap": {
                    "Revenues": {
                        "units": {
                            "USD": [
                                {
                                    "start": span.start.isoformat(),
                                    "end": span.end.isoformat(),
                                    "accn": accession,
                                    "form": "10-Q",
                                    "val": amount,
                                }
                                for span, amount in ((period, 120), (prior, 100))
                            ]
                        },
                    },
                }
            },
        }
    ).encode()
    return SecFiscalQuarterInput(
        capture=SecCompanyFactsCapture("cf:original", received, sha256(body).hexdigest(), body),
        filing=SecFilingWitness(
            cik,
            accession,
            "10-Q",
            "filing:original",
            accepted,
            published,
            None if published is None else "public:original",
            received,
        ),
        reporting_quarter="Q3",
        current_quarter=period,
        prior_quarter=prior,
        current_fiscal_start=date(2026, 1, 1),
        prior_fiscal_start=date(2025, 1, 1),
    )


def _bind(*, master=None, cutoff=_CUTOFF, **values):
    options = {
        "directory": _directory(),
        "submissions": {_CIK: _submissions("GOOG", "GOOGL")},
        "filings": {_CIK: _filing()},
        **values,
    }
    return bind_us_sec_inputs(
        _master() if master is None else master,
        price_session=_SESSION,
        price_close_at=_CLOSE,
        cutoff=cutoff,
        **options,
    )


def test_directory_uses_the_exact_official_endpoint_and_the_body_clock():
    seen = []
    body = dumps({"fields": ["cik", "name", "ticker", "exchange"], "data": _ALPHABET}).encode()

    def response(request):
        seen.append(request)
        return Response(200, request=request, stream=ByteStream(body))

    captured = capture_sec_ticker_exchange(
        transport=MockTransport(response),
        contact_email=_CONTACT,
        attempt_id=UUID(int=12),
        clock=lambda: _RECEIVED,
    )
    assert not isinstance(captured, str)
    assert len(seen) == 1
    assert str(seen[0].url) == SEC_TICKER_EXCHANGE_URL
    assert "Authorization" not in seen[0].headers
    assert captured.body_sha256 == sha256(body).hexdigest()
    assert captured.received_at == _RECEIVED


def test_newly_verified_listing_can_use_older_public_issuer_facts_without_merging_classes():
    result = _bind()
    assert not result.unbound
    assert result.directory_received_at == _RECEIVED
    a, c = result.by_instrument["us:alpaca:class-a"], result.by_instrument["us:alpaca:class-c"]
    assert (a.listing_key, c.listing_key) == (("XNAS", "GOOGL"), ("XNAS", "GOOG"))
    assert a.issuer_cik == c.issuer_cik == _CIK
    assert a.directory_pointer != c.directory_pointer
    assert tuple(result.by_issuer) == (_CIK,)
    issuer = result.by_issuer[_CIK]
    assert issuer.symbols == ("GOOG", "GOOGL")
    assert not isinstance(issuer.periodic, str)
    revenue = next(row.current for row in issuer.periodic if row.metric == "revenue")
    assert isinstance(revenue, SecIssuerUsdObservation)
    assert (revenue.amount, revenue.scope) == (Decimal(120), "filing_entity")
    assert revenue.filing.published_at < _FIRST < a.reported_ticker.received_at


def test_only_an_unambiguous_exact_venue_and_symbol_can_propose_a_cik():
    other_venue = [int(_OTHER), "Different Inc.", "GOOG", "NYSE"]
    assert len(_bind(directory=_directory([*_ALPHABET, other_venue])).by_instrument) == 2
    conflicting = [int(_OTHER), "Different Inc.", "GOOG", "Nasdaq"]
    result = _bind(directory=_directory([*_ALPHABET, conflicting]))
    assert result.unbound == {"us:alpaca:class-c": "issuer_ambiguous"}
    result = _bind(directory=_directory([other_venue]))
    assert not result.by_instrument
    assert set(result.unbound.values()) == {"issuer_not_listed"}


@pytest.mark.parametrize(
    ("directory_venue", "reported_venue", "reason"),
    [
        ("TXSE", "TXSE", None),
        ("NYSE", "NYSE", "issuer_not_listed"),
        ("NYSE Texas", "NYSE Texas", "issuer_not_listed"),
        ("TXSE", "NYSE Texas", "exchange_not_reported"),
    ],
)
def test_txse_requires_its_exact_sec_directory_and_submissions_venue(
    directory_venue, reported_venue, reason
):
    result = _bind(
        master=_master(listings=(("TXSE", "SYNTH", "txse-asset"),)),
        directory=_directory([[int(_CIK), "Synthetic Inc.", "SYNTH", directory_venue]]),
        submissions={_CIK: _submissions("SYNTH", venue=reported_venue)},
    )
    if reason is None:
        assert result.by_instrument["txse-asset"].listing_key == ("TXSE", "SYNTH")
        assert result.by_issuer[_CIK].symbols == ("SYNTH",)
        assert not result.unbound
    else:
        assert result.unbound == {"txse-asset": reason}
        assert not result.by_instrument
        assert not result.by_issuer


@pytest.mark.parametrize(
    ("options", "reason"),
    [
        (lambda: {"directory": None}, "directory_missing"),
        (lambda: {"directory": _directory(status=206)}, "invalid_directory"),
        (
            lambda: {"directory": _directory(at=_CUTOFF + timedelta(microseconds=1))},
            "not_yet_received",
        ),
        (
            lambda: {"directory": _directory(at=_FIRST - timedelta(seconds=1))},
            "evidence_predates_listing_identity",
        ),
        (lambda: {"submissions": {}}, "submissions_missing"),
        (
            lambda: {"submissions": {_CIK: _submissions("GOOG", "GOOGL", cik=_OTHER)}},
            "issuer_mismatch",
        ),
        (
            lambda: {"submissions": {_CIK: _submissions("GOOG", "GOOGL", venue="NYSE")}},
            "exchange_not_reported",
        ),
        (
            lambda: {
                "submissions": {
                    _CIK: _submissions("GOOG", "GOOGL", at=_FIRST - timedelta(seconds=1))
                }
            },
            "evidence_predates_listing_identity",
        ),
        (
            lambda: {
                "submissions": {
                    _CIK: _submissions("GOOG", "GOOGL", at=_CUTOFF + timedelta(seconds=1))
                }
            },
            "not_yet_received",
        ),
    ],
)
def test_unbound_is_not_an_economic_zero_or_a_guessed_stock_association(options, reason):
    result = _bind(**options())
    assert not result.by_instrument
    assert not result.by_issuer
    assert result.unbound == dict.fromkeys(("us:alpaca:class-a", "us:alpaca:class-c"), reason)


def test_wrong_symbol_fails_without_losing_the_other_class():
    result = _bind(submissions={_CIK: _submissions("GOOGL")})
    assert result.unbound == {"us:alpaca:class-c": "ticker_not_reported"}
    assert result.by_issuer[_CIK].symbols == ("GOOGL",)


@pytest.mark.parametrize(
    "receipt", [_FIRST - timedelta(days=1), _CLOSE], ids=["prior-ny-date", "at-close"]
)
def test_sec_binding_requires_the_roster_actually_received_before_close_on_the_session(receipt):
    with pytest.raises(ValueError, match="fixed preclose master"):
        _bind(master=_master(seen=receipt, received=receipt))


def test_previous_trading_roster_after_its_close_keeps_its_ids_under_fridays_price():
    # Wednesday's 17:00 NY roster is valid for Friday's 13:00 shortened session.
    # No Thursday/fictitious Friday roster or identity is introduced.
    previous = date(2026, 11, 25)
    received = datetime(2026, 11, 25, 22, tzinfo=UTC)
    listing = _master(seen=received, received=received, session=previous)
    digest = us_sec_listing_sha256(listing)
    result = _bind(master=listing, previous_session=previous)
    assert result.price_session == _SESSION
    assert result.price_close_at == _CLOSE
    assert result.listing_sha256 == digest
    assert set(result.by_instrument) == {row.instrument_id for row in listing.slice.rows}
    # The caller verifies the preceding date against its calendar. Here
    # the receipt's actual day need not match the preferred roster day.
    older = received - timedelta(days=2)
    old_listing = _master(seen=older, received=older, session=older.date())
    fallback = _bind(master=old_listing, previous_session=previous)
    assert fallback.price_session == _SESSION
    assert fallback.listing_sha256 == us_sec_listing_sha256(old_listing)
    assert set(fallback.by_instrument) == set(result.by_instrument)
    with pytest.raises(ValueError, match="fixed preclose master"):
        _bind(master=listing, previous_session=_SESSION)
    late = _bind(
        master=listing,
        previous_session=previous,
        directory=_directory(at=_CLOSE + timedelta(seconds=1)),
    )
    assert not late.by_instrument
    assert not late.by_issuer


def test_sec_binding_rejects_a_complete_roster_with_no_price_eligible_listings():
    # All received assets can be outside the SIP research scope.
    master = _master()
    empty = replace(master, slice=replace(master.slice, rows=()))
    with pytest.raises(ValueError, match="fixed preclose master"):
        _bind(master=empty)


@pytest.mark.parametrize(
    ("inputs", "reason"),
    [
        (dict, "periodic_source_missing"),
        (lambda: {_CIK: _filing(received=_CUTOFF + timedelta(seconds=1))}, "not_yet_received"),
        (lambda: {_CIK: _filing(published=None)}, "publication_unverified"),
        (lambda: {_CIK: _filing(cik=_OTHER)}, "invalid_periodic_evidence"),
    ],
)
def test_listing_identity_does_not_override_filing_cutoff_publication_or_cik(inputs, reason):
    result = _bind(filings=inputs())
    assert len(result.by_instrument) == 2
    assert not result.unbound
    assert result.by_issuer[_CIK].periodic == reason


def test_dot_dash_spells_the_same_single_class_without_collapsing_class_a_and_b():
    listings = (("XNYS", "BRK.A", "class-a-id"), ("XNYS", "BRK.B", "class-b-id"))
    directory = _directory([[int(_CIK), "Issuer", f"BRK-{label}", "NYSE"] for label in "AB"])
    result = _bind(
        master=_master(listings=listings),
        directory=directory,
        submissions={_CIK: _submissions("BRK.A", "BRK-B", venue="NYSE")},
    )
    assert not result.unbound
    assert result.by_issuer[_CIK].symbols == ("BRK.A", "BRK.B")
    a, b = result.by_instrument["class-a-id"], result.by_instrument["class-b-id"]
    assert a.directory_ticker == "BRK-A"
    assert a.reported_ticker.symbol == "BRK.A"
    assert b.directory_ticker == b.reported_ticker.symbol == "BRK-B"
    assert b.listing_key == ("XNYS", "BRK.B")
    assert a.filing_cover_symbols == ("BRK.A",)
    assert b.filing_cover_symbols == ("BRK-B", "BRK.B")
    assert a.directory_pointer != b.directory_pointer


@pytest.mark.parametrize("duplicate_source", ["directory", "submissions", "assets"])
def test_colliding_class_aliases_remain_unresolved(duplicate_source):
    listings = [("XNYS", "BRK.B", "class-b-id")]
    rows = [[int(_CIK), "Issuer", "BRK-B", "NYSE"]]
    labels = ["BRK-B"]
    if duplicate_source == "directory":
        rows.append([int(_CIK), "Issuer", "BRK.B", "NYSE"])
    elif duplicate_source == "submissions":
        labels.append("BRK.B")
    else:
        listings.append(("XNYS", "BRK-B", "another-id"))
    result = _bind(
        master=_master(listings=listings),
        directory=_directory(rows),
        submissions={_CIK: _submissions(*labels, venue="NYSE")},
    )
    assert not result.by_instrument
    assert set(result.unbound.values()) == {"issuer_ambiguous"}


def test_generic_cboe_is_not_a_bzx_listing_and_long_suffixes_are_not_aliased():
    listings = [("BATS", "EXA", "bzx-id"), ("XNYS", "BRK.PR", "other-product")]
    for label, expected in [("CBOE", set()), ("Cboe BZX", {"bzx-id"})]:
        result = _bind(
            master=_master(listings=listings),
            directory=_directory(
                [[int(_CIK), "Issuer", "EXA", label], [int(_CIK), "Issuer", "BRK-PR", "NYSE"]]
            ),
            submissions={_CIK: _submissions("EXA", "BRK-PR", venue=label)},
        )
        assert set(result.by_instrument) == expected
        assert result.unbound["other-product"] == "issuer_not_listed"


@pytest.mark.parametrize("late_source", ["directory", "submissions", "both"])
def test_monday_cik_cannot_be_bound_to_a_reused_friday_symbol(late_source):
    next_monday = _RECEIVED + timedelta(days=3)
    result = _bind(
        master=_master(listings=(("XNAS", "REUSED", "friday-old-uuid"),)),
        cutoff=next_monday + timedelta(minutes=5),
        directory=_directory(
            [[int(_OTHER), "Monday different issuer", "REUSED", "Nasdaq"]],
            at=next_monday if late_source in {"directory", "both"} else _RECEIVED,
        ),
        submissions={
            _OTHER: _submissions(
                "REUSED",
                cik=_OTHER,
                at=next_monday if late_source in {"submissions", "both"} else _RECEIVED,
            ),
        },
        filings={_OTHER: _filing(cik=_OTHER)},
    )
    assert not result.by_issuer
    assert result.unbound == {"friday-old-uuid": "not_yet_received"}


def test_eligible_issuer_facts_use_the_later_decision_cutoff_not_the_identity_cutoff():
    accepted = _CLOSE + timedelta(minutes=1)
    published = _CLOSE + timedelta(minutes=10)
    source = _filing(accepted=accepted, published=published, received=_CUTOFF)
    result = _bind(filings={_CIK: source})
    assert not result.unbound
    assert not isinstance(result.by_issuer[_CIK].periodic, str)
