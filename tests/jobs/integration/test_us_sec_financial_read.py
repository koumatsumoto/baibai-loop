"""Fixed, locally acquired originals can be replayed without inventing fiscal periods."""

import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta, timezone
from hashlib import sha256
from unittest.mock import Mock
from uuid import UUID

import pytest
from botocore.exceptions import ReadTimeoutError
from pydantic import TypeAdapter
from tests.engine.data_collection.providers.test_sec_edgar_native import _Store
from tests.engine.machine_analysis.observations.financials import test_sec_filing_cover as cover
from tests.engine.machine_analysis.observations.financials import test_us_sec_inputs as sec
from tests.jobs.integration.test_us_sec_source import _source
from tests.jobs.integration.test_us_sec_source import target as target

from baibai_engine.data_collection.providers import sec_edgar
from baibai_engine.data_collection.providers.sec_edgar import (
    SEC_TICKER_EXCHANGE_URL,
    SecEdgarQuery,
    capture_sec_edgar,
)
from baibai_engine.data_collection.providers.sec_edgar_native import (
    SecCurrentIdentity,
    SecFilingReceipts,
    SecIssuerReceipts,
    SecRawReceipt,
    SecYearEndReleaseReceipts,
    read_sec_intake_current,
    write_sec_intake_current,
    write_sec_original,
)
from baibai_engine.data_collection.providers.sec_year_end_release import SecYearEndRelease
from baibai_engine.investment_judgment.workflow.us_issuer_evidence import (
    reported_issuer_cash_notes,
)
from baibai_engine.investment_judgment.workflow.us_selection_context import (
    read_us_discovery_context,
)
from baibai_engine.machine_analysis.generation.contracts import GeneratedModel
from baibai_engine.machine_analysis.observations.financials import sec_filing_cover
from baibai_engine.machine_analysis.observations.financials.sec_companyfacts import (
    sec_filing_index_url,
)
from baibai_engine.machine_analysis.observations.financials.sec_periodic_input import (
    SecFilingIndexCapture,
    read_sec_public_filing_index,
)
from baibai_engine.machine_analysis.screening.contracts import USFinancialSelection, USSelectionRow
from baibai_engine.machine_analysis.screening.policies.technical_discovery import TechnicalDiscovery
from baibai_engine.machine_analysis.screening.us_financial_projection import (
    project_us_listing_financials,
)
from baibai_engine.primitives.sec_companyfacts import SecCompanyFactsCapture
from baibai_engine.storage.objects.r2 import LakePublishError, R2Error, R2OperationStopped
from baibai_jobs.integration import us_sec_financial_read as reader
from baibai_jobs.integration.us_daily_plan import USPriceTarget
from baibai_jobs.integration.us_sec_daily import USSecDailyTarget
from baibai_jobs.integration.us_sec_financial_read import (
    read_fixed_us_sec_financial,
)
from baibai_jobs.integration.us_sec_source import (
    _save_sec_original,
    read_saved_sec_json,
)
from baibai_jobs.integration.us_technical_input import (
    ReadyUSSplit,
    USDiscoveryRow,
    USTechnicalInput,
)
from baibai_jobs.integration.us_technical_publication import seed_us_publication


@pytest.fixture
def annual_columns():
    return date(2024, 1, 1), 137


@pytest.fixture
def quarter_cover_title():
    return "Common Stock"


@pytest.fixture
def quarter_parent_equity():
    return True


@pytest.fixture
def quarter_registrant_name():
    return None


@pytest.fixture
def quarter_operating_subtotal():
    return False


@pytest.fixture
def prior_cover_scope():
    return None


@pytest.fixture
def quarter_equity_scope():
    return None


@pytest.fixture
def with_filing_date():
    return False


@pytest.fixture
def originals(
    target,
    annual_columns,
    quarter_cover_title,
    quarter_parent_equity,
    quarter_registrant_name,
    quarter_operating_subtotal,
    prior_cover_scope,
    quarter_equity_scope,
    with_filing_date,
):
    annual_prior_start, parent_equity = annual_columns
    store = _Store()
    source, _ = _source(store, target)
    assert source.capture_identity(target, deadline=target.price_close_at) == "updated"
    fixed = read_sec_intake_current(store)
    stamp = target.price_close_at + timedelta(minutes=10)
    cik = sec._CIK
    periodic = sec._filing(received=stamp, published=None)
    filing = periodic.filing
    accession = filing.accession
    document = "example-10q.htm"
    annual_accession = f"{cik}-26-000020"
    annual_end = date(2025, 12, 31)
    annual_accepted = datetime(2026, 2, 1, 20, tzinfo=UTC)

    def acquire(endpoint, body, attempt):
        receipt = capture_sec_edgar(
            SecEdgarQuery(endpoint, cik),
            transport=sec._transport(body),
            contact_email="team@baibai.test",
            attempt_id=UUID(int=attempt),
            clock=lambda: stamp,
        )
        return receipt, _save_sec_original(store, receipt)

    recent, recent_ref = acquire(
        "submissions",
        {
            "cik": int(cik),
            "tickers": ["GOOG", "GOOGL"],
            "exchanges": ["Nasdaq"],
            "filings": {
                "files": [],
                "recent": {
                    "accessionNumber": [accession, annual_accession],
                    "form": ["10-Q", "10-K"],
                    "acceptanceDateTime": [
                        filing.accepted_at.isoformat(),
                        annual_accepted.isoformat(),
                    ],
                    "reportDate": [periodic.report_end.isoformat(), annual_end.isoformat()],
                    "primaryDocument": [document, "example-10k.htm"],
                    **(
                        {"filingDate": [filing.accepted_at.date().isoformat(), "2026-02-01"]}
                        if with_filing_date
                        else {}
                    ),
                },
            },
        },
        11,
    )
    facts = json.loads(periodic.capture.body)
    facts["facts"]["us-gaap"]["StockholdersEquity"] = {
        "units": {
            "USD": [
                {
                    "end": periodic.report_end.isoformat(),
                    "accn": accession,
                    "form": "10-Q",
                    "val": 80,
                },
                # The annual selection must use its own accession, not a different filing.
                {"end": str(annual_end), "accn": accession, "form": "10-Q", "val": 999},
                {
                    "end": str(annual_end),
                    "accn": annual_accession,
                    "form": "10-K",
                    "val": parent_equity,
                },
            ]
        }
    }
    if not quarter_parent_equity:
        gaap = facts["facts"]["us-gaap"]
        current = gaap["StockholdersEquity"]["units"]["USD"].pop(0)
        gaap["StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest"] = {
            "units": {"USD": [{**current, "val": 95}]}
        }
        gaap["MinorityInterest"] = {"units": {"USD": [{**current, "val": 15}]}}

    if quarter_equity_scope is not None:
        gaap = facts["facts"]["us-gaap"]
        current = gaap["StockholdersEquity"]["units"]["USD"].pop(0)
        for tag, amount in (
            ("PreferredStockValue", 0),
            ("CommonStockValue", 70),
            ("AccumulatedOtherComprehensiveIncomeLossNetOfTax", -2),
            ("RetainedEarningsAccumulatedDeficit", 12),
            ("StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest", 80),
        ):
            if quarter_equity_scope == "component_mismatch" and tag == "CommonStockValue":
                amount += 1
            if quarter_equity_scope == "preferred_outstanding" and tag in (
                "PreferredStockValue",
                "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest",
            ):
                amount += 1
            gaap[tag] = {"units": {"USD": [{**current, "val": amount}]}}

    facts["facts"]["us-gaap"]["OperatingIncomeLoss"] = {
        "units": {
            "USD": [
                {"accn": ident, "form": form, "start": str(start), "end": str(end), "val": val}
                for ident, form, start, end, val in (
                    (accession, "10-Q", periodic.current_quarter.start, periodic.report_end, 30),
                    (
                        accession,
                        "10-Q",
                        periodic.prior_quarter.start,
                        periodic.prior_quarter.end,
                        20,
                    ),
                    (accession, "10-Q", periodic.current_fiscal_start, periodic.report_end, 90),
                    (
                        accession,
                        "10-Q",
                        periodic.prior_fiscal_start,
                        periodic.prior_quarter.end,
                        70,
                    ),
                    (annual_accession, "10-K", date(2025, 1, 1), annual_end, 120),
                    (annual_accession, "10-K", annual_prior_start, date(2024, 12, 31), 110),
                )
            ]
        }
    }
    captured, facts_ref = acquire("companyfacts", facts, 12)
    filing = replace(filing, receipt_id=recent.receipt_id)
    index_url = sec_filing_index_url(cik, accession)
    index_body = (
        f"<html><head><title>EDGAR Filing Documents for {accession}</title></head>"
        '<body><div class="formGrouping"><div class="infoHead">Period of Report</div>'
        f'<div class="info">{periodic.report_end}</div></div>'
        f'<a href="{accession}.txt">Complete submission text file</a></body></html>'
    ).encode()
    cover_rows = cover._row(quarter_cover_title, symbol="GOOG", venue="Nasdaq")
    if quarter_registrant_name is not None:
        cover_rows += cover._registrant_row(quarter_registrant_name, ref="a")
    cover_capture = cover._capture(cover_rows, contexts=cover._context(cik=cik))
    if quarter_operating_subtotal:
        cover_capture = cover.subtotal_capture(
            cover_capture,
            (
                ("q-current", cik, periodic.current_quarter.start, periodic.report_end, 30),
                ("q-prior", cik, periodic.prior_quarter.start, periodic.prior_quarter.end, 20),
                ("y-current", cik, periodic.current_fiscal_start, periodic.report_end, 90),
                ("y-prior", cik, periodic.prior_fiscal_start, periodic.prior_quarter.end, 70),
            ),
        )
    if quarter_equity_scope is not None:
        cover_capture = cover.parent_equity_capture(
            cover_capture,
            cik=cik,
            end=periodic.report_end,
            amounts=(1, 70, -2, 12, 81)
            if quarter_equity_scope == "preferred_outstanding"
            else (0, 70, -2, 12, 80),
        )
    cover_body = cover_capture.body

    def html_ref(url, raw, captured_at):
        ref = SecRawReceipt(
            url=url,
            received_at=captured_at,
            status_code=200,
            size=len(raw),
            body_sha256=sha256(raw).hexdigest(),
            headers=(("Content-Type", "text/html"),),
        )
        write_sec_original(store, ref, raw)
        return ref

    index = html_ref(index_url, index_body, stamp + timedelta(seconds=1))
    annual_body = index_body.replace(accession.encode(), annual_accession.encode()).replace(
        str(periodic.report_end).encode(), str(annual_end).encode()
    )
    annual_index = html_ref(sec_filing_index_url(cik, annual_accession), annual_body, stamp)
    annual_cover = None
    if prior_cover_scope is not None:
        annual_front = cover._capture(
            cover._row("Common Stock", symbol="GOOG", venue="Nasdaq"),
            contexts=cover._context(cik=cik),
        )
        if prior_cover_scope:
            columns = (
                ("fy-current", cik, date(2025, 1, 1), annual_end, 120),
                ("fy-prior", cik, annual_prior_start, date(2024, 12, 31), 110),
            )
            annual_front = cover.subtotal_capture(
                annual_front,
                columns[1:] if prior_cover_scope == "comparison_only" else columns,
            )
        annual_url = annual_index.url.rsplit("/", 1)[0] + "/example-10k.htm"
        annual_cover = html_ref(annual_url, annual_front.body, stamp + timedelta(seconds=3))
    primary_url = index_url.rsplit("/", 1)[0] + "/" + document
    front_page = html_ref(primary_url, cover_body, stamp + timedelta(seconds=2))
    points = SecIssuerReceipts(
        submissions=recent_ref,
        companyfacts=facts_ref,
        filings={
            accession: SecFilingReceipts(index=index, cover=front_page),
            annual_accession: SecFilingReceipts(index=annual_index, cover=annual_cover),
        },
    )
    write_sec_intake_current(
        store,
        fixed.checkpoint.model_copy(update={"issuers": {cik: points}}),
        previous=fixed,
    )
    cutoff = front_page.received_at + timedelta(minutes=5)
    verified = read_sec_public_filing_index(
        SecFilingIndexCapture(
            index.url,
            index.url,
            index.received_at,
            200,
            True,
            False,
            index.body_sha256,
            index_body,
            index.headers,
        ),
        filing=filing,
        cutoff=cutoff,
    )
    return (
        store,
        replace(
            periodic,
            capture=SecCompanyFactsCapture(
                captured.receipt_id,
                captured.received_at,
                captured.body_sha256,
                captured.body,
            ),
            filing=filing,
            publicly_observed_by=verified,
        ),
        front_page,
        cutoff,
    )


@pytest.mark.parametrize(
    "annual_columns", [(date(2024, 1, 1), 137), (date(2024, 2, 1), 137)], ids=["year", "transition"]
)
def test_native_filing_and_cover_are_replayed_only_at_their_actual_clocks(target, originals):
    store, period, cover, cutoff = originals
    before_cover = read_fixed_us_sec_financial(
        store, target, cutoff=cover.received_at - timedelta(microseconds=1)
    )
    assert before_cover is not None
    assert not before_cover.operands_by_instrument
    assert reader.incomplete_sec_replay_base(before_cover.reference) is None
    result = read_fixed_us_sec_financial(store, target, cutoff=cutoff)
    assert result is not None
    assert result.sec.by_issuer[sec._CIK].periodic_period_end == period.report_end
    (instrument,) = result.operands_by_instrument
    assert instrument == "us:alpaca:class-c"
    stock = result.operands_by_instrument[instrument]
    assert stock.common_stock is True
    assert stock.available_at == cover.received_at
    assert stock.equity.amount_usd == 80
    assert stock.annual.amount_usd == 140


@pytest.mark.parametrize("same_receipt", [False, True], ids=["distinct-source", "same-source"])
def test_both_bound_classes_share_the_filing_read_but_only_the_witnessed_class_gets_operands(
    target, originals, monkeypatch, same_receipt
):
    store, _, _, cutoff = originals
    saved = read_sec_intake_current(store)
    identity = saved.checkpoint.identity
    finance = saved.checkpoint.issuers[sec._CIK].submissions
    assert identity is not None
    assert finance is not None
    if same_receipt:
        identity = identity.model_copy(
            update={"submissions": {**identity.submissions, sec._CIK: finance}}
        )
        write_sec_intake_current(
            store, saved.checkpoint.model_copy(update={"identity": identity}), previous=saved
        )
    expected_receipts = {identity.submissions[sec._CIK].receipt_id, finance.receipt_id}
    assert len(expected_receipts) == (1 if same_receipt else 2)
    parsed = Mock(wraps=sec_edgar._admitted_recent_submissions)
    monkeypatch.setattr(sec_edgar, "_admitted_recent_submissions", parsed)
    parse = Mock(wraps=sec_filing_cover._parse_xhtml)
    monkeypatch.setattr(sec_filing_cover, "_parse_xhtml", parse)
    result = read_fixed_us_sec_financial(store, target, cutoff=cutoff)
    assert result is not None
    assert set(result.sec.by_instrument) == {"us:alpaca:class-a", "us:alpaca:class-c"}
    assert set(result.operands_by_instrument) == {"us:alpaca:class-c"}
    assert result.operands_by_instrument["us:alpaca:class-c"].equity.amount_usd == 80
    assert parse.call_count == 1
    # Each distinct admitted Submissions edition is parsed once per issuer, not per class.
    assert parsed.call_count == len(expected_receipts)
    assert {call.args[0].receipt_id for call in parsed.call_args_list} == expected_receipts


@pytest.mark.parametrize("quarter_operating_subtotal", [True])
def test_native_explicit_pre_gna_subtotal_replaces_no_other_facts(target, originals, monkeypatch):
    store, period, _, cutoff = originals
    with monkeypatch.context() as old:
        old.setattr(reader, "_NATIVE_REPLAY_SUFFIX", ":recipe:native-fiscal-v50")
        old.setattr(sec_filing_cover, "_pre_gna_operating_periods", lambda *_: frozenset())
        before = read_fixed_us_sec_financial(store, target, cutoff=cutoff)
    assert before is not None
    parse = Mock(wraps=sec_filing_cover._parse_xhtml)
    monkeypatch.setattr(sec_filing_cover, "_parse_xhtml", parse)
    after = read_fixed_us_sec_financial(store, target, cutoff=cutoff)
    assert after is not None
    assert parse.call_count == 1
    assert before.reference.partition(":recipe:")[0] == after.reference.partition(":recipe:")[0]
    left = before.sec.by_issuer[sec._CIK]
    right = after.sec.by_issuer[sec._CIK]
    assert left.periodic_accession == right.periodic_accession == period.filing.accession
    assert isinstance(left.periodic, tuple)
    assert isinstance(right.periodic, tuple)
    for a, b in zip(left.periodic, right.periodic, strict=True):
        if a.metric == "operating_income":
            assert a.current.amount == 30
            assert a.prior.amount == 20
            assert b == replace(a, current="no_fact_for_scope", prior="no_fact_for_scope")
        else:
            assert a == b
    assert left.reported_balance_facts == right.reported_balance_facts
    assert left.preceding_annual_cash == right.preceding_annual_cash
    a = before.operands_by_instrument["us:alpaca:class-c"]
    b = after.operands_by_instrument["us:alpaca:class-c"]
    assert a.annual.amount_usd == 140
    assert b == replace(a, annual=None, reference=b.reference)
    old_projection, new_projection = (
        project_us_listing_financials(
            "us:alpaca:class-c",
            ("XNAS", "GOOG"),
            price_session=target.price_session,
            price_ready=False,
            cutoff=cutoff,
            sec=result.sec,
            operands_by_instrument=result.operands_by_instrument,
        )
        for result in (before, after)
    )
    assert "profit_growth" in old_projection.discovery.growth.matched_paths
    assert not new_projection.discovery.admits_research


@pytest.mark.parametrize("prior_cover_scope", [False, "comparison_only", True])
def test_native_reuses_only_already_received_prior_primary_scope(
    target, originals, prior_cover_scope, monkeypatch
):
    store, _, current_cover, cutoff = originals
    instrument = "us:alpaca:class-c"
    prior_received_at = current_cover.received_at + timedelta(seconds=1)
    parse = Mock(wraps=sec_filing_cover._parse_xhtml)
    monkeypatch.setattr(sec_filing_cover, "_parse_xhtml", parse)
    before = read_fixed_us_sec_financial(
        store, target, cutoff=prior_received_at - timedelta(microseconds=1)
    )
    assert before is not None
    a = before.operands_by_instrument[instrument]
    assert a.annual.amount_usd == 140
    assert parse.call_count == 1
    parse.reset_mock()
    after = read_fixed_us_sec_financial(store, target, cutoff=cutoff)
    assert after is not None
    b = after.operands_by_instrument[instrument]
    excludes_ttm = prior_cover_scope is True
    # Same current quarter, cash, shares and equity. A distinct prior original
    # already received by cutoff is parsed once even if the display marker is
    # not present; XML serialization cannot establish its absence. No new fetch.
    assert after.sec.by_issuer[sec._CIK] == before.sec.by_issuer[sec._CIK]
    assert b == replace(
        a,
        reference=b.reference,
        annual=None if excludes_ttm else a.annual,
        available_at=prior_received_at if excludes_ttm else a.available_at,
    )
    assert parse.call_count == 2


@pytest.mark.parametrize(
    "quarter_equity_scope", ["complete", "component_mismatch", "preferred_outstanding"]
)
def test_native_parent_equity_scope_recovers_only_exact_same_filing_components(
    target, originals, quarter_equity_scope, monkeypatch
):
    store, _, _, cutoff = originals
    instrument = "us:alpaca:class-c"
    with monkeypatch.context() as old:
        old.setattr(reader, "_NATIVE_REPLAY_SUFFIX", ":recipe:native-fiscal-v51")
        old.setattr(sec_filing_cover, "_complete_parent_equity_dates", lambda *_: frozenset())
        before = read_fixed_us_sec_financial(store, target, cutoff=cutoff)
    assert before is not None
    parse = Mock(wraps=sec_filing_cover._parse_xhtml)
    monkeypatch.setattr(sec_filing_cover, "_parse_xhtml", parse)
    after = read_fixed_us_sec_financial(store, target, cutoff=cutoff)
    assert after is not None
    assert parse.call_count == 1
    a = before.operands_by_instrument[instrument]
    b = after.operands_by_instrument[instrument]
    assert a.equity is None
    assert a.annual.amount_usd == 140
    assert after.sec.by_issuer[sec._CIK] == before.sec.by_issuer[sec._CIK]
    if quarter_equity_scope == "complete":
        assert b.equity.amount_usd == 80
    else:
        assert b.equity is None
    assert b == replace(a, equity=b.equity, reference=b.reference)
    projections = [
        project_us_listing_financials(
            instrument,
            ("XNAS", "GOOG"),
            price_session=target.price_session,
            price_ready=False,
            cutoff=cutoff,
            sec=result.sec,
            operands_by_instrument=result.operands_by_instrument,
        )
        for result in (before, after)
    ]
    assert not projections[0].discovery.admits_research
    assert projections[1].discovery.admits_research is (quarter_equity_scope == "complete")


def test_latest_period_needs_its_own_matching_public_index(target, originals):
    store, period, _, cutoff = originals
    saved = read_sec_intake_current(store)
    cik = period.filing.issuer_cik
    refs = saved.checkpoint.issuers[cik]
    source = read_saved_sec_json(store, refs.submissions, SecEdgarQuery("submissions", cik))
    payload = json.loads(source.body)
    recent = payload["filings"]["recent"]
    row = recent["accessionNumber"].index(period.filing.accession)
    recent["reportDate"][row] = "2026-09-29"  # The observed public index still says 09-30.
    changed = _save_sec_original(store, replace(source, body=json.dumps(payload).encode()))
    issuers = {cik: refs.model_copy(update={"submissions": changed})}
    write_sec_intake_current(
        store, saved.checkpoint.model_copy(update={"issuers": issuers}), previous=saved
    )
    assert read_fixed_us_sec_financial(store, target, cutoff=cutoff) is None


@pytest.mark.parametrize(
    ("previous_recipe", "quarter_cover_title", "current_common"),
    [
        ("", "Common Stock", True),
        (":recipe:native-fiscal-v29", "Common Stock", True),
        (":recipe:native-fiscal-v30", "No par value common stock", True),
        (":recipe:native-fiscal-v31", "6.25% Junior Subordinated Notes due 2085", False),
        (
            ":recipe:native-fiscal-v32",
            "Rights, each right convertible into one-twentieth of one share of common stock",
            False,
        ),
        (":recipe:native-fiscal-v33", "Common Stock", True),
        (":recipe:native-fiscal-v34", "Common Stock", True),
        (":recipe:native-fiscal-v35", "Common Stock", True),
        (":recipe:native-fiscal-v38", "Common Stock", True),
        (":recipe:native-fiscal-v39", "Common Stock", True),
        (":recipe:native-fiscal-v40", "Common Stock", True),
        (":recipe:native-fiscal-v42", "Common Stock", True),
        (":recipe:native-fiscal-v43", "Common Stock", True),
        (":recipe:native-fiscal-v44", "Common Stock", True),
        (":recipe:native-fiscal-v45", "Common Stock", True),
        (":recipe:native-fiscal-v46", "Common Stock", True),
        (":recipe:native-fiscal-v48", "Common Stock", True),
        (":recipe:native-fiscal-v57", "Common Stock", True),
        (":recipe:native-fiscal-v59", "Common Stock", True),
        (":recipe:native-fiscal-v60", "Common Stock", True),
    ],
    ids=[
        "legacy",
        "v29",
        "v30-cover",
        "v31-debt-cover",
        "v32-rights-cover",
        "v33-equity",
        "v34-parent-equity",
        "v35-american-family",
        "v38-reported-shares",
        "v39-nyse-cover",
        "v40-operating-interest-revenue",
        "v42-supplemental-cash",
        "v43-share-based-compensation",
        "v44-balance-preceding-annual",
        "v45-finance-principal-nci-short-debt",
        "v46-registrant-prefixed-cover",
        "v48-before-reported-common-repurchases",
        "v57-before-reported-productive-assets",
        "v59-before-reported-software-and-lease-equipment",
        "v60-before-reported-combined-debt-and-capital-leases",
    ],
)
def test_native_selection_reopens_reported_annual_and_quarter_periods_on_recipe_change(
    target, originals, monkeypatch, previous_recipe, quarter_cover_title, current_common
):
    store, period, cover, cutoff = originals
    legacy_title = previous_recipe in {
        ":recipe:native-fiscal-v30",
        ":recipe:native-fiscal-v31",
        ":recipe:native-fiscal-v32",
    }
    with monkeypatch.context() as old_recipe:
        # The current native proof still uses the original bundle wire profile.
        old_recipe.setattr(reader, "_NATIVE_REPLAY_SUFFIX", previous_recipe)
        if legacy_title:
            common_stock = sec_filing_cover._common_stock
            old_recipe.setattr(
                sec_filing_cover,
                "_common_stock",
                lambda title: None if title == quarter_cover_title else common_stock(title),
            )
        previous = read_fixed_us_sec_financial(store, target, cutoff=cutoff)
    assert previous is not None
    if legacy_title:
        assert previous.operands_by_instrument["us:alpaca:class-c"].common_stock is None
    result = read_fixed_us_sec_financial(store, target, cutoff=cutoff)
    assert result is not None
    bundle = previous.reference.partition(":recipe:")[0]
    assert previous.reference == bundle + previous_recipe
    assert result.reference == bundle + ":recipe:native-fiscal-v63"
    later = read_fixed_us_sec_financial(store, target, cutoff=cutoff + timedelta(seconds=1))
    assert later is not None
    assert later.reference == result.reference
    assert later.sec.cutoff > result.sec.cutoff
    issuer = result.sec.by_issuer[sec._CIK]
    assert issuer.periodic_period_end == period.report_end
    assert issuer.periodic_accession == period.filing.accession
    stock = result.operands_by_instrument["us:alpaca:class-c"]
    assert stock.common_stock is current_common
    assert stock.available_at == cover.received_at
    assert stock.annual is not None
    assert stock.annual.amount_usd == 140
    assert stock.annual.period.end == period.report_end
    assert stock.annual.period.start == date(2025, 10, 1)

    # An identical reference still needs the exact retained bodies.
    read = Mock(wraps=store.get_verified_object)
    monkeypatch.setattr(store, "get_verified_object", read)
    assert read_fixed_us_sec_financial(store, target, cutoff=cutoff) == result
    assert any(call.kwargs["sha256"] == cover.body_sha256 for call in read.call_args_list)


@pytest.mark.parametrize("quarter_cover_title", ["Example Inc. Common Stock ($0.50 par value)"])
@pytest.mark.parametrize("quarter_registrant_name", ["EXAMPLE INC."])
def test_native_replay_reclassifies_exact_registrant_prefixed_cover(target, originals, monkeypatch):
    store, period, cover_receipt, cutoff = originals
    with monkeypatch.context() as old_recipe:
        old_recipe.setattr(reader, "_NATIVE_REPLAY_SUFFIX", ":recipe:native-fiscal-v45")
        old_recipe.setattr(
            sec_filing_cover,
            "_FIELD_NAMES",
            sec_filing_cover._FIELD_NAMES - {"EntityRegistrantName"},
        )
        previous = read_fixed_us_sec_financial(store, target, cutoff=cutoff)
    assert previous is not None
    instrument = "us:alpaca:class-c"
    before = previous.operands_by_instrument[instrument]
    assert before.common_stock is None
    result = read_fixed_us_sec_financial(store, target, cutoff=cutoff)
    assert result is not None
    bundle = previous.reference.partition(":recipe:")[0]
    assert result.reference == bundle + ":recipe:native-fiscal-v63"
    after = result.operands_by_instrument[instrument]
    assert after.common_stock is True
    assert after.available_at == before.available_at == cover_receipt.received_at
    assert (after.equity, after.annual) == (before.equity, before.annual)
    assert result.sec.by_issuer[sec._CIK] == previous.sec.by_issuer[sec._CIK]
    assert result.sec.by_issuer[sec._CIK].periodic_accession == period.filing.accession


@pytest.mark.parametrize("quarter_parent_equity", [False])
def test_native_replay_projects_derived_parent_equity_with_unchanged_filing_identity(
    target, originals
):
    store, period, _, cutoff = originals
    result = read_fixed_us_sec_financial(store, target, cutoff=cutoff)
    assert result is not None
    reopened = read_fixed_us_sec_financial(store, target, cutoff=cutoff)
    assert reopened == result
    stock = result.operands_by_instrument["us:alpaca:class-c"]
    assert stock.equity is not None
    assert stock.equity.amount_usd == 80
    assert stock.equity.accession == period.filing.accession
    assert stock.equity.period_end == period.report_end
    assert stock.annual is not None
    assert stock.annual.amount_usd == 140
    assert stock.capitalization is None


@pytest.mark.parametrize("financial_source", ["same", "new_receipt", "rewritten_offset"])
def test_first_financial_replay_reuses_only_the_exact_submissions_receipt(
    target, originals, monkeypatch, financial_source
):
    store, _, _, cutoff = originals
    saved = read_sec_intake_current(store)
    proof, issuers = saved.checkpoint.identity, saved.checkpoint.issuers
    cik = sec._CIK
    query = SecEdgarQuery("submissions", cik)
    financial = issuers[cik].submissions
    raw = read_saved_sec_json(store, financial, query)
    preclose = _save_sec_original(
        store,
        capture_sec_edgar(
            query,
            transport=sec._transport(json.loads(raw.body)),
            contact_email="team@baibai.test",
            attempt_id=UUID(int=190),
            clock=lambda: target.price_close_at - timedelta(seconds=1),
        ),
    )
    assert preclose.body_sha256 == financial.body_sha256
    assert preclose.receipt_id != financial.receipt_id
    proof = proof.model_copy(update={"submissions": {**proof.submissions, cik: preclose}})
    if financial_source != "new_receipt":
        financial = preclose
        if financial_source == "rewritten_offset":
            # The signed receipt ID still names UTC. An equal instant does not repair it.
            financial = preclose.model_copy(
                update={
                    "received_at": preclose.received_at.astimezone(timezone(timedelta(hours=9)))
                }
            )
            assert financial == preclose
        issuers = {**issuers, cik: issuers[cik].model_copy(update={"submissions": financial})}
    write_sec_intake_current(
        store,
        saved.checkpoint.model_copy(update={"identity": proof, "issuers": issuers}),
        previous=saved,
    )
    read = store.get_verified_object
    fetched = []

    def counted(key, **kwargs):
        if key.endswith(preclose.body_sha256):
            fetched.append(key)
        return read(key, **kwargs)

    monkeypatch.setattr(store, "get_verified_object", counted)
    with monkeypatch.context() as uncached:
        uncached.setattr(reader, "_MAX_REUSED_SUBMISSIONS_BYTES", preclose.size - 1)
        baseline = read_fixed_us_sec_financial(store, target, cutoff=cutoff)
    assert len(fetched) == 2
    fetched.clear()
    industry = Mock(wraps=reader.observe_sec_issuer_industry)
    monkeypatch.setattr(reader, "observe_sec_issuer_industry", industry)
    monkeypatch.setattr(reader, "_MAX_REUSED_SUBMISSIONS_BYTES", preclose.size)
    first = read_fixed_us_sec_financial(store, target, cutoff=cutoff)
    assert len(fetched) == (1 if financial_source == "same" else 2)
    assert industry.call_count == 1  # Even a second receipt can have identical bytes.
    assert first == baseline
    if financial_source == "rewritten_offset":
        assert first is None
        return
    assert first is not None
    stock = first.operands_by_instrument["us:alpaca:class-c"]
    assert stock.equity.amount_usd == 80
    assert stock.annual.amount_usd == 140


@pytest.mark.parametrize(
    "failure", ["read_timeout", "missing", "changed", "other_io", 401, 403, 429]
)
def test_failed_cover_read_keeps_its_partial_reference_and_transport_disposition(
    target, originals, monkeypatch, failure
):
    store, period, cover, cutoff = originals
    read = store.get_verified_object
    expiry = []
    transient = []

    def flaky(key, **kwargs):
        if key.endswith(cover.body_sha256) and not expiry:
            expiry.append(key)
            if failure == "read_timeout":
                raise R2Error("fixture original timed out") from ReadTimeoutError(
                    endpoint_url="https://fixture.invalid"
                )
            if failure == "missing":
                return None
            if failure == "changed":
                raise LakePublishError("fixed original failed integrity")
            if isinstance(failure, int):
                raise R2Error("fixture refusal", http_status=failure)
            raise OSError("unclassified original read failure")
        return read(key, **kwargs)

    monkeypatch.setattr(store, "get_verified_object", flaky)
    partial = read_fixed_us_sec_financial(
        store,
        target,
        cutoff=cutoff,
        on_partial_transport=lambda: transient.append(True),
    )
    assert expiry
    assert transient == ([True] if failure == "read_timeout" else [])
    assert partial is not None
    assert reader.incomplete_sec_replay_base(partial.reference) is not None
    assert partial.sec.by_issuer[sec._CIK].periodic_accession == period.filing.accession
    assert not partial.operands_by_instrument  # Only the cover could not be reopened.

    recovered = read_fixed_us_sec_financial(store, target, cutoff=cutoff)
    assert recovered is not None  # Same checkpoint, successful read of the same original.
    assert recovered.reference != partial.reference
    assert reader.incomplete_sec_replay_base(partial.reference) == recovered.reference
    assert reader.incomplete_sec_replay_base(recovered.reference) is None
    operands = recovered.operands_by_instrument["us:alpaca:class-c"]
    assert operands.common_stock is True
    assert operands.equity.amount_usd == 80
    assert operands.annual.amount_usd == 140


@pytest.mark.parametrize(
    ("sic", "has_gross_basis", "expected"),
    [
        ("1000", False, True),
        ("2080", False, True),
        ("3578", False, True),
        ("7370", False, True),
        ("4011", False, True),
        ("4210", False, True),
        ("4213", False, True),
        ("4700", False, None),
        ("4512", False, True),
        ("6552", False, None),
        ("6770", False, None),
        ("5065", True, True),
        ("6021", True, False),
    ],
)
def test_profit_margin_uses_the_issuer_industry_or_reconciled_filing_basis(
    target, originals, sic, has_gross_basis, expected
):
    store, _, _, cutoff = originals
    saved = read_sec_intake_current(store)
    previous = saved.checkpoint.identity
    assert previous is not None
    cik = sec._CIK
    query = SecEdgarQuery("submissions", cik)
    old = read_saved_sec_json(store, previous.submissions[cik], query)
    payload = json.loads(old.body)
    payload["sic"] = sic
    observed = capture_sec_edgar(
        query,
        transport=sec._transport(payload),
        contact_email="team@baibai.test",
        attempt_id=UUID(int=890),
        clock=lambda: old.received_at + timedelta(seconds=1),
    )
    fixed = previous.model_copy(
        update={"submissions": {**previous.submissions, cik: _save_sec_original(store, observed)}}
    )
    checkpoint = saved.checkpoint.model_copy(update={"identity": fixed})
    issuer = checkpoint.issuers[cik]
    facts_query = SecEdgarQuery("companyfacts", cik)
    original_facts = read_saved_sec_json(store, issuer.companyfacts, facts_query)
    facts = json.loads(original_facts.body)
    gaap = facts["facts"]["us-gaap"]
    quarterly = gaap["OperatingIncomeLoss"]["units"]["USD"][:2]
    amounts_by_tag = {"Revenues": (120, 100)}
    if has_gross_basis:
        amounts_by_tag.update(
            RevenueFromContractWithCustomerExcludingAssessedTax=(120, 100),
            CostOfRevenue=(70, 65),
            GrossProfit=(50, 35),
        )
    for tag, amounts in amounts_by_tag.items():
        gaap[tag] = {
            "units": {
                "USD": [
                    {**row, "val": value} for row, value in zip(quarterly, amounts, strict=True)
                ]
            }
        }
    captured = capture_sec_edgar(
        facts_query,
        transport=sec._transport(facts),
        contact_email="team@baibai.test",
        attempt_id=UUID(int=891),
        clock=lambda: original_facts.received_at,
    )
    issuer = issuer.model_copy(update={"companyfacts": _save_sec_original(store, captured)})
    checkpoint = checkpoint.model_copy(update={"issuers": {**checkpoint.issuers, cik: issuer}})
    write_sec_intake_current(store, checkpoint, previous=saved)
    result = read_fixed_us_sec_financial(store, target, cutoff=cutoff)
    assert result is not None
    outcome = result.operands_by_instrument["us:alpaca:class-c"]
    assert outcome.operating_margin_applicable is expected
    assert outcome.capitalization is None
    projection = project_us_listing_financials(
        "us:alpaca:class-c",
        ("XNAS", "GOOG"),
        price_session=target.listing.slice.session,
        price_ready=False,
        cutoff=cutoff,
        sec=result.sec,
        operands_by_instrument=result.operands_by_instrument,
    )
    assert ("operating_recovery" in projection.discovery.growth.matched_paths) is (expected is True)
    assert "profit_growth" in projection.discovery.growth.matched_paths


@pytest.mark.parametrize(
    ("roster_sic", "period_sic", "later", "expected"),
    [
        (None, "7370", "period", True),
        ("6021", "7370", "period", True),
        ("7370", "6021", "period", False),
        ("7370", "4700", "period", None),
        ("7370", "6021", "roster", True),
        ("7370", "6021", "tie", None),
        ("7370", "7370", "tie", True),
        (None, None, "period", None),
    ],
)
def test_quarter_recovery_uses_the_latest_observed_sic_without_rebinding_the_listing(
    target, originals, roster_sic, period_sic, later, expected
):
    store, period, _, cutoff = originals
    cik = period.filing.issuer_cik
    facts = json.loads(period.capture.body)
    # TTM is exactly zero: an improving margin is the only possible discovery route.
    facts["facts"]["us-gaap"]["OperatingIncomeLoss"]["units"]["USD"][3]["val"] = 210
    _replace_companyfacts(store, cik, facts, period.capture.received_at)
    saved = read_sec_intake_current(store)
    proof = saved.checkpoint.identity
    issuer = saved.checkpoint.issuers[cik]

    def with_sic(ref, sic, at):
        raw = read_saved_sec_json(store, ref, SecEdgarQuery("submissions", cik))
        body = json.dumps({**json.loads(raw.body), "sic": sic}).encode()
        return _save_sec_original(store, replace(raw, body=body, received_at=at))

    roster_at = target.price_close_at if later == "period" else cutoff
    period_at = issuer.submissions.received_at if later == "roster" else cutoff
    roster = with_sic(proof.submissions[cik], roster_sic, roster_at)
    updated = with_sic(issuer.submissions, period_sic, period_at)
    checkpoint = saved.checkpoint.model_copy(
        update={
            "identity": proof.model_copy(update={"submissions": {cik: roster}}),
            "issuers": {cik: issuer.model_copy(update={"submissions": updated})},
        }
    )
    write_sec_intake_current(store, checkpoint, previous=saved)
    if later == "period":
        before = read_fixed_us_sec_financial(
            store, target, cutoff=cutoff - timedelta(microseconds=1)
        )
        assert before is None
    result = read_fixed_us_sec_financial(store, target, cutoff=cutoff)
    assert result is not None
    instrument = "us:alpaca:class-c"
    assert result.sec.by_instrument[instrument].reported_ticker.body_sha256 == roster.body_sha256
    outcome = result.operands_by_instrument[instrument]
    assert outcome.annual.amount_usd == 0
    assert outcome.operating_margin_applicable is expected
    assert outcome.available_at == cutoff
    projection = project_us_listing_financials(
        instrument,
        ("XNAS", "GOOG"),
        price_session=target.price_session,
        price_ready=False,
        cutoff=cutoff,
        sec=result.sec,
        operands_by_instrument=result.operands_by_instrument,
    )
    assert projection.discovery.admits_research is (expected is True)


def test_empty_current_price_scope_does_not_read_issuer_originals(target, originals, monkeypatch):
    store, _, _, cutoff = originals
    target = replace(
        target, listing=replace(target.listing, slice=replace(target.listing.slice, rows=()))
    )
    proof = read_sec_intake_current(store).checkpoint.identity
    get_verified = store.get_verified_object
    reads = []

    def track(key, **kwargs):
        reads.append(key.rsplit("/", 1)[-1])
        return get_verified(key, **kwargs)

    monkeypatch.setattr(store, "get_verified_object", track)
    assert read_fixed_us_sec_financial(store, target, cutoff=cutoff) is None
    assert reads == [proof.directory.body_sha256]


@pytest.mark.parametrize(
    "quarter_cover_title",
    ["Common Stock", "Class A Subordinate Voting Shares"],
    ids=["common-stock", "subordinate-voting"],
)
def test_period_eligible_subset_reads_no_other_issuer_bodies_and_keeps_technical_universe(
    target, originals, monkeypatch, tmp_path
):
    store, _, _, cutoff = originals
    previous = read_sec_intake_current(store)
    old = previous.checkpoint.identity
    deferred = tuple((f"EX{i:03d}", f"{2000000 + i:010d}") for i in range(128))
    missing = ("NOTSET", "0003000000")
    symbols = ("GOOG", "GOOGL", *(symbol for symbol, _ in deferred), missing[0])
    instruments = {symbol: f"us:alpaca:{UUID(int=i)}" for i, symbol in enumerate(symbols, 1)}
    listing = sec._master(
        listings=tuple(("XNAS", symbol, instrument) for symbol, instrument in instruments.items())
    )
    target = USSecDailyTarget(listing, target.price_close_at)
    stamp = old.directory.received_at + timedelta(minutes=1)
    rows = [
        *sec._ALPHABET,
        *([int(cik), symbol, symbol, "Nasdaq"] for symbol, cik in (*deferred, missing)),
    ]
    refs = {
        cik: _save_sec_original(store, sec._submissions(symbol, cik=cik, at=stamp))
        for symbol, cik in deferred
    }
    proof = SecCurrentIdentity(
        listing_session=listing.slice.session,
        listing_sha256=target.listing_sha256,
        directory=_save_sec_original(store, sec._directory(rows, at=stamp)),
        submissions={**old.submissions, **refs},
    )
    checkpoint = previous.checkpoint.with_observed_identity(proof, as_of=target.price_close_at)
    previous = write_sec_intake_current(store, checkpoint, previous=previous)

    from unittest.mock import Mock

    from baibai_engine.data_collection.providers import sec_edgar
    from baibai_engine.machine_analysis.observations.financials import us_sec_inputs

    directory_body = sec._directory(rows, at=stamp).body
    decode = Mock(wraps=sec_edgar._read_payload)
    match = Mock(wraps=us_sec_inputs._directory_candidates)
    monkeypatch.setattr(sec_edgar, "_read_payload", decode)
    monkeypatch.setattr(us_sec_inputs, "_directory_candidates", match)
    get_verified = store.get_verified_object
    unused = {ref.body_sha256 for ref in refs.values()}
    reads = []

    def track_read(key, **kwargs):
        digest = key.rsplit("/", 1)[-1]
        assert digest not in unused, (
            "an issuer without eligible periods must not reopen Submissions"
        )
        reads.append(digest)
        return get_verified(key, **kwargs)

    monkeypatch.setattr(store, "get_verified_object", track_read)
    result = read_fixed_us_sec_financial(store, target, cutoff=cutoff)
    assert result is not None
    own = result.sec.by_instrument[instruments["GOOG"]].reported_ticker
    assert own.receipt_id == old.submissions[sec._CIK].receipt_id
    assert own.received_at == old.submissions[sec._CIK].received_at
    assert reads.count(own.body_sha256) == 1
    assert sum(call.args == (directory_body,) for call in decode.call_args_list) == 1
    assert match.call_count == 1
    assert result.sec.unbound == {
        **{instruments[symbol]: "periodic_source_missing" for symbol, _ in deferred},
        instruments[missing[0]]: "submissions_missing",
    }
    original_reads = list(reads)
    assert read_fixed_us_sec_financial(store, target, cutoff=cutoff) == result
    assert reads == original_reads * 2

    technical_symbol = deferred[0][0]
    technical_id = instruments[technical_symbol]
    tech_model = GeneratedModel(
        model_id="technical_analysis",
        subject=technical_id,
        calculation_revision="fixture",
        payload={
            "market": "US",
            "ticker": technical_symbol,
            "primary_mic": "XNAS",
            "price_source": "alpaca_sip_daily_split",
        },
    )
    session = listing.slice.session
    technical = USTechnicalInput(
        session,
        session,
        target.price_close_at,
        cutoff,
        target.listing_sha256,
        listing.source,
        listing.received_at,
        (tech_model,),
        tuple(
            USDiscoveryRow(
                USPriceTarget(("XNAS", symbol), instrument),
                TechnicalDiscovery("matched", session.isoformat(), True)
                if instrument == technical_id
                else TechnicalDiscovery("unavailable", None, False),
                instrument != technical_id,
            )
            for symbol, instrument in instruments.items()
        ),
    )
    runs = tmp_path / "runs.sqlite"
    ready = ReadyUSSplit(technical, "a" * 64, "b" * 64, result)
    assert (
        seed_us_publication(
            runs, previous=None, ready=ready, source_key="fixture:split", cutoff=cutoff
        )
        == "published"
    )
    publication = read_us_discovery_context(
        path=runs,
        as_of=session,
        known_at=datetime.now(UTC),
        generation_id=None,
        selection_id=None,
        page=0,
    )
    assert (
        publication["universe_count"],
        publication["technical_matched_count"],
        publication["financial_candidate_count"],
    ) == (len(instruments), 1, 1)
    assert publication["financial_input_unresolved_count"] == len(instruments) - 1
    candidates = {row["symbol"]: row for row in publication["candidates"]}
    assert set(candidates) == {"GOOG", technical_symbol}
    assert candidates[technical_symbol]["financial_screening"]["growth"] == {
        "state": "input_unresolved",
        "missing": ["periodic_source_missing"],
        "matched_paths": [],
    }


def test_expired_replay_budget_does_not_start_checkpoint_io(target, originals, monkeypatch):
    store, _, _, cutoff = originals

    def no_io(*_, **__):
        pytest.fail("no R2 read may start after the replay budget is exhausted")

    monkeypatch.setattr(store, "get_checked_object", no_io)
    assert (
        read_fixed_us_sec_financial(store, target, cutoff=cutoff, within_budget=lambda: False)
        is None
    )


@pytest.mark.parametrize("explicit_stop", [False, True])
def test_replay_budget_expiring_during_one_original_exposes_no_partial_result(
    target, originals, monkeypatch, explicit_stop
):
    store, _, _, cutoff = originals
    baseline = read_fixed_us_sec_financial(store, target, cutoff=cutoff)
    assert baseline is not None
    assert baseline.operands_by_instrument
    raw = store.get_verified_object
    started = []
    elapsed = [0]
    transported = []

    def expire(key, **kwargs):
        assert elapsed[0] == 0, "no additional original may start after expiry"
        started.append(key)
        elapsed[0] = 20
        if explicit_stop:
            raise R2OperationStopped("explicit configured rejection")
        return raw(key, **kwargs)

    def replay():
        return read_fixed_us_sec_financial(
            store,
            target,
            cutoff=cutoff,
            within_budget=lambda: elapsed[0] < 20,
            on_partial_transport=lambda: transported.append(True),
        )

    monkeypatch.setattr(store, "get_verified_object", expire)
    if explicit_stop:
        with pytest.raises(R2OperationStopped, match="explicit configured rejection"):
            replay()
    else:
        assert replay() is None
    assert len(started) == 1
    assert not transported
    monkeypatch.setattr(store, "get_verified_object", raw)
    assert read_fixed_us_sec_financial(store, target, cutoff=cutoff) == baseline


def test_future_quarter_index_cannot_turn_a_known_fy_into_a_current_quarter(target, originals):
    store, period, _, _ = originals
    result = read_fixed_us_sec_financial(store, target, cutoff=period.capture.received_at)
    assert result is not None
    known = result.sec.by_issuer[sec._CIK]
    assert known.periodic_period_end == date(2025, 12, 31)
    assert known.periodic_accession != period.filing.accession
    assert not result.operands_by_instrument


@pytest.mark.parametrize(
    "annual_columns",
    [(date(2024, 1, 1), 137), (date(2024, 2, 1), 137), (date(2024, 2, 1), None)],
    ids=["comparable", "short-prior", "short-prior-no-equity"],
)
@pytest.mark.parametrize(
    ("title", "cover_state", "expected_stock", "growth_state", "missing"),
    [
        ("Common Stock", "available", True, "input_unresolved", ("quarter_comparatives_missing",)),
        ("Preferred Stock", "available", False, "not_selected", ()),
        ("2.600% Junior Subordinated Notes due 2028", "available", False, "not_selected", ()),
        ("Preferred Stock", "too_late", None, "input_unresolved", ("common_stock_unverified",)),
        (
            "Preferred Stock",
            "wrong_document",
            None,
            "input_unresolved",
            ("common_stock_unverified",),
        ),
        ("Common Stock", "too_late", None, "input_unresolved", ("common_stock_unverified",)),
        ("Common Stock", "wrong_document", None, "input_unresolved", ("common_stock_unverified",)),
        ("Common Stock", "mixed", True, "input_unresolved", ("quarter_comparatives_missing",)),
    ],
)
def test_original_annual_cover_classifies_the_exact_stock_without_inventing_quarterly_growth(
    target, originals, annual_columns, title, cover_state, expected_stock, growth_state, missing
):
    store, quarter, front_page, cutoff = originals
    cik = quarter.filing.issuer_cik
    saved = read_sec_intake_current(store)
    refs = saved.checkpoint.issuers[cik]
    (accession,) = refs.filings.keys() - {quarter.filing.accession}
    original = refs.filings[accession]
    document = "unrelated.htm" if cover_state == "wrong_document" else "example-10k.htm"
    rows = cover._row(title, symbol="GOOG", venue="Nasdaq")
    contexts = cover._context(cik=cik)
    if cover_state == "mixed":
        rows += cover._row("Preferred Stock", symbol="GOOGL", venue="Nasdaq", ref="b")
        contexts += cover._context(ref="b", cik=cik)
    raw = cover._capture(rows, contexts=contexts).body
    assert original.index is not None
    annual_cover = front_page.model_copy(
        update={
            "url": original.index.url.rsplit("/", 1)[0] + "/" + document,
            "received_at": cutoff + timedelta(seconds=1)
            if cover_state == "too_late"
            else front_page.received_at,
            "body_sha256": sha256(raw).hexdigest(),
            "size": len(raw),
        }
    )
    write_sec_original(store, annual_cover, raw)
    annual_only = refs.model_copy(
        update={"filings": {accession: original.model_copy(update={"cover": annual_cover})}}
    )
    write_sec_intake_current(
        store,
        saved.checkpoint.model_copy(update={"issuers": {cik: annual_only}}),
        previous=saved,
    )

    result = read_fixed_us_sec_financial(store, target, cutoff=cutoff)
    prior_start, parent_equity = annual_columns
    balance_only = prior_start.month == 2
    if balance_only and (expected_stock is not True or parent_equity is None):
        excluded = (
            {"us:alpaca:class-c"}
            if expected_stock is False
            else {"us:alpaca:class-a"}
            if cover_state == "mixed"
            else set()
        )
        if not excluded:
            assert result is None  # No comparable flow, covered equity or disproved common class.
            return
        assert result is not None
        assert result.sec.by_issuer[cik].periodic == ()
        assert result.sec.by_issuer[cik].periodic_accession == accession
        assert set(result.operands_by_instrument) == excluded
        for index, (instrument, symbol) in enumerate(
            (("us:alpaca:class-c", "GOOG"), ("us:alpaca:class-a", "GOOGL"))
        ):
            operands = result.operands_by_instrument.get(instrument)
            is_excluded = instrument in excluded
            if is_excluded:
                assert operands is not None
                assert operands.common_stock is False
                assert operands.available_at == annual_cover.received_at
                assert operands.equity is operands.annual is operands.capitalization is None
                assert operands.listing_cover_witness is None
            else:
                assert operands is None
            projected = project_us_listing_financials(
                instrument,
                ("XNAS", symbol),
                price_session=target.price_session,
                price_ready=True,
                cutoff=cutoff,
                sec=result.sec,
                operands_by_instrument=result.operands_by_instrument,
            )
            assert projected.common_stock is (False if is_excluded else None)
            assert projected.discovery.growth.state == (
                "not_selected" if is_excluded else "input_unresolved"
            )
            assert not projected.discovery.admits_research
            row = USSelectionRow(
                instrument_id=f"us:alpaca:{UUID(int=index + 1)}",
                primary_mic="XNAS",
                symbol=symbol,
                technical_state="matched",
                price_ready=True,
                missing_current=False,
                financial=USFinancialSelection(
                    common_stock=projected.common_stock,
                    growth=projected.discovery.growth,
                    operating_recovery=None,
                ),
            )
            assert row.admits_research is (not is_excluded)
        return
    assert result is not None
    assert result.sec.by_issuer[cik].periodic_accession == accession
    if balance_only:
        assert result.sec.by_issuer[cik].periodic == ()
    instrument = "us:alpaca:class-c"
    operands = result.operands_by_instrument.get(instrument)
    if expected_stock is None:
        assert operands is None
    else:
        assert operands is not None
        assert operands.common_stock is expected_stock
        assert operands.available_at == annual_cover.received_at
        assert operands.equity is not None
        assert operands.equity.accession == accession
        assert operands.equity.period_end == date(2025, 12, 31)
        assert operands.equity.amount_usd == 137
        assert operands.annual is None
        assert operands.capitalization is None
    sibling = result.operands_by_instrument.get("us:alpaca:class-a")
    if cover_state == "mixed":
        assert sibling is not None
        assert sibling.common_stock is False
        if balance_only:
            assert sibling.equity is None
    else:
        assert sibling is None

    projected = project_us_listing_financials(
        instrument,
        ("XNAS", "GOOG"),
        price_session=target.listing.slice.session,
        price_ready=False,
        cutoff=cutoff,
        sec=result.sec,
        operands_by_instrument=result.operands_by_instrument,
    )
    if balance_only:
        assert projected.model.payload["operands"]["equity"]["amount_usd"] == "137"
    assert projected.common_stock is expected_stock
    assert projected.discovery.growth.state == growth_state
    assert projected.discovery.growth.missing == missing
    assert not projected.discovery.admits_research
    if balance_only:
        corrected_at = cutoff + timedelta(minutes=1)
        _observe_amendment(store, operands.equity.period_end, received_at=corrected_at)
        corrected = read_fixed_us_sec_financial(store, target, cutoff=corrected_at)
        assert corrected.sec.by_issuer[cik].periodic == "annual_amendment_unresolved"
        assert not corrected.operands_by_instrument


@pytest.mark.parametrize("case", ["annual", "normal_quarter", "future", "missing_original"])
def test_year_end_release_only_supplements_the_selected_annual_original(
    target, originals, monkeypatch, case
):
    store, quarter, front_page, cutoff = originals
    cik = quarter.filing.issuer_cik
    saved = read_sec_intake_current(store)
    refs = saved.checkpoint.issuers[cik]
    annual_accession = next(acc for acc in refs.filings if acc != quarter.filing.accession)
    annual = refs.filings[annual_accession]
    assert annual.index is not None

    def retain(body, url, received_at):
        ref = front_page.model_copy(
            update={
                "url": url,
                "body_sha256": sha256(body).hexdigest(),
                "size": len(body),
                "received_at": received_at,
                "receipt_id": "Q4-fixture:" + sha256(body).hexdigest(),
            }
        )
        write_sec_original(store, ref, body)
        return ref

    annual_url = annual.index.url.rsplit("/", 1)[0] + "/example-10k.htm"
    annual_cover = retain(
        cover._capture(
            cover._row("Common Stock", symbol="GOOG", venue="Nasdaq"),
            contexts=cover._context(cik=cik),
        ).body,
        annual_url,
        front_page.received_at,
    )
    release_accession = f"{cik}-26-000019"
    release_index_url = sec_filing_index_url(cik, release_accession)
    exhibit_url = release_index_url.rsplit("/", 1)[0] + "/results.htm"
    release_index = retain(b"pinned Q4 index", release_index_url, front_page.received_at)
    exhibit_bytes = b"pinned Q4 exhibit; decoder behavior is verified by the provider tests"
    exhibit_ref = retain(
        exhibit_bytes,
        exhibit_url,
        cutoff + timedelta(microseconds=1) if case == "future" else front_page.received_at,
    )
    release_refs = SecYearEndReleaseReceipts(index=release_index, exhibit=exhibit_ref)
    annual = annual.model_copy(
        update={"cover": annual_cover, "year_end_release": release_refs, "acquisition": "ready"},
    )
    filings = {annual_accession: annual}
    if case == "normal_quarter":
        filings[quarter.filing.accession] = refs.filings[quarter.filing.accession]
    write_sec_intake_current(
        store,
        saved.checkpoint.model_copy(
            update={"issuers": {cik: refs.model_copy(update={"filings": filings})}}
        ),
        previous=saved,
    )

    if case == "missing_original":
        get = store.get_verified_object

        def lose_one_original(key, **kwargs):
            if key.endswith(exhibit_ref.body_sha256):
                raise OSError("fixture: original unavailable")
            return get(key, **kwargs)

        monkeypatch.setattr(store, "get_verified_object", lose_one_original)

    def read_release(_, original, *, annual, prior_end, read_body, **kwargs):
        assert original == release_refs
        assert kwargs["expected_annual_revenue_usd"] is None
        assert kwargs["expected_annual_operating_income_usd"] == (120, 110)
        assert read_body(original.index) == b"pinned Q4 index"
        assert read_body(original.exhibit) == exhibit_bytes
        return SecYearEndRelease(
            issuer_cik=cik,
            annual_accession=annual.accession,
            release_accession=release_accession,
            current_end=annual.report_end,
            prior_end=prior_end,
            current_revenue_usd=50,
            prior_revenue_usd=40,
            current_operating_income_usd=15,
            prior_operating_income_usd=9,
            accepted_at=annual.accepted_at - timedelta(minutes=1),
            received_at=exhibit_ref.received_at,
            index_receipt_id=release_index.receipt_id,
            index_sha256=release_index.body_sha256,
            exhibit_receipt_id=exhibit_ref.receipt_id,
            exhibit_sha256=exhibit_ref.body_sha256,
            exhibit_url=exhibit_url,
        )

    read = Mock(side_effect=read_release)
    monkeypatch.setattr(reader, "read_retained_sec_year_end_release", read)
    result = read_fixed_us_sec_financial(store, target, cutoff=cutoff)
    assert result is not None
    issuer = result.sec.by_issuer[cik]
    instrument = "us:alpaca:class-c"
    projection = project_us_listing_financials(
        instrument,
        ("XNAS", "GOOG"),
        price_session=target.listing.slice.session,
        price_ready=False,
        cutoff=cutoff,
        sec=result.sec,
        operands_by_instrument=result.operands_by_instrument,
    )
    assert projection.model is not None
    source = projection.model.payload["issuer_observations"]
    assert read.call_count == int(case in ("annual", "missing_original"))
    if case == "annual":
        assert issuer.periodic_accession == annual_accession
        assert projection.discovery.growth.matched_paths == ("profit_growth",)
        assert "operating_recovery" not in projection.discovery.growth.matched_paths
        assert source["year_end_release"]["release_accession"] == release_accession
        assert source["year_end_release"]["current_revenue_usd"] == 50
        assert result.operands_by_instrument[instrument].annual.amount_usd == 120
    elif case == "normal_quarter":
        assert issuer.periodic_accession == quarter.filing.accession
        assert "year_end_release" not in source
    else:
        assert issuer.periodic_accession == annual_accession
        assert projection.discovery.growth.missing == ("quarter_comparatives_missing",)
        assert "year_end_release" not in source
        assert (":incomplete:" in result.reference) is (case == "missing_original")


def _replace_companyfacts(store, cik, facts, cutoff):
    saved = read_sec_intake_current(store)
    ref = saved.checkpoint.issuers[cik]
    observed = capture_sec_edgar(
        SecEdgarQuery("companyfacts", cik),
        transport=sec._transport(facts),
        contact_email="team@baibai.test",
        attempt_id=UUID(int=916),
        clock=lambda: cutoff,
    )
    updated = ref.model_copy(update={"companyfacts": _save_sec_original(store, observed)})
    write_sec_intake_current(
        store, saved.checkpoint.model_copy(update={"issuers": {cik: updated}}), previous=saved
    )


def test_native_replay_with_unreported_quarterly_operating_income_still_keeps_sales_and_equity(
    target, originals
):
    store, period, _, cutoff = originals
    cik, accession = period.filing.issuer_cik, period.filing.accession
    facts = json.loads(period.capture.body)
    gaap = facts["facts"]["us-gaap"]
    operating = gaap["OperatingIncomeLoss"]["units"]["USD"]
    gaap["Revenues"]["units"]["USD"] = [
        {**column, "val": 10 * column["val"]} for column in operating if column["accn"] == accession
    ]
    gaap["OperatingIncomeLoss"]["units"]["USD"] = [
        column for column in operating if column["accn"] != accession
    ]
    _replace_companyfacts(store, cik, facts, cutoff)
    result = read_fixed_us_sec_financial(store, target, cutoff=cutoff)
    assert result is not None
    by_name = {row.metric: row for row in result.sec.by_issuer[cik].periodic}
    assert (by_name["revenue"].current.amount, by_name["revenue"].prior.amount) == (300, 200)
    assert by_name["operating_income"].current == "no_fact_for_scope"
    instrument = "us:alpaca:class-c"
    assert result.operands_by_instrument[instrument].equity.amount_usd == 80
    assert result.operands_by_instrument[instrument].annual is None
    projection = project_us_listing_financials(
        instrument,
        ("XNAS", "GOOG"),
        price_session=target.listing.slice.session,
        price_ready=False,
        cutoff=cutoff,
        sec=result.sec,
        operands_by_instrument=result.operands_by_instrument,
    )
    assert projection.model is not None
    assert not projection.discovery.admits_research  # Selection still requires observed earnings.
    assert (
        projection.model.payload["issuer_observations"]["periodic"][0]["current"]["amount"] == "300"
    )


@pytest.mark.parametrize("case", ["reconciled", "prior_mismatch", "missing_ytd"])
def test_sec_quarterly_recovery_does_not_require_cumulative_operating_income(
    target, originals, case
):
    store, period, _, cutoff = originals
    cik = period.filing.issuer_cik
    facts = json.loads(period.capture.body)
    gaap = facts["facts"]["us-gaap"]
    del gaap["Revenues"]
    operating = gaap["OperatingIncomeLoss"]["units"]["USD"]
    inclusive = "RevenueFromContractWithCustomerIncludingAssessedTax"
    for tag, amounts in {
        inclusive: (120, 100, 340, 320),
        "CostOfGoodsAndServicesSold": (70, 65),
        "GrossProfit": (50, 34 if case == "prior_mismatch" else 35),
    }.items():
        gaap[tag] = {"units": {"USD": [{**operating[i], "val": v} for i, v in enumerate(amounts)]}}
    del operating[2:4]  # No YTD income: fiscal dates are witnessed by revenue, not a TTM guess.
    if case == "missing_ytd":
        gaap[inclusive]["units"]["USD"].pop()
    _replace_companyfacts(store, cik, facts, cutoff)
    result = read_fixed_us_sec_financial(store, target, cutoff=cutoff)
    if case == "missing_ytd":
        assert result is None
        return
    assert result is not None
    instrument = "us:alpaca:class-c"
    assert result.operands_by_instrument[instrument].annual is None
    projection = project_us_listing_financials(
        instrument,
        ("XNAS", "GOOG"),
        price_session=target.price_session,
        price_ready=False,
        cutoff=cutoff,
        sec=result.sec,
        operands_by_instrument=result.operands_by_instrument,
    )
    sales = next(row for row in result.sec.by_issuer[cik].periodic if row.metric == "revenue")
    if case == "prior_mismatch":
        assert sales.current == sales.prior == "unmapped_concept_or_unit"
        assert not projection.discovery.admits_research
    else:
        assert sales.current.concept == sales.prior.concept == f"us-gaap:{inclusive}"
        assert (sales.current.amount, sales.prior.amount) == (120, 100)
        assert projection.discovery.growth.matched_paths == ("operating_recovery",)


def _observe_amendment(
    store,
    report_end,
    *,
    received_at,
    form="10-K/A",
    document="amendment.htm",
    identity_only=False,
    suffix="009999",
):
    """Only the changed native Submissions receipt exists; neither new index nor cover was read."""
    saved = read_sec_intake_current(store)
    checkpoint = saved.checkpoint
    refs = checkpoint.issuers[sec._CIK]
    query = SecEdgarQuery("submissions", sec._CIK)
    recent = read_saved_sec_json(store, refs.submissions, query)
    payload = json.loads(recent.body)
    accession = f"{sec._CIK}-26-{suffix}"
    fields = payload["filings"]["recent"]
    fields["accessionNumber"].append(accession)
    fields["form"].append(form)
    fields["reportDate"].append(report_end.isoformat())
    fields["acceptanceDateTime"].append((received_at - timedelta(seconds=30)).isoformat())
    fields["primaryDocument"].append(document)
    if "filingDate" in fields:
        fields["filingDate"].append(received_at.date().isoformat())
    captured = capture_sec_edgar(
        query,
        transport=sec._transport(payload),
        contact_email="team@baibai.test",
        attempt_id=UUID(int=93),
        clock=lambda: received_at,
    )
    assert accession not in refs.filings
    ref = _save_sec_original(store, captured)
    if identity_only:
        identity = checkpoint.identity
        assert identity is not None
        advanced_identity = identity.model_copy(
            update={"submissions": {**identity.submissions, sec._CIK: ref}}
        )
        updated = checkpoint.model_copy(update={"identity": advanced_identity})
    else:
        advanced = refs.model_copy(update={"submissions": ref})
        updated = checkpoint.model_copy(
            update={"issuers": {**checkpoint.issuers, sec._CIK: advanced}}
        )
    write_sec_intake_current(store, updated, previous=saved)
    return accession


def _retain_amendment_scope(
    store, accession, note, stamp, *, extra_document=None, include_cover=True
):
    saved = read_sec_intake_current(store)
    refs = saved.checkpoint.issuers[sec._CIK]
    index_url = sec_filing_index_url(sec._CIK, accession)

    def html_ref(url, raw):
        ref = SecRawReceipt(
            url=url,
            received_at=stamp,
            status_code=200,
            size=len(raw),
            body_sha256=sha256(raw).hexdigest(),
            headers=(("Content-Type", "text/html"),),
        )
        write_sec_original(store, ref, raw)
        return ref

    def row(seq, doc, kind):
        return (
            f'<tr><td>{seq}</td><td>{kind}</td><td><a href="{doc}">{doc}</a></td>'
            f"<td>{kind}</td><td>100</td></tr>"
        )

    index_body = (
        f"<html><head><title>EDGAR Filing Documents for {accession}</title></head>"
        '<body><div class="formGrouping"><div class="infoHead">Period of Report</div>'
        '<div class="info">2025-12-31</div></div><div id="contentDiv">'
        '<!-- START DOCUMENT DIV --><table summary="Document Format Files">'
        + row(1, "amendment.htm", "10-K/A")
        + row(2, "ex31-1.htm", "EX-31.1")
        + row(3, "ex31-2.htm", "EX-31.2")
        + (row(4, "other.htm", extra_document) if extra_document else "")
        + f'<tr><td></td><td>Complete submission text file</td><td><a href="{accession}.txt">'
        "Complete submission text file</a></td><td></td><td>100</td></tr></table>"
        '<!-- END DOCUMENT DIV --><!-- START FILER DIV --><div class="filerDiv">Issuer</div>'
        "<!-- END FILER DIV --></div></body></html>"
    ).encode()
    context = (
        '<xbrli:context id="a"><xbrli:entity><xbrli:identifier scheme="http://www.sec.gov/CIK">'
        f"{sec._CIK}</xbrli:identifier></xbrli:entity><xbrli:period>"
        "<xbrli:startDate>2025-01-01</xbrli:startDate>"
        "<xbrli:endDate>2025-12-31</xbrli:endDate></xbrli:period></xbrli:context>"
    )
    capture = cover._capture(
        "",
        contexts=context,
        hidden=cover._fact("AmendmentDescription", note) + cover._fact("AmendmentFlag", "true"),
    )
    body = capture.body.replace(
        b"</body>",
        (
            f"<div>{cover._fact('DocumentType', '10-K/A')}</div>"
            f"<p>Explanatory Note</p><p>{note}</p><p>Part IV</p></body>"
        ).encode(),
    )
    index = html_ref(index_url, index_body)
    primary = (
        html_ref(index_url.rsplit("/", 1)[0] + "/amendment.htm", body) if include_cover else None
    )
    updated = refs.model_copy(
        update={
            "filings": {**refs.filings, accession: SecFilingReceipts(index=index, cover=primary)}
        }
    )
    write_sec_intake_current(
        store,
        saved.checkpoint.model_copy(
            update={"issuers": {**saved.checkpoint.issuers, sec._CIK: updated}}
        ),
        previous=saved,
    )


@pytest.mark.parametrize("with_filing_date", [True])
@pytest.mark.parametrize(
    ("identity_only", "fault"),
    [
        (False, None),
        (True, None),
        (False, "mixed"),
        (False, "unexpected_exhibit"),
        (True, "no_cover"),
        (False, "second_unsafe"),
    ],
)
def test_proved_annual_amendment_does_not_replace_original_annual_cash(
    target, originals, with_filing_date, identity_only, fault
):
    store, period, _, cutoff = originals
    _prior_primary_cash_fixture(store, period, cutoff, recovery=False)
    before = read_fixed_us_sec_financial(store, target, cutoff=cutoff)
    assert before is not None
    cik = period.filing.issuer_cik
    original = before.sec.by_issuer[cik]
    assert original.preceding_annual_cash is not None
    observed_at = cutoff + timedelta(minutes=1)
    accession = _observe_amendment(
        store, date(2025, 12, 31), received_at=observed_at, identity_only=identity_only
    )
    blocked = read_fixed_us_sec_financial(store, target, cutoff=observed_at)
    assert blocked is not None
    assert blocked.sec.by_issuer[cik].preceding_annual_cash is None
    proof_at = observed_at + timedelta(seconds=1)
    note = cover._CERT_SCOPE if fault != "mixed" else cover._CERT_SCOPE + " Item 8 is also amended."
    _retain_amendment_scope(
        store,
        accession,
        note,
        proof_at,
        extra_document="EX-99.1" if fault == "unexpected_exhibit" else None,
        include_cover=fault != "no_cover",
    )
    # Newly retained proof must not be applied to the earlier cutoff.
    early = read_fixed_us_sec_financial(store, target, cutoff=observed_at)
    assert early is not None
    assert early.sec.by_issuer[cik].preceding_annual_cash is None
    if fault == "second_unsafe":
        proof_at += timedelta(seconds=1)
        _observe_amendment(
            store,
            date(2025, 12, 31),
            received_at=proof_at,
            identity_only=not identity_only,
            suffix="009998",
        )
    after = read_fixed_us_sec_financial(store, target, cutoff=proof_at)
    assert after is not None
    result = after.sec.by_issuer[cik]
    assert result.periodic_accession == original.periodic_accession
    stock = after.operands_by_instrument["us:alpaca:class-c"]
    old = before.operands_by_instrument["us:alpaca:class-c"]
    assert stock.equity == old.equity
    if fault is not None:
        assert result.preceding_annual_cash is None
        assert stock.annual is None
        return
    assert result.preceding_annual_cash is not None
    assert stock.annual == old.annual
    assert stock.available_at == proof_at
    projected = project_us_listing_financials(
        "us:alpaca:class-c",
        ("XNAS", "GOOG"),
        price_session=target.price_session,
        price_ready=True,
        cutoff=proof_at,
        sec=after.sec,
        operands_by_instrument=after.operands_by_instrument,
    )
    notes = reported_issuer_cash_notes(projected.model.payload)
    assert (
        notes["reported_preceding_annual_cash"]["reported_cash_after_ppe"][
            "operating_cash_flow_after_ppe"
        ]
        == 140
    )


@pytest.mark.parametrize("document", ["amendment.htm", ""], ids=["named", "unnamed"])
@pytest.mark.parametrize("current", [True, False], ids=["current-quarter", "older-quarter"])
@pytest.mark.parametrize("identity_only", [False, True], ids=["finance", "identity"])
def test_unindexed_quarter_amendment_does_not_reissue_disputed_current_facts(
    target, originals, current, document, identity_only
):
    store, period, _, cutoff = originals
    before = read_fixed_us_sec_financial(store, target, cutoff=cutoff)
    assert before is not None
    assert before.operands_by_instrument["us:alpaca:class-c"].equity.amount_usd == 80
    observed_at = cutoff + timedelta(minutes=1)
    amended = period.report_end if current else date(2026, 6, 30)
    _observe_amendment(
        store,
        amended,
        received_at=observed_at,
        form="10-Q/A",
        document=document,
        identity_only=identity_only,
    )
    if identity_only:
        early = read_fixed_us_sec_financial(store, target, cutoff=cutoff)
        assert early is not None
        assert early.sec.by_issuer[sec._CIK].periodic_accession == period.filing.accession
        assert early.operands_by_instrument["us:alpaca:class-c"].equity.amount_usd == 80
    after = read_fixed_us_sec_financial(store, target, cutoff=observed_at)
    assert after is not None
    assert after.reference != before.reference
    issuer = after.sec.by_issuer[sec._CIK]
    if current:
        assert not after.operands_by_instrument
        assert issuer.periodic == "periodic_source_missing"
        assert issuer.periodic_accession is None
    else:
        assert issuer.periodic_accession == period.filing.accession
        assert after.operands_by_instrument["us:alpaca:class-c"].equity.amount_usd == 80


@pytest.mark.parametrize(
    ("fault", "state"),
    [("index_io", "periodic_source_missing"), ("bad_period", "invalid_periodic_evidence")],
)
def test_known_amendment_failed_reopen_replaces_old_quarter_without_using_invalid_evidence(
    target, originals, monkeypatch, fault, state
):
    store, period, _, cutoff = originals
    facts = json.loads(period.capture.body)
    gaap = facts["facts"]["us-gaap"]
    years = [
        point for point in gaap["OperatingIncomeLoss"]["units"]["USD"] if point["form"] == "10-K"
    ]
    gaap["NetCashProvidedByUsedInOperatingActivities"] = {"units": {"USD": years}}
    _replace_companyfacts(store, period.filing.issuer_cik, facts, cutoff)
    before = read_fixed_us_sec_financial(store, target, cutoff=cutoff)
    assert before is not None
    assert before.sec.by_issuer[period.filing.issuer_cik].preceding_annual_cash is not None
    assert before.operands_by_instrument["us:alpaca:class-c"].equity.amount_usd == 80
    observed = cutoff + timedelta(minutes=1)
    _observe_amendment(store, period.report_end, received_at=observed, form="10-Q/A")
    saved = read_sec_intake_current(store)
    cik = period.filing.issuer_cik
    issuer = saved.checkpoint.issuers[cik]
    original = issuer.filings[period.filing.accession].index
    accession = f"{cik}-26-009999"
    body = reader._body(store, original).replace(
        period.filing.accession.encode(), accession.encode()
    )
    if fault == "bad_period":
        body = body.replace(str(period.report_end).encode(), b"2026-06-30")
    ref = original.model_copy(
        update={
            "url": sec_filing_index_url(cik, accession),
            "received_at": observed,
            "body_sha256": sha256(body).hexdigest(),
            "size": len(body),
        }
    )
    write_sec_original(store, ref, body)
    filings = {**issuer.filings, accession: SecFilingReceipts(index=ref)}
    issuers = {**saved.checkpoint.issuers, cik: issuer.model_copy(update={"filings": filings})}
    write_sec_intake_current(
        store, saved.checkpoint.model_copy(update={"issuers": issuers}), previous=saved
    )
    read = store.get_verified_object

    def open_original(key, **kwargs):
        if fault == "index_io" and key.endswith(ref.body_sha256):
            raise OSError("temporary original read failure")
        return read(key, **kwargs)

    monkeypatch.setattr(store, "get_verified_object", open_original)
    after = read_fixed_us_sec_financial(store, target, cutoff=observed)
    assert after is not None
    assert after.sec.by_issuer[cik].periodic == state
    assert after.sec.by_issuer[cik].preceding_annual_cash is None
    assert not after.operands_by_instrument
    projected = project_us_listing_financials(
        "us:alpaca:class-c",
        ("XNAS", "GOOG"),
        price_session=target.listing.slice.session,
        price_ready=False,
        cutoff=observed,
        sec=after.sec,
        operands_by_instrument=after.operands_by_instrument,
    )
    assert "preceding_annual_cash" not in projected.model.payload["issuer_observations"]
    assert (reader.incomplete_sec_replay_base(after.reference) is not None) == (fault == "index_io")


@pytest.mark.parametrize(
    ("amended_end", "ttm_expected"),
    [(date(2025, 12, 31), None), (date(2024, 12, 31), 140)],
)
@pytest.mark.parametrize("identity_only", [False, True], ids=["finance", "identity"])
def test_native_annual_amendment_blocks_only_the_ttm_input_for_its_exact_fy(
    target, originals, amended_end, ttm_expected, identity_only
):
    store, period, _, cutoff = originals
    before = read_fixed_us_sec_financial(store, target, cutoff=cutoff)
    assert before is not None
    old = before.operands_by_instrument["us:alpaca:class-c"]
    assert old.annual.amount_usd == 140

    observed_at = cutoff + timedelta(minutes=1)
    _observe_amendment(store, amended_end, received_at=observed_at, identity_only=identity_only)
    if identity_only:
        early = read_fixed_us_sec_financial(store, target, cutoff=cutoff)
        assert early is not None
        assert early.sec.by_issuer[sec._CIK].periodic == before.sec.by_issuer[sec._CIK].periodic
        early_stock = early.operands_by_instrument["us:alpaca:class-c"]
        assert (early_stock.equity, early_stock.annual, early_stock.available_at) == (
            old.equity,
            old.annual,
            old.available_at,
        )
    after = read_fixed_us_sec_financial(store, target, cutoff=observed_at)
    assert after is not None
    issuer = after.sec.by_issuer[sec._CIK]
    assert issuer.periodic_accession == period.filing.accession
    prior = before.sec.by_issuer[sec._CIK]
    assert issuer.periodic_period_end == prior.periodic_period_end
    for current, former in zip(issuer.periodic, prior.periodic, strict=True):
        assert (current.metric, current.basis, current.current_period, current.prior_period) == (
            former.metric,
            former.basis,
            former.current_period,
            former.prior_period,
        )
        for a, b in ((current.current, former.current), (current.prior, former.prior)):
            assert getattr(a, "amount", a) == getattr(b, "amount", b)
    output = after.operands_by_instrument["us:alpaca:class-c"]
    assert output.common_stock is old.common_stock is True
    assert output.equity == old.equity
    # A different identity receipt cannot retime these unchanged positive observations.
    assert output.available_at == (old.available_at if identity_only else observed_at)
    actual_ttm = None if output.annual is None else output.annual.amount_usd
    assert actual_ttm == ttm_expected


@pytest.mark.parametrize(
    ("has_cover", "amended_end", "retained_after"),
    [
        (True, date(2025, 12, 31), False),
        (False, date(2025, 12, 31), False),
        (True, date(2024, 12, 31), True),
    ],
)
def test_native_replay_preceding_cash_and_current_balance_are_separate(
    target, originals, has_cover, amended_end, retained_after
):
    store, period, _, cutoff = originals
    cik = period.filing.issuer_cik
    facts = json.loads(period.capture.body)
    gaap = facts["facts"]["us-gaap"]
    operating = gaap["OperatingIncomeLoss"]["units"]["USD"]
    years = [point for point in operating if point["form"] == "10-K"]
    assert len(years) == 2
    gaap["Revenues"]["units"]["USD"].extend(
        {**point, "val": amount} for point, amount in zip(years, (1200, 1000), strict=True)
    )
    for tag, amounts in (
        ("NetCashProvidedByUsedInOperatingActivities", (100, 90)),
        ("PaymentsToAcquirePropertyPlantAndEquipment", (25, 20)),
        ("PaymentsToAcquireProductiveAssets", (40, 35)),
        ("PaymentsForSoftware", (367, 364)),
        ("PaymentsToAcquireEquipmentOnLease", (7493, 5419)),
        ("ShareBasedCompensation", (70, 60)),
        ("FinanceLeasePrincipalPayments", (8, 9)),
        ("PaymentsOfDividendsMinorityInterest", (3, 4)),
        ("PaymentsOfDividendsPreferredStockAndPreferenceStock", (6, 7)),
    ):
        gaap[tag] = {
            "units": {
                "USD": [{**point, "val": val} for point, val in zip(years, amounts, strict=True)]
            }
        }
    gaap["CashAndCashEquivalentsAtCarryingValue"] = {
        "units": {
            "USD": [
                {
                    "accn": period.filing.accession,
                    "form": "10-Q",
                    "end": str(period.report_end),
                    "val": 8,
                },
                {"accn": years[0]["accn"], "form": "10-K", "end": years[0]["end"], "val": 80},
            ]
        }
    }
    # Separate current instant; the older annual aggregate must not replace it.
    gaap["LongTermDebtAndCapitalLeaseObligationsIncludingCurrentMaturities"] = {
        "units": {
            "USD": [
                {
                    "accn": period.filing.accession,
                    "form": "10-Q",
                    "end": str(period.report_end),
                    "val": 421500000,
                },
                {"accn": years[0]["accn"], "form": "10-K", "end": years[0]["end"], "val": 90},
            ]
        }
    }
    gaap["CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents"] = {
        "units": {
            "USD": [
                {
                    "accn": period.filing.accession,
                    "form": "10-Q",
                    "end": str(period.report_end),
                    "val": 10,
                },
                {"accn": years[0]["accn"], "form": "10-K", "end": years[0]["end"], "val": 90},
            ]
        }
    }
    gaap["RestrictedCashAndCashEquivalentsAtCarryingValue"] = {
        "units": {
            "USD": [
                {
                    "accn": period.filing.accession,
                    "form": "10-Q",
                    "end": str(period.report_end),
                    "val": 0,
                },
            ]
        }
    }
    gaap["RedeemableNoncontrollingInterestEquityCarryingAmount"] = {
        "units": {
            "USD": [
                {
                    "accn": period.filing.accession,
                    "form": "10-Q",
                    "end": str(period.report_end),
                    "val": 187080000,
                },
                {
                    "accn": years[0]["accn"],
                    "form": "10-K",
                    "end": years[0]["end"],
                    "val": 125000000,
                },
            ]
        }
    }
    _replace_companyfacts(store, cik, facts, cutoff)
    if not has_cover:
        saved = read_sec_intake_current(store)
        refs = saved.checkpoint.issuers[cik]
        filings = dict(refs.filings)
        filings[period.filing.accession] = filings[period.filing.accession].model_copy(
            update={"cover": None}
        )
        checkpoint = saved.checkpoint.model_copy(
            update={"issuers": {cik: refs.model_copy(update={"filings": filings})}}
        )
        write_sec_intake_current(store, checkpoint, previous=saved)
    before = read_fixed_us_sec_financial(store, target, cutoff=cutoff)
    assert before is not None
    issuer = before.sec.by_issuer[cik]
    assert issuer.periodic_accession == period.filing.accession
    assert issuer.preceding_annual_cash is not None
    cash = next(row for row in issuer.preceding_annual_cash if row.metric == "operating_cash_flow")
    assert (cash.current.amount, cash.prior.amount) == (100, 90)
    assert cash.current.filing.accession == years[0]["accn"] != issuer.periodic_accession
    supplemental = {row.metric: row for row in issuer.preceding_annual_cash}
    for metric, values in (
        ("productive_assets_cash_paid", (40, 35)),
        ("software_cash_paid", (367, 364)),
        ("lease_equipment_acquisition_cash_paid", (7493, 5419)),
        ("finance_lease_principal_paid", (8, 9)),
        ("noncontrolling_dividends_cash_paid", (3, 4)),
        ("preferred_dividends_cash_paid", (6, 7)),
    ):
        row = supplemental[metric]
        assert (row.current.amount, row.prior.amount) == values
        assert row.current.companyfacts_body_sha256 == cash.current.companyfacts_body_sha256
    assert issuer.reported_balance_facts.measurement_date == period.report_end
    assert issuer.reported_balance_facts.facts[0].amount == 8
    assert issuer.reported_balance_facts.facts[1].amount == 187080000
    assert {fact.concept: fact.amount for fact in issuer.reported_balance_facts.facts[2:]} == {
        "us-gaap:LongTermDebtAndCapitalLeaseObligationsIncludingCurrentMaturities": 421500000,
        "us-gaap:CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents": 10,
        "us-gaap:RestrictedCashAndCashEquivalentsAtCarryingValue": 0,
    }
    assert (
        issuer.reported_balance_facts.companyfacts_body_sha256
        == cash.current.companyfacts_body_sha256
    )
    assert bool(before.operands_by_instrument) is has_cover
    if has_cover:
        assert before.operands_by_instrument["us:alpaca:class-c"].annual.amount_usd == 140
        projected = project_us_listing_financials(
            "us:alpaca:class-c",
            ("XNAS", "GOOG"),
            price_session=target.price_session,
            price_ready=True,
            cutoff=cutoff,
            sec=before.sec,
            operands_by_instrument=before.operands_by_instrument,
        )
        assert projected.model is not None
        notes = reported_issuer_cash_notes(projected.model.payload)
        annual = notes["reported_preceding_annual_cash"]
        assert (
            annual["reported_cash_after_productive_assets"][
                "operating_cash_flow_after_productive_assets"
            ]
            == 60
        )
        assert (
            annual["reported_cash_after_productive_assets"]["prior"][
                "operating_cash_flow_after_productive_assets"
            ]
            == 55
        )
        assert annual["reported_cash_after_ppe"]["operating_cash_flow_after_ppe"] == 75
        assert "reported_cash_after_productive_assets" not in notes

    changed_at = cutoff + timedelta(minutes=1)
    _observe_amendment(store, amended_end, received_at=changed_at)
    after = read_fixed_us_sec_financial(store, target, cutoff=changed_at)
    assert after is not None
    current = after.sec.by_issuer[cik]
    assert current.periodic_accession == issuer.periodic_accession
    # A new submissions receipt can change the filing witness, not the raw balance.
    assert current.reported_balance_facts.facts == issuer.reported_balance_facts.facts
    assert current.reported_balance_facts.measurement_date == period.report_end
    assert current.reported_balance_facts.filing.accession == issuer.periodic_accession
    assert (
        current.reported_balance_facts.companyfacts_body_sha256
        == issuer.reported_balance_facts.companyfacts_body_sha256
    )
    assert (current.preceding_annual_cash is not None) is retained_after


@pytest.mark.parametrize("identity_only", [False, True], ids=["finance", "identity"])
def test_standalone_original_annual_is_replaced_by_a_typed_unavailable_year(
    target, originals, identity_only
):
    store, quarter, _, cutoff = originals
    saved = read_sec_intake_current(store)
    refs = saved.checkpoint.issuers[sec._CIK]
    annual = refs.model_copy(
        update={
            "filings": {
                key: row for key, row in refs.filings.items() if key != quarter.filing.accession
            },
        }
    )
    checkpoint = saved.checkpoint.model_copy(update={"issuers": {sec._CIK: annual}})
    write_sec_intake_current(store, checkpoint, previous=saved)
    before = read_fixed_us_sec_financial(store, target, cutoff=cutoff)
    assert before is not None
    assert isinstance(before.sec.by_issuer[sec._CIK].periodic, tuple)

    observed_at = cutoff + timedelta(minutes=1)
    _observe_amendment(
        store, date(2025, 12, 31), received_at=observed_at, identity_only=identity_only
    )
    if identity_only:
        early = read_fixed_us_sec_financial(store, target, cutoff=cutoff)
        assert early is not None
        prior = before.sec.by_issuer[sec._CIK]
        early_issuer = early.sec.by_issuer[sec._CIK]
        assert early_issuer.periodic_accession == prior.periodic_accession
        assert early_issuer.periodic_period_end == prior.periodic_period_end
        assert early_issuer.periodic == prior.periodic
        assert early.operands_by_instrument == before.operands_by_instrument
    after = read_fixed_us_sec_financial(store, target, cutoff=observed_at)
    assert after is not None  # A deliberate unavailable year must replace the saved original.
    issuer = after.sec.by_issuer[sec._CIK]
    assert issuer.periodic == "annual_amendment_unresolved"
    assert issuer.periodic_accession is None
    assert not after.operands_by_instrument


@pytest.fixture
def two_issuers(target, originals):
    store, _, _, cutoff = originals
    prior = read_sec_intake_current(store)
    old = prior.checkpoint.identity
    other = sec._OTHER
    listing = sec._master(listings=(*sec._STANDARD_LISTINGS, ("XNAS", "OTHER", "us:alpaca:other")))
    target = USSecDailyTarget(listing, target.price_close_at)
    directory = sec._directory(
        [*sec._ALPHABET, [int(other), "Other Inc.", "OTHER", "Nasdaq"]],
        at=old.directory.received_at + timedelta(minutes=1),
    )
    directory_ref = old.directory.model_copy(
        update={
            "url": SEC_TICKER_EXCHANGE_URL,
            "body_sha256": directory.body_sha256,
            "received_at": directory.received_at,
            "attempt_id": directory.attempt_id,
            "size": len(directory.body),
        }
    )
    write_sec_original(store, directory_ref, directory.body)
    other_identity = _save_sec_original(
        store,
        sec._submissions(
            "OTHER", cik=other, venue="Nasdaq", at=directory.received_at + timedelta(seconds=1)
        ),
    )
    proof = SecCurrentIdentity(
        listing_session=listing.slice.session,
        listing_sha256=target.listing_sha256,
        directory=directory_ref,
        submissions={**old.submissions, other: other_identity},
    )
    checkpoint = prior.checkpoint.with_observed_identity(proof, as_of=target.price_close_at)
    # The second issuer has a valid pre-close identity but its periodic inputs cannot be reopened.
    existing = prior.checkpoint.issuers[sec._CIK]
    stale = existing.model_copy(update={"submissions": other_identity})
    checkpoint = checkpoint.model_copy(update={"issuers": {sec._CIK: existing, other: stale}})
    write_sec_intake_current(store, checkpoint, previous=prior)

    return target, store, cutoff, other_identity


def test_identity_receipts_are_consumed_before_fetching_another_serial_issuer(
    two_issuers, monkeypatch
):
    target, store, cutoff, _ = two_issuers
    reads = []
    observed = []
    restore, industry = reader.read_saved_sec_json, reader.observe_sec_issuer_industry

    def read(originals, ref, query):
        if query.endpoint == "submissions" and query.cik not in reads:
            reads.append(query.cik)
            if len(reads) == 2:
                assert reads[0] in observed, "do not accumulate the full identity corpus"
        return restore(originals, ref, query)

    def observe(receipt, **kwargs):
        observed.append(receipt.request.cik)
        return industry(receipt, **kwargs)

    monkeypatch.setattr(reader, "read_saved_sec_json", read)
    monkeypatch.setattr(reader, "observe_sec_issuer_industry", observe)
    outcome = read_fixed_us_sec_financial(store, target, cutoff=cutoff)
    assert reads == sorted([sec._CIK, sec._OTHER])
    assert tuple(outcome.sec.by_instrument) == tuple(
        row.instrument_id for row in target.listing.slice.rows
    )
    assert outcome.operands_by_instrument["us:alpaca:class-c"].equity.amount_usd == 80


@pytest.mark.parametrize("failure", ["missing_identity", "unavailable_period", "stop"])
def test_missing_original_of_one_issuer_does_not_hide_independent_verified_periods(
    two_issuers, monkeypatch, failure
):
    target, store, cutoff, other_identity = two_issuers
    other = sec._OTHER
    get_verified = store.get_verified_object

    def lost(key, **kwargs):
        if key.endswith(other_identity.body_sha256):
            if failure == "stop":
                raise R2OperationStopped("fixture exact explicit stop")
            if failure == "missing_identity":
                return None
        return get_verified(key, **kwargs)

    monkeypatch.setattr(store, "get_verified_object", lost)
    if failure == "stop":
        with pytest.raises(R2OperationStopped):
            read_fixed_us_sec_financial(store, target, cutoff=cutoff)
        return
    result = read_fixed_us_sec_financial(store, target, cutoff=cutoff)
    assert result is not None
    assert (reader.incomplete_sec_replay_base(result.reference) is not None) == (
        failure == "missing_identity"
    )
    assert result.sec.by_issuer[sec._CIK].periodic_period_end == date(2026, 9, 30)
    if failure == "unavailable_period":
        assert "us:alpaca:other" in result.sec.by_instrument
        assert result.sec.by_issuer[other].periodic == "periodic_source_missing"
        assert "us:alpaca:other" not in result.operands_by_instrument
    else:
        assert result.sec.unbound == {"us:alpaca:other": "submissions_missing"}
    assert result.operands_by_instrument["us:alpaca:class-c"].annual is not None


def test_after_close_current_issuer_originals_are_usable_without_a_matching_old_roster(
    target, originals
):
    store, period, _, cutoff = originals
    saved = read_sec_intake_current(store)
    checkpoint = saved.checkpoint
    old = checkpoint.identity
    assert old is not None
    received = target.price_close_at + timedelta(minutes=1)
    current_listing = sec._master(
        seen=received,
        received=received,
        listings=(
            ("XNAS", "GOOG", "us:alpaca:refreshed-class-c"),
            ("XNAS", "GOOGL", "us:alpaca:refreshed-class-a"),
        ),
    )
    current = USSecDailyTarget(current_listing, target.price_close_at)
    directory_at = received + timedelta(seconds=1)
    submissions_at = directory_at + timedelta(seconds=1)
    directory = _save_sec_original(store, sec._directory(at=directory_at))
    submitted = _save_sec_original(store, sec._submissions("GOOG", "GOOGL", at=submissions_at))
    proof = SecCurrentIdentity(
        listing_session=old.listing_session,
        listing_sha256=old.listing_sha256,
        directory=directory,
        submissions={sec._CIK: submitted},
    )
    assert proof.listing_sha256 != current.listing_sha256
    write_sec_intake_current(
        store, checkpoint.model_copy(update={"identity": proof}), previous=saved
    )

    result = read_fixed_us_sec_financial(store, current, cutoff=cutoff)
    assert result is not None
    assert result.sec.price_close_at == target.price_close_at
    assert result.sec.directory_received_at == directory_at > target.price_close_at
    assert result.sec.listing_sha256 == current.listing_sha256
    security = result.sec.by_instrument["us:alpaca:refreshed-class-c"]
    assert security.issuer_cik == sec._CIK
    assert security.reported_ticker.received_at == submissions_at
    assert result.sec.by_issuer[sec._CIK].periodic_period_end == period.report_end
    assert result.operands_by_instrument["us:alpaca:refreshed-class-c"].equity.amount_usd == 80

    assert (
        read_fixed_us_sec_financial(store, current, cutoff=directory_at)
        is None  # The SEC submission itself is still in the future, not just its filing cover.
    )
    assert read_fixed_us_sec_financial(store, current, cutoff=cutoff) == result


@pytest.mark.parametrize(("form", "older_end"), [("10-Q", "2026-06-30"), ("10-K", "2024-12-31")])
def test_unused_historical_index_does_not_block_current_financials(
    target, originals, monkeypatch, form, older_end
):
    store, period, _, cutoff = originals
    saved = read_sec_intake_current(store)
    cik = period.filing.issuer_cik
    refs = saved.checkpoint.issuers[cik]
    query = SecEdgarQuery("submissions", cik)
    recent = read_saved_sec_json(store, refs.submissions, query)
    native = json.loads(recent.body)
    accession = f"{cik}-25-000003"
    for key, value in {
        "accessionNumber": accession,
        "form": form,
        "acceptanceDateTime": f"{older_end}T20:15:00Z",
        "reportDate": older_end,
        "primaryDocument": "older.htm",
    }.items():
        native["filings"]["recent"][key].append(value)
    new_ref = _save_sec_original(
        store, replace(recent, body=json.dumps(native).encode(), attempt_id=UUID(int=444))
    )
    current = refs.filings[period.filing.accession].index
    original = (
        reader._body(store, current)
        .replace(period.filing.accession.encode(), accession.encode())
        .replace(str(period.report_end).encode(), older_end.encode())
    )
    older = SecRawReceipt(
        url=sec_filing_index_url(cik, accession),
        received_at=current.received_at,
        status_code=200,
        size=len(original),
        body_sha256=sha256(original).hexdigest(),
        headers=current.headers,
    )
    write_sec_original(store, older, original)
    filings = {**refs.filings, accession: SecFilingReceipts(index=older)}
    revised = refs.model_copy(update={"submissions": new_ref, "filings": filings})
    write_sec_intake_current(
        store, saved.checkpoint.model_copy(update={"issuers": {cik: revised}}), previous=saved
    )
    native_get = store.get_verified_object
    opened = []

    def get(key, **kwargs):
        opened.append(key)
        return native_get(key, **kwargs)

    monkeypatch.setattr(store, "get_verified_object", get)
    result = read_fixed_us_sec_financial(store, target, cutoff=cutoff)
    assert result.sec.by_issuer[cik].periodic_accession == period.filing.accession
    stock = result.operands_by_instrument["us:alpaca:class-c"]
    assert stock.equity.amount_usd == 80
    assert stock.annual.amount_usd == 140
    assert not any(key.endswith(older.body_sha256) for key in opened)


@pytest.mark.parametrize(
    "arrival", ["missing", "late", "ambiguous_missing", "ready", "identity_missing"]
)
def test_newer_regular_quarter_without_public_index_does_not_reissue_older_growth(
    target, originals, arrival
):
    # Synthetic source receipts for two complete regular quarters, same issuer.
    # With the September index withheld, June's growth is no longer current.
    store, period, front_page, cutoff = originals
    saved = read_sec_intake_current(store)
    cik = period.filing.issuer_cik
    newer = period.filing.accession
    older = f"{cik}-26-000009"
    refs = saved.checkpoint.issuers[cik]
    recent = read_saved_sec_json(store, refs.submissions, SecEdgarQuery("submissions", cik))
    native = json.loads(recent.body)
    native["sic"] = "7370"
    for key, val in {
        "accessionNumber": older,
        "form": "10-Q",
        "acceptanceDateTime": "2026-07-30T20:10:00Z",
        "reportDate": "2026-06-30",
        "primaryDocument": "older-10q.htm",
    }.items():
        native["filings"]["recent"][key].append(val)
    if arrival == "ambiguous_missing":
        fields = native["filings"]["recent"]
        # A second later period at the same acceptance time cannot make June current.
        newest = fields["accessionNumber"].index(newer)
        for key, column in fields.items():
            column.append(f"{cik}-26-000019" if key == "accessionNumber" else column[newest])
    submission = _save_sec_original(
        store, replace(recent, body=json.dumps(native).encode(), attempt_id=UUID(int=940))
    )
    identity = saved.checkpoint.identity
    assert identity is not None
    identity = identity.model_copy(
        update={"submissions": {**identity.submissions, cik: submission}}
    )
    facts = json.loads(period.capture.body)
    gaap = facts["facts"]["us-gaap"]
    revenues = gaap["Revenues"]["units"]["USD"]
    operating = gaap["OperatingIncomeLoss"]["units"]["USD"]
    revenues[0]["val"] = 90
    operating[0]["val"] = -5
    operating[2]["val"] = 55
    for rows, amounts in ((revenues, (120, 100, 220, 200)), (operating, (30, 20, 60, 50))):
        rows.extend(
            {
                "accn": older,
                "form": "10-Q",
                "start": start,
                "end": end,
                "val": amount,
            }
            for (start, end), amount in zip(
                (
                    ("2026-04-01", "2026-06-30"),
                    ("2025-04-01", "2025-06-30"),
                    ("2026-01-01", "2026-06-30"),
                    ("2025-01-01", "2025-06-30"),
                ),
                amounts,
                strict=True,
            )
        )
    revenues.extend(
        {**row, "val": amount} for row, amount in zip(operating[2:4], (310, 300), strict=True)
    )
    annual_rows = [row for row in operating if row["form"] == "10-K"]
    for tag, amounts in (
        ("NetCashProvidedByUsedInOperatingActivities", (44, 40)),
        ("PaymentsToAcquirePropertyPlantAndEquipment", (12, 11)),
    ):
        gaap[tag] = {
            "units": {
                "USD": [
                    {**row, "val": amount} for row, amount in zip(annual_rows, amounts, strict=True)
                ]
            }
        }
    gaap["StockholdersEquity"]["units"]["USD"].append(
        {"end": "2026-06-30", "accn": older, "form": "10-Q", "val": 80}
    )
    current_facts = read_saved_sec_json(
        store, refs.companyfacts, SecEdgarQuery("companyfacts", cik)
    )
    companyfacts = _save_sec_original(
        store, replace(current_facts, body=json.dumps(facts).encode(), attempt_id=UUID(int=941))
    )
    new_index = refs.filings[newer].index
    assert new_index is not None
    old_body = (
        reader._body(store, new_index)
        .replace(newer.encode(), older.encode())
        .replace(str(period.report_end).encode(), b"2026-06-30")
    )
    old_index = new_index.model_copy(
        update={
            "url": sec_filing_index_url(cik, older),
            "body_sha256": sha256(old_body).hexdigest(),
            "size": len(old_body),
        }
    )
    write_sec_original(store, old_index, old_body)
    old_cover = front_page.model_copy(
        update={"url": old_index.url.rsplit("/", 1)[0] + "/older-10q.htm"}
    )
    cover_body = reader._body(store, front_page)
    write_sec_original(store, old_cover, cover_body)
    new_filing = refs.filings[newer]
    if arrival in {"missing", "ambiguous_missing", "identity_missing"}:
        new_filing = new_filing.model_copy(update={"index": None})
    elif arrival == "late":
        new_index = new_index.model_copy(update={"received_at": cutoff + timedelta(seconds=1)})
        new_filing = new_filing.model_copy(update={"index": new_index})
    filings = {
        **refs.filings,
        older: SecFilingReceipts(index=old_index, cover=old_cover),
        newer: new_filing,
    }
    financial_submission = submission
    if arrival == "identity_missing":
        # Only the different identity receipt knows the newer quarter. Finance
        # still carries the old quarter and annual comparison with usable indices.
        fields = native["filings"]["recent"]
        position = fields["accessionNumber"].index(newer)
        old_financial = {
            **native,
            "filings": {
                **native["filings"],
                "recent": {
                    key: [value for i, value in enumerate(column) if i != position]
                    for key, column in fields.items()
                },
            },
        }
        financial_submission = _save_sec_original(
            store,
            replace(recent, body=json.dumps(old_financial).encode(), attempt_id=UUID(int=942)),
        )
    amended = refs.model_copy(
        update={
            "submissions": financial_submission,
            "companyfacts": companyfacts,
            "filings": filings,
        }
    )
    write_sec_intake_current(
        store,
        saved.checkpoint.model_copy(update={"identity": identity, "issuers": {cik: amended}}),
        previous=saved,
    )

    result = read_fixed_us_sec_financial(store, target, cutoff=cutoff)
    assert result is not None
    observation = result.sec.by_issuer[cik]

    def check_historic_annual_cash(issuer):
        assert issuer.preceding_annual_cash is not None
        history = {row.metric: row for row in issuer.preceding_annual_cash}
        for metric, amounts in (
            ("operating_cash_flow", (44, 40)),
            ("ppe_cash_paid", (12, 11)),
        ):
            annual = history[metric]
            assert (annual.current.amount, annual.prior.amount) == amounts
            assert annual.current.companyfacts_body_sha256 == companyfacts.body_sha256
            assert annual.current.filing.accession != newer
            assert annual.current.filing.accession != older

    # A missing index changes current-period availability, not retained bytes.
    assert sha256(reader._body(store, companyfacts)).hexdigest() == companyfacts.body_sha256
    instrument = "us:alpaca:class-c"
    projection = project_us_listing_financials(
        instrument,
        ("XNAS", "GOOG"),
        price_session=target.price_session,
        price_ready=True,
        cutoff=cutoff,
        sec=result.sec,
        operands_by_instrument=result.operands_by_instrument,
    )
    if arrival == "ready":
        assert observation.periodic_accession == newer
        assert projection.discovery.growth.state == "not_selected"
        assert result.operands_by_instrument[instrument].common_stock is True
        check_historic_annual_cash(observation)
    else:
        assert observation.periodic == "periodic_source_missing"
        assert observation.periodic_accession is None
        assert instrument not in result.operands_by_instrument
        assert projection.discovery.growth.state == "input_unresolved"
        assert "periodic_source_missing" in projection.discovery.growth.missing
    assert not projection.discovery.admits_research

    # Exactly the same saved future index becomes available at its receipt,
    # not earlier. Normal September columns, not June, then determine selection.
    if arrival == "late":
        after = read_fixed_us_sec_financial(store, target, cutoff=new_index.received_at)
        assert after is not None
        assert after.sec.by_issuer[cik].periodic_accession == newer
        check_historic_annual_cash(after.sec.by_issuer[cik])
        outcome = project_us_listing_financials(
            instrument,
            ("XNAS", "GOOG"),
            price_session=target.price_session,
            price_ready=True,
            cutoff=new_index.received_at,
            sec=after.sec,
            operands_by_instrument=after.operands_by_instrument,
        )
        assert outcome.discovery.growth.state == "not_selected"


@pytest.mark.parametrize(
    ("form", "older_end"), [("10-Q", date(2026, 6, 30)), ("10-K", date(2024, 12, 31))]
)
def test_older_late_regular_submission_without_index_keeps_the_current_quarter(
    target, originals, form, older_end
):
    store, period, _, cutoff = originals
    before = read_fixed_us_sec_financial(store, target, cutoff=cutoff)
    assert before is not None
    observed_at = cutoff + timedelta(minutes=1)
    _observe_amendment(store, older_end, received_at=observed_at, form=form, document="older.htm")
    after = read_fixed_us_sec_financial(store, target, cutoff=observed_at)
    assert after is not None
    assert after.sec.by_issuer[sec._CIK].periodic_accession == period.filing.accession
    old = before.operands_by_instrument["us:alpaca:class-c"]
    new = after.operands_by_instrument["us:alpaca:class-c"]
    assert new == replace(old, reference=new.reference, available_at=observed_at)


@pytest.mark.parametrize("identity_only", [False, True], ids=["finance", "identity"])
def test_newer_regular_annual_without_index_does_not_reissue_current_quarter(
    target, originals, identity_only
):
    store, period, _, cutoff = originals
    before = read_fixed_us_sec_financial(store, target, cutoff=cutoff)
    assert before is not None
    assert before.sec.by_issuer[sec._CIK].periodic_accession == period.filing.accession
    observed_at = datetime(2027, 2, 1, 21, tzinfo=UTC)
    _observe_amendment(
        store,
        date(2026, 12, 31),
        received_at=observed_at,
        form="10-K",
        document="newer-10k.htm",
        identity_only=identity_only,
    )
    # The later Submissions was not available at the earlier fixed cutoff.
    early = read_fixed_us_sec_financial(store, target, cutoff=cutoff)
    if identity_only:
        assert early is not None
        assert early.sec.by_issuer[sec._CIK].periodic_accession == period.filing.accession
    else:
        assert early is None
    after = read_fixed_us_sec_financial(store, target, cutoff=observed_at)
    assert after is not None
    issuer = after.sec.by_issuer[sec._CIK]
    assert issuer.periodic == "periodic_source_missing"
    assert issuer.periodic_accession is None
    assert not after.operands_by_instrument


@pytest.mark.parametrize("required", ["quarter", "baseline"])
def test_unavailable_required_index_never_falls_back(target, originals, monkeypatch, required):
    store, period, _, cutoff = originals
    saved = read_sec_intake_current(store)
    refs = saved.checkpoint.issuers[period.filing.issuer_cik]
    bad = next(
        row.index
        for accn, row in refs.filings.items()
        if (accn == period.filing.accession) == (required == "quarter")
    )
    native_get = store.get_verified_object

    def get(key, **kwargs):
        if key.endswith(bad.body_sha256):
            raise OSError("selected index is unavailable")
        return native_get(key, **kwargs)

    monkeypatch.setattr(store, "get_verified_object", get)
    assert read_fixed_us_sec_financial(store, target, cutoff=cutoff) is None


@pytest.mark.parametrize("bare_collision", [False, True])
def test_native_replay_classifies_compact_nyse_ordinary_titles_from_the_fixed_roster(
    target, originals, monkeypatch, bare_collision
):
    # Synthetic issuer/receipts, with the actual BF cover title and symbol shapes.
    store, period, original_cover, cutoff = originals
    saved = read_sec_intake_current(store)
    cik = period.filing.issuer_cik
    refs = saved.checkpoint.issuers[cik]
    recent = read_saved_sec_json(store, refs.submissions, SecEdgarQuery("submissions", cik))
    native = json.loads(recent.body)
    native["tickers"].extend(("BF-A", "BF-B"))
    native["exchanges"].append("NYSE")
    recent_ref = _save_sec_original(store, replace(recent, body=json.dumps(native).encode()))
    directory = sec._directory(
        [
            *sec._ALPHABET,
            [int(cik), "Fixture Inc.", "BF-A", "NYSE"],
            [int(cik), "Fixture Inc.", "BF-B", "NYSE"],
        ]
    )
    directory_ref = _save_sec_original(store, directory)
    listings = (
        *sec._STANDARD_LISTINGS,
        ("XNYS", "BF.A", "us:alpaca:bf-a"),
        ("XNYS", "BF.B", "us:alpaca:bf-b"),
    )
    if bare_collision:
        # Even without an issuer match, a separate current listing vetoes the fallback.
        listings = (*listings, ("XNYS", "BFA", "us:alpaca:bare"))
    target = replace(target, listing=sec._master(listings=listings))
    rows = (
        cover._row("Common Stock", symbol="GOOG", venue="Nasdaq")
        + cover._row(cover._BFA_TITLE, "BFA", "NYSE", "c-2")
        + cover._row(cover._BFB_TITLE, "BFB", "NYSE", "c-3")
        + cover._row("2.600% Notes due 2028", "BF28", "NYSE", "c-4")
    )
    raw = cover._capture(
        rows,
        contexts="".join(cover._context(ref=ref, cik=cik) for ref in ("a", "c-2", "c-3", "c-4")),
    ).body
    source_cover = original_cover.model_copy(
        update={"body_sha256": sha256(raw).hexdigest(), "size": len(raw)}
    )
    write_sec_original(store, source_cover, raw)
    filing = refs.filings[period.filing.accession].model_copy(update={"cover": source_cover})
    identity = saved.checkpoint.identity.model_copy(
        update={
            "listing_sha256": target.listing_sha256,
            "directory": directory_ref,
            "submissions": {cik: recent_ref},
        }
    )
    native_refs = refs.model_copy(
        update={
            "submissions": recent_ref,
            "filings": refs.filings | {period.filing.accession: filing},
        }
    )
    write_sec_intake_current(
        store,
        saved.checkpoint.model_copy(update={"identity": identity, "issuers": {cik: native_refs}}),
        previous=saved,
    )
    with monkeypatch.context() as old_recipe:
        old_recipe.setattr(reader, "_NATIVE_REPLAY_SUFFIX", ":recipe:native-fiscal-v47")
        old_recipe.setattr(
            sec_filing_cover.SecFilingCoverReader,
            "_compact_match",
            lambda *_: "no_matching_context",
        )
        before = read_fixed_us_sec_financial(store, target, cutoff=cutoff)
    assert before is not None
    assert set(before.operands_by_instrument) == {"us:alpaca:class-c"}

    after = read_fixed_us_sec_financial(store, target, cutoff=cutoff)
    assert after is not None
    bundle = before.reference.partition(":recipe:")[0]
    assert after.reference == bundle + ":recipe:native-fiscal-v63"
    assert after.sec == before.sec
    expected = {"us:alpaca:class-c", "us:alpaca:bf-b"}
    if not bare_collision:
        expected.add("us:alpaca:bf-a")
    assert set(after.operands_by_instrument) == expected
    for instrument in expected:
        stock = after.operands_by_instrument[instrument]
        assert stock.common_stock is True
        assert stock.equity.amount_usd == 80
        assert stock.annual.amount_usd == 140
        assert stock.capitalization is None
        assert stock.listing_cover_witness is None
        model = project_us_listing_financials(
            instrument,
            after.sec.by_instrument[instrument].listing_key,
            price_session=target.price_session,
            price_ready=False,
            cutoff=cutoff,
            sec=after.sec,
            operands_by_instrument=after.operands_by_instrument,
        ).model
        assert model.payload["operands"]["capitalization"] is None
    assert read_fixed_us_sec_financial(store, target, cutoff=cutoff) == after


def _family_replay_fixture(
    store, target, period, original_cover, cutoff, case, mic, generic, precise
):
    """Extend the held synthetic issuer to include a separate family-nominated security."""
    saved = read_sec_intake_current(store)
    cik = period.filing.issuer_cik
    refs = saved.checkpoint.issuers[cik]
    recent = read_saved_sec_json(store, refs.submissions, SecEdgarQuery("submissions", cik))
    native = json.loads(recent.body)
    native["tickers"].append("FAMX")
    native["exchanges"].append(generic)
    recent_ref = _save_sec_original(store, replace(recent, body=json.dumps(native).encode()))
    directory = sec._directory([*sec._ALPHABET, [int(cik), "Fixture Inc.", "FAMX", generic]])
    directory_ref = _save_sec_original(store, directory)
    target = replace(
        target,
        listing=sec._master(listings=(*sec._STANDARD_LISTINGS, (mic, "FAMX", "hint"))),
    )
    original_cover_rows = cover._row("Common Stock", symbol="GOOG", venue="Nasdaq")
    title, exchange = {
        "valid": ("Common Stock, $2.50 par value", precise),
        "wrong_venue": ("Common Stock", generic),
        "sibling_venue": ("Common Stock", "NYSE Arca" if mic == "XASE" else "Cboe EDGX"),
        "noncommon": ("Preferred Stock", precise),
        "unknown_class": ("Capital Stock", precise),
        "ambiguous": ("Common Stock", precise),
        "wrong_symbol": ("Common Stock", precise),
        "future": ("Common Stock", precise),
        "missing_cover": ("Common Stock", precise),
    }[case]
    rows = original_cover_rows + cover._row(
        title, symbol="OTHER" if case == "wrong_symbol" else "FAMX", venue=exchange, ref="family"
    )
    contexts = cover._context(cik=cik) + cover._context(ref="family", cik=cik)
    if case == "ambiguous":
        rows += cover._row(title, symbol="FAMX", venue=exchange, ref="other")
        contexts += cover._context(ref="other", cik=cik)
    raw = cover._capture(rows, contexts=contexts).body
    source_cover = original_cover.model_copy(
        update={
            "body_sha256": sha256(raw).hexdigest(),
            "size": len(raw),
            "received_at": cutoff + timedelta(seconds=1)
            if case == "future"
            else original_cover.received_at,
        }
    )
    write_sec_original(store, source_cover, raw)
    filing = refs.filings[period.filing.accession].model_copy(
        update={
            "cover": None if case == "missing_cover" else source_cover,
        }
    )
    identity = saved.checkpoint.identity.model_copy(
        update={
            "listing_sha256": target.listing_sha256,
            "directory": directory_ref,
            "submissions": {cik: recent_ref},
        }
    )
    native_refs = refs.model_copy(
        update={
            "submissions": recent_ref,
            "filings": refs.filings | {period.filing.accession: filing},
        }
    )
    write_sec_intake_current(
        store,
        saved.checkpoint.model_copy(update={"identity": identity, "issuers": {cik: native_refs}}),
        previous=saved,
    )
    return target, source_cover


@pytest.mark.parametrize(
    "case",
    [
        "valid",
        "wrong_venue",
        "sibling_venue",
        "noncommon",
        "unknown_class",
        "ambiguous",
        "wrong_symbol",
        "future",
        "missing_cover",
    ],
)
@pytest.mark.parametrize(
    ("mic", "generic", "precise", "basis"),
    [
        ("XASE", "NYSE", "NYSE American", "american_family"),
        ("BATS", "CBOE", "CboeBZX", "bats_family"),
    ],
)
def test_family_hint_only_attaches_after_same_filing_visible_common_cover(
    target, originals, case, mic, generic, precise, basis
):
    store, period, original_cover, cutoff = originals
    exact = read_fixed_us_sec_financial(store, target, cutoff=cutoff)
    target, cover_ref = _family_replay_fixture(
        store, target, period, original_cover, cutoff, case, mic, generic, precise
    )
    result = read_fixed_us_sec_financial(store, target, cutoff=cutoff)
    assert exact is not None
    assert result is not None
    assert result.reference.endswith(":recipe:native-fiscal-v63")
    # The existing direct exact associations survive even if their cover is not usable.
    assert set(exact.sec.by_instrument) <= set(result.sec.by_instrument)
    if case == "valid":
        assert result.sec.by_instrument["hint"].listing_key == (mic, "FAMX")
        assert result.sec.by_instrument["hint"].directory_match_basis == basis
        assert result.sec.by_issuer[sec._CIK].symbols == ("FAMX", "GOOG", "GOOGL")
        assert "hint" not in result.sec.unbound
        stock = result.operands_by_instrument["hint"]
        witness = stock.listing_cover_witness
        assert stock.common_stock is True
        assert stock.equity.amount_usd == 80
        assert stock.annual.amount_usd == 140
        assert stock.capitalization is None
        assert witness.symbol == "FAMX"
        assert witness.primary_mic == mic
        assert witness.issuer_cik == sec._CIK
        assert witness.accession == period.filing.accession
        assert witness.security_title == "Common Stock, $2.50 par value"
        assert witness.body_sha256 == cover_ref.body_sha256
        assert witness.received_at == cover_ref.received_at
        adapter = TypeAdapter(type(result))
        serialized = adapter.dump_json(result)
        assert adapter.validate_json(serialized, strict=True) == result
        # A family association must not decode with the actual witness omitted or null.
        for missing in ("omitted_witness", "null_witness", "omitted_operand"):
            malformed = json.loads(serialized)
            if missing == "omitted_witness":
                del malformed["operands_by_instrument"]["hint"]["listing_cover_witness"]
            elif missing == "null_witness":
                malformed["operands_by_instrument"]["hint"]["listing_cover_witness"] = None
            else:
                del malformed["operands_by_instrument"]["hint"]
            with pytest.raises(ValueError, match="exact admitted filing cover"):
                adapter.validate_json(json.dumps(malformed), strict=True)
        model = project_us_listing_financials(
            "hint",
            (mic, "FAMX"),
            price_session=target.price_session,
            price_ready=False,
            cutoff=cutoff,
            sec=result.sec,
            operands_by_instrument=result.operands_by_instrument,
        ).model
        assert (
            model.payload["operands"]["listing_cover_witness"]["body_sha256"]
            == cover_ref.body_sha256
        )
        assert model.payload["directory_match_basis"] == basis
        with pytest.raises(ValueError, match="exact admitted filing cover"):
            replace(
                result,
                operands_by_instrument={
                    **result.operands_by_instrument,
                    "hint": replace(
                        stock, listing_cover_witness=replace(witness, primary_mic="XNYS")
                    ),
                },
            )
        for bad_accession in (None, "0000000000-26-000001"):
            malformed = json.loads(serialized)
            malformed["sec"]["by_issuer"][sec._CIK]["periodic_accession"] = bad_accession
            with pytest.raises(ValueError, match="exact admitted filing cover"):
                adapter.validate_json(json.dumps(malformed), strict=True)
        for wrong_basis in (
            "exact_directory",
            "bats_family" if mic == "XASE" else "american_family",
        ):
            malformed = json.loads(serialized)
            malformed["sec"]["by_instrument"]["hint"]["directory_match_basis"] = wrong_basis
            with pytest.raises(ValueError, match="exact admitted filing cover"):
                adapter.validate_json(json.dumps(malformed), strict=True)
    else:
        assert "hint" not in result.sec.by_instrument
        assert "hint" not in result.operands_by_instrument
        assert result.sec.unbound["hint"] == "precise_cover_unverified"
        assert result.sec.by_issuer[sec._CIK].symbols == exact.sec.by_issuer[sec._CIK].symbols
    if case not in {"future", "missing_cover"}:
        direct = result.operands_by_instrument["us:alpaca:class-c"]
        assert direct.listing_cover_witness is None
        assert (
            replace(direct, reference=exact.reference)
            == exact.operands_by_instrument["us:alpaca:class-c"]
        )


def test_shared_issuer_companyfacts_decode_once_per_exact_reopen(target, originals, monkeypatch):
    store, period, _, cutoff = originals
    original = period.capture.body.decode("utf-8")
    expected = read_fixed_us_sec_financial(store, target, cutoff=cutoff)
    assert expected is not None
    assert expected.sec.by_issuer[sec._CIK].symbols == ("GOOG", "GOOGL")
    assert set(expected.sec.by_instrument) == {"us:alpaca:class-a", "us:alpaca:class-c"}
    assert set(expected.operands_by_instrument) == {"us:alpaca:class-c"}
    loads = json.loads
    decodes = []

    def measured(body, *args, **kwargs):
        if body == original or body == period.capture.body:
            decodes.append(body)
        return loads(body, *args, **kwargs)

    monkeypatch.setattr(json, "loads", measured)
    assert read_fixed_us_sec_financial(store, target, cutoff=cutoff) == expected
    assert len(decodes) == 1
    # A later invocation re-verifies the exact body, not a cross-issuer or process cache.
    assert read_fixed_us_sec_financial(store, target, cutoff=cutoff) == expected
    assert len(decodes) == 2


@pytest.mark.parametrize("annual_columns", [(date(2024, 2, 1), None)])
def test_balance_only_noncommon_proof_does_not_promote_unusable_ordinary_family_hint(
    target, originals
):
    store, quarter, front_page, cutoff = originals
    target, _ = _family_replay_fixture(
        store, target, quarter, front_page, cutoff, "valid", "XASE", "NYSE", "NYSE American"
    )
    saved = read_sec_intake_current(store)
    cik = quarter.filing.issuer_cik
    refs = saved.checkpoint.issuers[cik]
    (accession,) = refs.filings.keys() - {quarter.filing.accession}
    original = refs.filings[accession]
    assert original.index is not None
    rows = cover._row("Preferred Stock", symbol="GOOG", venue="Nasdaq")
    rows += cover._row("Common Stock", symbol="FAMX", venue="NYSE American", ref="family")
    contexts = cover._context(cik=cik) + cover._context(ref="family", cik=cik)
    raw = cover._capture(rows, contexts=contexts).body
    annual_cover = front_page.model_copy(
        update={
            "url": original.index.url.rsplit("/", 1)[0] + "/example-10k.htm",
            "body_sha256": sha256(raw).hexdigest(),
            "size": len(raw),
        }
    )
    write_sec_original(store, annual_cover, raw)
    annual_only = refs.model_copy(
        update={"filings": {accession: original.model_copy(update={"cover": annual_cover})}}
    )
    write_sec_intake_current(
        store, saved.checkpoint.model_copy(update={"issuers": {cik: annual_only}}), previous=saved
    )

    before = read_fixed_us_sec_financial(
        store, target, cutoff=annual_cover.received_at - timedelta(microseconds=1)
    )
    assert before is None
    result = read_fixed_us_sec_financial(store, target, cutoff=cutoff)
    assert result is not None
    assert result.sec.by_issuer[cik].periodic_accession == accession
    assert result.sec.by_issuer[cik].periodic == ()
    assert result.sec.by_issuer[cik].symbols == ("GOOG", "GOOGL")
    assert set(result.sec.by_instrument) == {"us:alpaca:class-c", "us:alpaca:class-a"}
    assert result.sec.unbound["hint"] == "precise_cover_unverified"
    assert set(result.operands_by_instrument) == {"us:alpaca:class-c"}
    known = result.operands_by_instrument["us:alpaca:class-c"]
    assert known.common_stock is False
    assert (
        known.equity is known.annual is known.capitalization is known.listing_cover_witness is None
    )


def _prior_primary_cash_fixture(store, period, received_at, *, recovery):
    facts = json.loads(period.capture.body)
    gaap = facts["facts"]["us-gaap"]
    operating = gaap["OperatingIncomeLoss"]["units"]["USD"]
    current_sales, prior_sales = (160, 155) if recovery else (240, 155)
    for tag, amounts in (
        ("Revenues", (current_sales, prior_sales, 600, 470, 800, 700)),
        ("CostOfRevenue", (current_sales - 50, prior_sales - 40)),
        ("GrossProfit", (50, 40)),
        ("NetCashProvidedByUsedInOperatingActivities", (150, 110, 220, 200)),
        ("PaymentsToAcquirePropertyPlantAndEquipment", (50, 40, 80, 75)),
    ):
        columns = (
            operating[2:]
            if tag
            in (
                "NetCashProvidedByUsedInOperatingActivities",
                "PaymentsToAcquirePropertyPlantAndEquipment",
            )
            else operating[: len(amounts)]
        )
        gaap[tag] = {
            "units": {
                "USD": [
                    {**column, "val": value} for column, value in zip(columns, amounts, strict=True)
                ]
            }
        }
    _replace_companyfacts(store, period.filing.issuer_cik, facts, received_at)


def _prior_primary_projection(result, target, cutoff):
    return project_us_listing_financials(
        "us:alpaca:class-c",
        ("XNAS", "GOOG"),
        price_session=target.price_session,
        price_ready=False,
        cutoff=cutoff,
        sec=result.sec,
        operands_by_instrument=result.operands_by_instrument,
    ).discovery


@pytest.mark.parametrize("prior_cover_scope", [True])
@pytest.mark.parametrize(
    ("failure", "recovery"),
    [
        ("io", False),
        ("invalid", False),
        ("missing", False),
        ("integrity", False),
        ("timeout", False),
        ("io", True),
    ],
)
def test_prior_primary_reopen_failure_cannot_restore_pre_gna_ttm(
    target, originals, monkeypatch, failure, recovery
):
    store, period, current_cover, cutoff = originals
    cik = period.filing.issuer_cik
    instrument = "us:alpaca:class-c"
    _prior_primary_cash_fixture(store, period, current_cover.received_at, recovery=recovery)
    refs = read_sec_intake_current(store).checkpoint.issuers[cik]
    prior_cover = next(
        ref.cover for acc, ref in refs.filings.items() if acc != period.filing.accession
    )
    assert prior_cover is not None
    # Same source capture is accepted before this optional historical primary exists.
    early = read_fixed_us_sec_financial(
        store, target, cutoff=prior_cover.received_at - timedelta(microseconds=1)
    )
    assert early is not None
    assert early.operands_by_instrument[instrument].annual.amount_usd == 140
    assert reader.incomplete_sec_replay_base(early.reference) is None

    complete = read_fixed_us_sec_financial(store, target, cutoff=cutoff)
    assert complete is not None
    issuer = complete.sec.by_issuer[cik]
    known = complete.operands_by_instrument[instrument]
    assert known.annual is None
    assert known.equity.amount_usd == 80
    assert known.common_stock is True
    assert known.operating_margin_applicable is True
    cash = next(row for row in issuer.preceding_annual_cash if row.metric == "operating_cash_flow")
    paid = next(row for row in issuer.preceding_annual_cash if row.metric == "ppe_cash_paid")
    current = next(row for row in issuer.periodic if row.metric == "operating_cash_flow")
    assert (cash.current.amount, cash.prior.amount, paid.current.amount, paid.prior.amount) == (
        220,
        200,
        80,
        75,
    )
    assert cash.current.amount - paid.current.amount == 140
    assert (current.current.amount, current.prior.amount) == (150, 110)
    assert complete.sec.by_issuer[cik] == early.sec.by_issuer[cik]

    expected = ("operating_recovery",) if recovery else ()
    complete_discovery = _prior_primary_projection(complete, target, cutoff)
    assert complete_discovery.growth.matched_paths == expected
    assert complete_discovery.admits_research is recovery
    read = store.get_verified_object
    failed = []
    transient = []

    def fail_once(key, **kwargs):
        if key.endswith(prior_cover.body_sha256) and not failed:
            failed.append(key)
            if failure == "io":
                raise OSError("prior primary unavailable")
            if failure == "invalid":
                raise ValueError("prior primary read invalid")
            if failure == "integrity":
                raise LakePublishError("prior primary integrity failure")
            if failure == "timeout":
                raise R2Error("prior primary transport timeout") from ReadTimeoutError(
                    endpoint_url="https://fixture.invalid"
                )
            assert failure == "missing"
            return None
        return read(key, **kwargs)

    monkeypatch.setattr(store, "get_verified_object", fail_once)
    partial = read_fixed_us_sec_financial(
        store, target, cutoff=cutoff, on_partial_transport=lambda: transient.append(True)
    )
    assert partial is not None
    assert len(failed) == 1
    assert transient == ([True] if failure == "timeout" else [])
    assert reader.incomplete_sec_replay_base(partial.reference) == complete.reference
    assert partial.sec.by_issuer[cik] == issuer
    attempted = partial.operands_by_instrument[instrument]
    assert attempted.equity == known.equity
    assert attempted.common_stock is known.common_stock
    assert attempted.operating_margin_applicable is known.operating_margin_applicable

    recovered = read_fixed_us_sec_financial(store, target, cutoff=cutoff)
    assert recovered == complete
    assert reader.incomplete_sec_replay_base(recovered.reference) is None
    partial_discovery = _prior_primary_projection(partial, target, cutoff)
    assert attempted.annual is None, (attempted.annual, partial_discovery)
    assert attempted == replace(
        early.operands_by_instrument[instrument], annual=None, reference=partial.reference
    )
    assert partial_discovery == complete_discovery


@pytest.mark.parametrize("prior_cover_scope", [None, False, "comparison_only"])
def test_prior_primary_available_or_not_retained_preserves_existing_ttm(target, originals):
    store, period, current_cover, cutoff = originals
    _prior_primary_cash_fixture(store, period, current_cover.received_at, recovery=False)
    result = read_fixed_us_sec_financial(store, target, cutoff=cutoff)
    assert result is not None
    instrument = "us:alpaca:class-c"
    known = result.operands_by_instrument[instrument]
    assert known.annual.amount_usd == 140
    assert known.equity.amount_usd == 80
    assert known.common_stock is True
    assert reader.incomplete_sec_replay_base(result.reference) is None
    discovery = _prior_primary_projection(result, target, cutoff)
    assert discovery.growth.matched_paths == ("profit_growth",)
    assert discovery.admits_research


@pytest.mark.parametrize("prior_cover_scope", [True])
def test_prior_primary_reopen_stop_is_not_an_optional_missing_original(
    target, originals, monkeypatch
):
    store, period, current_cover, cutoff = originals
    _prior_primary_cash_fixture(store, period, current_cover.received_at, recovery=False)
    refs = read_sec_intake_current(store).checkpoint.issuers[period.filing.issuer_cik]
    prior_cover = next(
        ref.cover for acc, ref in refs.filings.items() if acc != period.filing.accession
    )
    assert prior_cover is not None
    read = store.get_verified_object
    complete = read_fixed_us_sec_financial(store, target, cutoff=cutoff)
    assert complete is not None
    with monkeypatch.context() as stopping:

        def stop(key, **kwargs):
            if key.endswith(prior_cover.body_sha256):
                raise R2OperationStopped("fixture stop on prior primary")
            return read(key, **kwargs)

        stopping.setattr(store, "get_verified_object", stop)
        with pytest.raises(R2OperationStopped, match="fixture stop on prior primary"):
            read_fixed_us_sec_financial(store, target, cutoff=cutoff)
    assert read_fixed_us_sec_financial(store, target, cutoff=cutoff) == complete
