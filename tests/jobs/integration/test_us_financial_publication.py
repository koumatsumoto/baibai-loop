"""A second process can open the same Runs and read a SEC-only discovery path."""

from contextlib import closing
from dataclasses import asdict, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from gzip import compress, decompress
from hashlib import sha256
from json import dumps, loads
from sqlite3 import connect
from uuid import UUID

import pytest
from tests.engine.machine_analysis.observations.financials import test_sec_filing_cover as cover
from tests.engine.machine_analysis.observations.financials import test_us_sec_inputs as sec_fixture
from tests.jobs.integration.test_us_technical_input import _DAYS

from baibai_engine.cli.investment_judgment import main
from baibai_engine.cli.opportunity import main as opportunity
from baibai_engine.investment_judgment.workflow import us_selection_context
from baibai_engine.investment_judgment.workflow.us_issuer_evidence import (
    reported_issuer_cash_notes,
)
from baibai_engine.investment_judgment.workflow.us_selection_context import (
    _reported_annual_cash_detail,
    read_us_discovery_context,
)
from baibai_engine.machine_analysis.generation.contracts import GeneratedModel, GenerationMetadata
from baibai_engine.machine_analysis.generation.query import read_generation
from baibai_engine.machine_analysis.observations.financials.sec_companyfacts import (
    SEC_CASH_COMPARISON_CONCEPTS,
    SEC_SUPPLEMENTAL_CASH_CONCEPTS,
    SecPublicFilingObservation,
    SecReportedDuration,
    SecRevenueAmbiguity,
    sec_filing_index_url,
)
from baibai_engine.machine_analysis.observations.financials.sec_fiscal_observations import (
    SecFiscalQuarterInput,
    SecFiscalYearInput,
    observe_sec_issuer_financials,
    with_preceding_annual_cash,
)
from baibai_engine.machine_analysis.observations.prices.price_models import PriceBar
from baibai_engine.machine_analysis.observations.prices.price_observation import price_calendar
from baibai_engine.machine_analysis.screening.policies.technical_discovery import (
    TechnicalDiscovery,
    evaluate_us_technical_strategy,
)
from baibai_engine.machine_analysis.screening.policies.us_financial_discovery import (
    USIssuerCapitalization,
    USQuarterEndEquity,
    USTTMOperatingIncome,
)
from baibai_engine.machine_analysis.screening.selection_query import read_publication
from baibai_engine.machine_analysis.screening.us_financial_projection import (
    USFinancialOperands,
    USFinancialPublicationInput,
)
from baibai_engine.primitives.json import canonical_json
from baibai_engine.storage.sqlite.snapshot import create_snapshot
from baibai_jobs.integration.us_daily_plan import USPriceTarget
from baibai_jobs.integration.us_sec_prepared import PreparedUSFinancial
from baibai_jobs.integration.us_technical_input import (
    ReadyUSSplit,
    USDiscoveryRow,
    USTechnicalInput,
    _technical_model,
)
from baibai_jobs.integration.us_technical_publication import seed_us_publication


def _financial_input(
    *,
    future=False,
    income=(30, 10),
    published_at=None,
    previous=None,
    supplemental=False,
    productive_assets=False,
    supplemental_sbc=(21, 23),
    reported_shares=False,
    reported_balance=False,
    ordinary_nci=282546000,
    continuing_cash=False,
    total_cash=(-2, 14),
    ppe_cash=(15, 3),
    annual_cash=False,
    preceding_cash=False,
    latest_acquisition=(0, 34_931_000),
    short_annual_comparison=False,
):
    if previous is None:
        sample = sec_fixture._master()
    else:
        received = datetime(previous.year, previous.month, previous.day, 22, tzinfo=UTC)
        sample = sec_fixture._master(seen=received, received=received)
        sample = replace(sample, slice=replace(sample.slice, session=previous))
    listing = replace(
        sample,
        slice=replace(
            sample.slice,
            rows=tuple(
                replace(row, instrument_id=f"us:alpaca:{UUID(int=index)}")
                for index, row in enumerate(sample.slice.rows, 1)
            ),
        ),
    )
    cik = sec_fixture._CIK
    filing = (
        sec_fixture._filing()
        if published_at is None
        else sec_fixture._filing(
            accepted=published_at - timedelta(minutes=1),
            published=published_at,
            received=sec_fixture._CUTOFF,
        )
    )
    data = loads(filing.capture.body)
    concepts = data["facts"]["us-gaap"]
    sales = concepts["Revenues"]["units"]["USD"]
    ytd = [
        {**sales[0], "start": filing.current_fiscal_start.isoformat()},
        {**sales[1], "start": filing.prior_fiscal_start.isoformat()},
    ]
    for tag, periods, values in (
        ("OperatingIncomeLoss", sales, income),
        ("NetCashProvidedByUsedInOperatingActivities", ytd, total_cash),
        ("PaymentsToAcquirePropertyPlantAndEquipment", ytd, ppe_cash),
    ):
        amounts = [
            {**point, "val": val}
            for point, val in zip(periods, values, strict=True)
            if val is not None
        ]
        concepts[tag] = {"units": {"USD": amounts}}
    if supplemental:
        for tag, values in (
            ("PaymentsToAcquireOtherProductiveAssets", (7, 5)),
            ("PaymentsToDevelopSoftware", (2, 1)),
            ("PaymentsForSoftware", (171, 164)),
            ("PaymentsToAcquireEquipmentOnLease", (4095, 5303)),
            ("ShareBasedCompensation", supplemental_sbc),
            ("FinanceLeasePrincipalPayments", (4, 3)),
            ("PaymentsOfDividendsMinorityInterest", (5, 6)),
            ("PaymentsOfDividendsPreferredStockAndPreferenceStock", (6, 7)),
            ("PaymentsForRepurchaseOfCommonStock", (11, 12)),
            ("PaymentsOfDividendsCommonStock", (0, 8)),
            ("RepaymentsOfLongTermDebt", (17, 18)),
            ("ProceedsFromIssuanceOfLongTermDebt", (19, 0)),
            ("IncomeTaxesPaidNet", (-4, 5)),
            ("InterestPaidNet", (0, 13)),
            ("PaymentsToAcquireInvestments", (31, 32)),
            ("ProceedsFromSaleMaturityAndCollectionsOfInvestments", (33, 0)),
        ):
            concepts[tag] = {
                "units": {
                    "USD": [
                        {**point, "val": val}
                        for point, val in zip(ytd, values, strict=True)
                        if val is not None
                    ]
                }
            }
    if productive_assets:
        concepts["PaymentsToAcquireProductiveAssets"] = {
            "units": {
                "USD": [{**point, "val": val} for point, val in zip(ytd, (24, 9), strict=True)]
            }
        }
    if continuing_cash:
        concepts["NetCashProvidedByUsedInOperatingActivitiesContinuingOperations"] = {
            "units": {
                "USD": [{**point, "val": val} for point, val in zip(ytd, (8, -3), strict=True)]
            }
        }
    if reported_balance:
        for tag, amount in (
            ("CashAndCashEquivalentsAtCarryingValue", 42),
            ("LongTermDebtNoncurrent", 17),
            ("FinanceLeaseLiabilityCurrent", 0),
            ("OperatingLeaseLiabilityNoncurrent", 25),
            ("DebtCurrent", 12),
            ("CommercialPaper", 0),
            ("RedeemableNoncontrollingInterestEquityCarryingAmount", 187080000),
            ("MinorityInterest", ordinary_nci),
            ("LongTermDebt", 17),
            ("LongTermDebtAndCapitalLeaseObligations", 419900000),
            ("LongTermDebtAndCapitalLeaseObligationsCurrent", 0),
            ("LongTermDebtAndCapitalLeaseObligationsIncludingCurrentMaturities", 421500000),
            ("CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents", 55),
            ("RestrictedCashAndCashEquivalents", 11),
            ("RestrictedCashAndCashEquivalentsAtCarryingValue", 0),
            ("RestrictedCashCurrent", 5),
            ("RestrictedCashNoncurrent", 6),
            ("AvailableForSaleSecuritiesDebtSecuritiesCurrent", 5858175000),
            ("LongTermNotesPayable", 2779500000),
        ):
            concepts[tag] = {
                "units": {
                    "USD": [
                        {
                            "accn": filing.filing.accession,
                            "form": filing.filing.form,
                            "end": filing.report_end.isoformat(),
                            "val": amount,
                        }
                    ]
                }
            }
    if reported_shares:
        data["facts"]["dei"] = {
            "EntityCommonStockSharesOutstanding": {
                "units": {
                    "shares": [
                        {
                            "accn": filing.filing.accession,
                            "form": filing.filing.form,
                            "end": (filing.report_end + timedelta(days=23)).isoformat(),
                            "val": 123_456_789,
                        }
                    ]
                }
            }
        }
    preceding_accession = f"{cik}-26-000099"
    if preceding_cash:
        assert not annual_cash
        for tag, values in (
            ("IncreaseDecreaseInAccountsReceivable", (8, -3)),
            ("IncreaseDecreaseInInventories", (0, 9)),
            ("IncreaseDecreaseInAccountsPayableTrade", (None, 11)),
            ("IncreaseDecreaseInAccruedLiabilities", (4, -6)),
            ("PaymentsToAcquireBusinessesNetOfCashAcquired", latest_acquisition),
        ):
            concepts[tag] = {
                "units": {
                    "USD": [
                        {**point, "val": val}
                        for point, val in zip(ytd, values, strict=True)
                        if val is not None
                    ]
                }
            }
        annual_periods = (
            SecReportedDuration(date(2025, 1, 1), date(2025, 12, 31)),
            SecReportedDuration(date(2024, 1, 1), date(2024, 12, 31)),
        )
        pair_values = {
            "operating_cash_flow_continuing_operations": (100, 200),
            "productive_assets_cash_paid": (24, 9),
            "other_productive_assets_cash_paid": (101, 201),
            "share_based_compensation_non_cash": (21, 23),
            "software_development_cash_paid": (2, 1),
            "software_cash_paid": (367, 364),
            "lease_equipment_acquisition_cash_paid": (7493, 5419),
            "finance_lease_principal_paid": (1, 2),
            "noncontrolling_dividends_cash_paid": (7, 8),
            "preferred_dividends_cash_paid": (9, 10),
            "common_stock_repurchases_cash_paid": (13, 14),
            "common_stock_dividends_cash_paid": (15, 16),
            "long_term_debt_repayments_cash_paid": (23, 24),
            "long_term_debt_issuance_cash_received": (25, 26),
            "income_taxes_paid_net": (27, -28),
            "interest_paid_excluding_capitalized": (29, 30),
            "investment_purchase_cash_paid": (31, 32),
            "investment_sale_maturity_collection_cash_received": (33, 34),
            "common_stock_issuance_cash_received": (115, 215),
            "equity_issuance_or_sale_cash_received": (116, 216),
            "accounts_receivable_increase_decrease": (10, -2),
            "inventories_increase_decrease": (11, 8),
            "trade_accounts_payable_increase_decrease": (12, -9),
            "accrued_liabilities_increase_decrease": (13, -4),
            "business_acquisition_cash_paid_net_of_cash_acquired": (38_930_000, 6_187_000),
        }
        for tag, vals in (
            ("Revenues", (1200, 1000)),
            ("NetCashProvidedByUsedInOperatingActivities", (25, 14)),
            ("PaymentsToAcquirePropertyPlantAndEquipment", (15, 3)),
            *(
                (concept.removeprefix("us-gaap:"), pair_values[metric])
                for metric, concept in SEC_SUPPLEMENTAL_CASH_CONCEPTS
            ),
        ):
            concepts.setdefault(tag, {"units": {"USD": []}})["units"]["USD"].extend(
                {
                    "accn": preceding_accession,
                    "form": "10-K",
                    "start": span.start.isoformat(),
                    "end": span.end.isoformat(),
                    "val": amount,
                }
                for span, amount in zip(annual_periods, vals, strict=True)
            )
    if reported_shares or reported_balance or preceding_cash:
        filing = replace(
            filing,
            publicly_observed_by=SecPublicFilingObservation(
                cik,
                filing.filing.accession,
                sec_fixture._CUTOFF,
                "public:index",
                sec_filing_index_url(cik, filing.filing.accession),
                filing.report_end,
            ),
        )
    if annual_cash:
        current = SecReportedDuration(date(2025, 10, 1), date(2026, 9, 30))
        prior = SecReportedDuration(
            date(2024, 11 if short_annual_comparison else 10, 1), date(2025, 9, 30)
        )
        for concept in concepts.values():
            for point in concept["units"]["USD"]:
                span = current if point["end"] == current.end.isoformat() else prior
                point.update(end=span.end.isoformat(), form="10-K")
                if "start" in point:
                    point["start"] = span.start.isoformat()
        if reported_shares:
            share_facts = data["facts"]["dei"]["EntityCommonStockSharesOutstanding"]["units"][
                "shares"
            ]
            for point in share_facts:
                point["form"] = "10-K"
        raw = dumps(data).encode()
        filing = SecFiscalYearInput(
            replace(filing.capture, body=raw, body_sha256=sha256(raw).hexdigest()),
            replace(filing.filing, form="10-K"),
            current,
            None if short_annual_comparison else prior,
            SecPublicFilingObservation(
                cik,
                filing.filing.accession,
                sec_fixture._CUTOFF,
                "public:index",
                sec_filing_index_url(cik, filing.filing.accession),
                current.end,
            ),
        )
    else:
        raw = dumps(data).encode()
        filing = replace(
            filing, capture=replace(filing.capture, body=raw, body_sha256=sha256(raw).hexdigest())
        )
    clock = sec_fixture._CLOSE - timedelta(minutes=1)
    fixed = sec_fixture._bind(
        master=listing,
        filings={cik: filing},
        directory=sec_fixture._directory(at=clock),
        submissions={cik: sec_fixture._submissions("GOOG", "GOOGL", at=clock)},
    )
    if preceding_cash:
        assert isinstance(filing, SecFiscalQuarterInput)
        annual_accepted = datetime(2026, 2, 1, 20, tzinfo=UTC)
        annual = SecFiscalYearInput(
            filing.capture,
            replace(
                filing.filing,
                accession=preceding_accession,
                form="10-K",
                accepted_at=annual_accepted,
                published_at=annual_accepted,
                receipt_id="filing:preceding",
                publication_ref="public:preceding",
            ),
            annual_periods[0],
            annual_periods[1],
            SecPublicFilingObservation(
                cik,
                preceding_accession,
                sec_fixture._CUTOFF,
                "preceding:index",
                sec_filing_index_url(cik, preceding_accession),
                annual_periods[0].end,
            ),
        )
        issuer = with_preceding_annual_cash(
            fixed.by_issuer[cik], filing, annual, cutoff=sec_fixture._CUTOFF
        )
        fixed = replace(fixed, by_issuer={**fixed.by_issuer, cik: issuer})
    technical = USTechnicalInput(
        listing.slice.session,
        sec_fixture._SESSION,
        sec_fixture._CLOSE,
        sec_fixture._CUTOFF,
        "a" * 64,
        listing.source,
        listing.received_at,
        (),
        tuple(
            USDiscoveryRow(
                USPriceTarget(row.key, row.instrument_id),
                TechnicalDiscovery("unavailable", None, False),
                True,
            )
            for row in listing.slice.rows
        ),
    )
    first = listing.slice.rows[0]
    reference = "fixture:fixed-sec-inputs"
    evidence = USFinancialOperands(
        issuer_cik=cik,
        reference=reference,
        available_at=sec_fixture._CUTOFF + timedelta(seconds=1)
        if future
        else published_at or sec_fixture._RECEIVED,
        common_stock=True,
        operating_margin_applicable=True,
        equity=USQuarterEndEquity(cik, filing.filing.accession, filing.report_end, Decimal(500)),
    )
    return ReadyUSSplit(
        technical,
        "b" * 64,
        "c" * 64,
        USFinancialPublicationInput(reference, fixed, {first.instrument_id: evidence}),
    )


def _publish(path, ready):
    return seed_us_publication(
        path, previous=None, ready=ready, source_key="fixture:split", cutoff=sec_fixture._CUTOFF
    )


def _read(path, *, question=None):
    return read_us_discovery_context(
        path=path,
        as_of=sec_fixture._SESSION,
        known_at=datetime.now(UTC),
        generation_id=None,
        selection_id=None,
        page=0,
        question=question,
    )


@pytest.mark.parametrize("has_adjusted_evidence", [False, True])
def test_financial_only_subject_survives_runs_snapshot_and_reaches_research(
    tmp_path, has_adjusted_evidence
):
    ready = _financial_input()
    if has_adjusted_evidence:
        # Current split evidence remains attached even when no corresponding
        # usable raw close qualifies this subject as a technical candidate.
        first, *other = ready.technical.rows
        measured = GeneratedModel(
            model_id="technical_analysis",
            subject=first.target.instrument_id,
            calculation_revision="fixture",
            payload={
                "market": "US",
                "primary_mic": first.target.listing_key[0],
                "ticker": first.target.listing_key[1],
                "price_source": "alpaca_sip_daily_split",
            },
        )
        ready = replace(
            ready,
            technical=replace(
                ready.technical,
                models=(measured,),
                rows=(replace(first, missing_current=False), *other),
            ),
        )
    source = tmp_path / "runs.sqlite"
    assert _publish(source, ready) == "published"
    restored = tmp_path / "restored.sqlite"
    create_snapshot(source, restored, compact=True)
    case = _read(restored)
    assert case["purpose"] == "multi_path_discovery_only"
    assert (case["universe_count"], case["technical_matched_count"], case["price_ready_count"]) == (
        2,
        0,
        0,
    )
    assert (
        case["matched_count"],
        case["financial_candidate_count"],
        case["financial_input_unresolved_count"],
    ) == (1, 1, 1)
    (candidate,) = case["candidates"]
    assert candidate["symbol"] == "GOOG"
    assert candidate["price_ready"] is False
    assert candidate["missing_current"] is (not has_adjusted_evidence)
    assert candidate["technical_state"] == "unavailable"
    assert (candidate["technical_model"] is not None) is has_adjusted_evidence
    assert case["missing_current_count"] == (1 if has_adjusted_evidence else 2)
    assert candidate["financial_screening"]["growth"]["matched_paths"] == ["operating_recovery"]
    # A recovery match must not hide weaker cumulative cash flows from research.
    facts = candidate["financial_model"]["payload"]
    comparisons = {row["metric"]: row for row in facts["issuer_observations"]["periodic"]}
    for metric, basis, amounts in (
        ("operating_income", "quarter", ("30", "10")),
        ("operating_cash_flow", "year_to_date", ("-2", "14")),
        ("ppe_cash_paid", "year_to_date", ("15", "3")),
    ):
        row = comparisons[metric]
        assert row["basis"] == basis
        assert (row["current"]["amount"], row["prior"]["amount"]) == amounts
    assert (
        facts["issuer_observations"]["periodic_accession"] == sec_fixture._filing().filing.accession
    )
    assert facts["issuer_cik"] == sec_fixture._CIK
    assert facts["submissions_ref"]
    assert _read(restored, question="operating_recovery")["candidates"] == [candidate]
    assert _read(restored, question="financial_only")["candidates"] == [candidate]
    assert _read(restored, question="earning_power")["candidates"] == []
    saved = read_publication(path=restored, market="US")
    assert saved is not None
    generation = read_generation(saved.selection.generation_id, path=restored, market="US")
    assert generation is not None
    digest = sha256()
    for subject in saved.selection.universe_tickers:
        model = generation.result("company_financials", subject)
        if model is not None:
            digest.update((canonical_json(model.model_dump(mode="json")) + "\n").encode())
    financial = saved.generation.inputs["financial"]
    assert financial.descriptor["financial_inputs_sha256"] == digest.hexdigest()
    assert financial.sha256 in saved.selection.generation_id
    assert [row.instrument_id for row in saved.selection.result.rows if row.admits_research] == [
        candidate["instrument_id"]
    ]


def test_dated_reported_common_shares_reach_runs_without_changing_selection(tmp_path):
    old_path, new_path = tmp_path / "old.sqlite", tmp_path / "new.sqlite"
    assert _publish(old_path, _financial_input()) == "published"
    assert _publish(new_path, _financial_input(reported_shares=True)) == "published"
    old, new = _read(old_path), _read(new_path)
    (older,), (candidate,) = old["candidates"], new["candidates"]
    assert candidate["financial_screening"] == older["financial_screening"]
    assert candidate["instrument_id"] == older["instrument_id"]
    for field in ("matched_count", "financial_candidate_count", "financial_input_unresolved_count"):
        assert old[field] == new[field]
    prior_payload = older["financial_model"]["payload"]
    payload = candidate["financial_model"]["payload"]
    assert "reported_common_shares" not in prior_payload["issuer_observations"]
    shares = payload["issuer_observations"]["reported_common_shares"]
    assert shares["shares"] == 123_456_789
    assert shares["measurement_date"] == "2026-10-23"
    assert shares["publicly_observed_by"]["report_end"] == "2026-09-30"
    assert shares["filing"]["accession"] == payload["issuer_observations"]["periodic_accession"]
    assert payload["operands"]["capitalization"] is None
    assert prior_payload["operands"] == payload["operands"]
    assert reported_issuer_cash_notes(prior_payload) == reported_issuer_cash_notes(payload)


@pytest.mark.parametrize("ordinary_nci", [282546000, -2000])
def test_reported_balance_facts_reach_research_without_debt_inference_or_selection_change(
    tmp_path, capsys, ordinary_nci
):
    old_path, new_path = tmp_path / "old.sqlite", tmp_path / "new.sqlite"
    assert _publish(old_path, _financial_input()) == "published"
    assert (
        _publish(new_path, _financial_input(reported_balance=True, ordinary_nci=ordinary_nci))
        == "published"
    )
    old, new = _read(old_path), _read(new_path)
    (older,), (candidate,) = old["candidates"], new["candidates"]
    assert candidate["financial_screening"] == older["financial_screening"]
    assert candidate["instrument_id"] == older["instrument_id"]
    prior_payload = older["financial_model"]["payload"]
    payload = candidate["financial_model"]["payload"]
    assert "reported_balance_facts" not in prior_payload["issuer_observations"]
    balance = payload["issuer_observations"]["reported_balance_facts"]
    assert balance["measurement_date"] == "2026-09-30"
    assert balance["filing"]["accession"] == payload["issuer_observations"]["periodic_accession"]
    assert balance["publicly_observed_by"]["report_end"] == balance["measurement_date"]
    assert balance["unit"] == "USD"
    assert balance["scope"] == "filing_entity"
    assert {fact["concept"]: fact["amount"] for fact in balance["facts"]} == {
        "us-gaap:CashAndCashEquivalentsAtCarryingValue": "42",
        "us-gaap:LongTermDebtNoncurrent": "17",
        "us-gaap:FinanceLeaseLiabilityCurrent": "0",
        "us-gaap:OperatingLeaseLiabilityNoncurrent": "25",
        "us-gaap:DebtCurrent": "12",
        "us-gaap:CommercialPaper": "0",
        "us-gaap:RedeemableNoncontrollingInterestEquityCarryingAmount": "187080000",
        "us-gaap:MinorityInterest": str(ordinary_nci),
        "us-gaap:LongTermDebt": "17",
        "us-gaap:LongTermDebtAndCapitalLeaseObligations": "419900000",
        "us-gaap:LongTermDebtAndCapitalLeaseObligationsCurrent": "0",
        "us-gaap:LongTermDebtAndCapitalLeaseObligationsIncludingCurrentMaturities": "421500000",
        "us-gaap:CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents": "55",
        "us-gaap:RestrictedCashAndCashEquivalents": "11",
        "us-gaap:RestrictedCashAndCashEquivalentsAtCarryingValue": "0",
        "us-gaap:RestrictedCashCurrent": "5",
        "us-gaap:RestrictedCashNoncurrent": "6",
        "us-gaap:AvailableForSaleSecuritiesDebtSecuritiesCurrent": "5858175000",
        "us-gaap:LongTermNotesPayable": "2779500000",
    }
    before = reported_issuer_cash_notes(prior_payload)
    after = reported_issuer_cash_notes(payload)
    note = after.pop("reported_balance_facts")
    assert after == before
    assert {k: val for k, val in note.items() if k != "interpretation"} == balance
    assert not {"net_cash", "total_debt", "debt", "available_cash", "fcf"}.intersection(note)
    assert "現金や余剰資金とはみなさない" in note["interpretation"]
    assert "額面・転換条件と他の債務との重複を原表で確認" in note["interpretation"]
    assert prior_payload["operands"] == payload["operands"]
    assert (
        opportunity(
            [
                "evidence",
                "--runs-path",
                str(new_path),
                "--market",
                "US",
                "--generation-id",
                new["generation_id"],
                "--subject",
                candidate["instrument_id"],
                "--model",
                "company_financials",
            ]
        )
        == 0
    )
    assert loads(capsys.readouterr().out)["reported_balance_facts"] == note

    assert (
        "帰属先と資金移動制約の確認までは連結CFと現預金を普通株主に全額帰属させない"
        in note["interpretation"]
    )
    nci = next(fact for fact in balance["facts"] if fact["concept"] == "us-gaap:MinorityInterest")
    nci["amount"] = "0"
    zero = reported_issuer_cash_notes(payload)["reported_balance_facts"]
    assert "連結CFと現預金を普通株主に全額帰属させない" not in zero["interpretation"]
    assert (
        next(row for row in zero["facts"] if row["concept"] == "us-gaap:MinorityInterest")["amount"]
        == "0"
    )
    nci["amount"] = str(ordinary_nci)
    cash = next(
        fact
        for fact in balance["facts"]
        if fact["concept"] == "us-gaap:CashAndCashEquivalentsAtCarryingValue"
    )
    cash_original = cash["amount"]
    cash["amount"] = "-1"
    assert reported_issuer_cash_notes(payload) == before
    cash["amount"] = cash_original

    # A wrong report date cannot turn a stored balance into current evidence.
    balance["measurement_date"] = "2026-06-30"
    assert reported_issuer_cash_notes(payload) == before


def test_opportunity_evidence_shows_only_same_filing_ytd_cash(tmp_path, capsys):
    source = tmp_path / "runs.sqlite"
    ready = _financial_input()
    assert _publish(source, ready) == "published"
    case = _read(source)
    (candidate,) = case["candidates"]
    args = [
        "evidence",
        "--runs-path",
        str(source),
        "--market",
        "US",
        "--generation-id",
        case["generation_id"],
        "--subject",
        candidate["instrument_id"],
    ]
    for options in ([], ["--model", "company_financials"]):
        assert opportunity([*args, *options]) == 0
        packet = loads(capsys.readouterr().out)
        if options:
            assert packet["observation"] == candidate["financial_model"]
        else:
            assert candidate["financial_model"] in packet["models"]
        cash = packet["reported_cash_after_ppe"]
        assert cash["source_doc_id"] == sec_fixture._filing().filing.accession
        assert cash["issuer_cik"] == sec_fixture._CIK
        assert (cash["scope"], cash["amount_unit"]) == ("filing_entity", "USD")
        assert cash["period_kind"] == "year_to_date"
        assert (cash["period_start"], cash["period_end"]) == ("2026-01-01", "2026-09-30")
        assert (cash["operating_cash_flow"], cash["capex_ppe_reported"]) == (-2, 15)
        assert cash["operating_cash_flow_after_ppe"] == -17
        assert cash["prior"] == {
            "period_start": "2025-01-01",
            "period_end": "2025-09-30",
            "operating_cash_flow": 14,
            "capex_ppe_reported": 3,
            "operating_cash_flow_after_ppe": 11,
        }
        # MOV's tagged capex includes software within PP&E, not separately reported intangibles.
        assert "有形固定資産の取得として報告された科目を控除。" in cash["interpretation"]
        assert "内訳は発行体の開示に従う。" in cash["interpretation"]

    other = next(
        row.target.instrument_id
        for row in ready.technical.rows
        if row.target.instrument_id != candidate["instrument_id"]
    )
    assert opportunity([*args, "--subject", other, "--model", "company_financials"]) == 0
    batch = loads(capsys.readouterr().out)
    assert batch["observations"][0]["observation"] == candidate["financial_model"]
    assert batch["observations"][0]["reported_cash_after_ppe"] == cash


def test_supplemental_us_spending_reaches_research_without_ppe_sum_or_selection_change(
    tmp_path, capsys
):
    baseline_path = tmp_path / "baseline.sqlite"
    source = tmp_path / "runs.sqlite"
    assert _publish(baseline_path, _financial_input()) == "published"
    assert (
        _publish(source, _financial_input(supplemental=True, productive_assets=True)) == "published"
    )
    case = _read(source)
    (candidate,) = case["candidates"]
    (baseline,) = _read(baseline_path)["candidates"]
    assert candidate["financial_screening"] == baseline["financial_screening"]
    payload = candidate["financial_model"]["payload"]
    rows = {row["metric"]: row for row in payload["issuer_observations"]["periodic"]}
    assert rows["software_development_cash_paid"]["current"]["amount"] == "2"
    assert rows["software_development_cash_paid"]["prior"]["amount"] == "1"
    compensation = rows["share_based_compensation_non_cash"]
    assert compensation["basis"] == "year_to_date"
    assert (compensation["current"]["amount"], compensation["prior"]["amount"]) == ("21", "23")
    assert compensation["current"]["concept"] == "us-gaap:ShareBasedCompensation"
    assert (
        compensation["current"]["companyfacts_receipt_id"]
        == rows["operating_cash_flow"]["current"]["companyfacts_receipt_id"]
    )
    for metric, tag, current, prior in (
        ("productive_assets_cash_paid", "PaymentsToAcquireProductiveAssets", "24", "9"),
        ("software_cash_paid", "PaymentsForSoftware", "171", "164"),
        (
            "lease_equipment_acquisition_cash_paid",
            "PaymentsToAcquireEquipmentOnLease",
            "4095",
            "5303",
        ),
        ("finance_lease_principal_paid", "FinanceLeasePrincipalPayments", "4", "3"),
        ("noncontrolling_dividends_cash_paid", "PaymentsOfDividendsMinorityInterest", "5", "6"),
        (
            "preferred_dividends_cash_paid",
            "PaymentsOfDividendsPreferredStockAndPreferenceStock",
            "6",
            "7",
        ),
        ("common_stock_repurchases_cash_paid", "PaymentsForRepurchaseOfCommonStock", "11", "12"),
        ("common_stock_dividends_cash_paid", "PaymentsOfDividendsCommonStock", "0", "8"),
        ("long_term_debt_repayments_cash_paid", "RepaymentsOfLongTermDebt", "17", "18"),
        ("long_term_debt_issuance_cash_received", "ProceedsFromIssuanceOfLongTermDebt", "19", "0"),
        ("income_taxes_paid_net", "IncomeTaxesPaidNet", "-4", "5"),
        ("interest_paid_excluding_capitalized", "InterestPaidNet", "0", "13"),
        ("investment_purchase_cash_paid", "PaymentsToAcquireInvestments", "31", "32"),
        (
            "investment_sale_maturity_collection_cash_received",
            "ProceedsFromSaleMaturityAndCollectionsOfInvestments",
            "33",
            "0",
        ),
    ):
        row = rows[metric]
        assert row["basis"] == "year_to_date"
        assert (row["current"]["amount"], row["prior"]["amount"]) == (current, prior)
        assert row["current"]["concept"] == f"us-gaap:{tag}"
        assert (
            row["current"]["companyfacts_receipt_id"]
            == rows["operating_cash_flow"]["current"]["companyfacts_receipt_id"]
        )
    notes = reported_issuer_cash_notes(payload)
    software_key = "reported_software_development_cash_facts"
    aggregate_key = "reported_cash_after_productive_assets"
    assert set(notes) == {
        aggregate_key,
        "reported_cash_after_ppe",
        "reported_cash_after_other_productive_assets",
        software_key,
    }
    assert (
        notes["reported_cash_after_ppe"]
        == reported_issuer_cash_notes(baseline["financial_model"]["payload"])[
            "reported_cash_after_ppe"
        ]
    )
    aggregate = notes[aggregate_key]
    assert (aggregate["operating_cash_flow"], aggregate["capex_productive_assets_reported"]) == (
        -2,
        24,
    )
    assert aggregate["operating_cash_flow_after_productive_assets"] == -26
    assert aggregate["prior"]["operating_cash_flow_after_productive_assets"] == 5
    assert (
        aggregate["source_doc_id"]
        == rows["productive_assets_cash_paid"]["current"]["filing"]["accession"]
    )
    assert aggregate["period_kind"] == "year_to_date"
    assert (aggregate["scope"], aggregate["amount_unit"]) == ("filing_entity", "USD")
    assert aggregate_key not in reported_issuer_cash_notes(baseline["financial_model"]["payload"])
    cash = notes["reported_cash_after_other_productive_assets"]
    assert (cash["operating_cash_flow"], cash["capex_other_productive_assets_reported"]) == (-2, 7)
    assert cash["operating_cash_flow_after_other_productive_assets"] == -9
    assert cash["prior"]["operating_cash_flow_after_other_productive_assets"] == 9
    software = notes[software_key]
    assert (software["scope"], software["amount_unit"]) == ("filing_entity", "USD")
    assert software["period_kind"] == "year_to_date"
    assert software["source_concept"] == "us-gaap:PaymentsToDevelopSoftware"
    raw = rows["software_development_cash_paid"]
    assert software["source_doc_id"] == raw["current"]["filing"]["accession"]
    assert software["companyfacts_receipt_id"] == raw["current"]["companyfacts_receipt_id"]
    assert software["companyfacts_body_sha256"] == raw["current"]["companyfacts_body_sha256"]
    for label, amount, start, end in (
        ("current", 2, "2026-01-01", "2026-09-30"),
        ("prior", 1, "2025-01-01", "2025-09-30"),
    ):
        assert software[label] == {
            "period_start": start,
            "period_end": end,
            "amount_usd": amount,
            "fact_paths": raw[label]["fact_paths"],
        }
    assert not any(key.startswith("operating_cash_flow") for key in software)
    for options in ([], ["--model", "company_financials"]):
        assert (
            opportunity(
                [
                    "evidence",
                    "--runs-path",
                    str(source),
                    "--market",
                    "US",
                    "--generation-id",
                    case["generation_id"],
                    "--subject",
                    candidate["instrument_id"],
                    *options,
                ]
            )
            == 0
        )
        packet = loads(capsys.readouterr().out)
        assert packet[aggregate_key] == aggregate
        assert packet["reported_cash_after_other_productive_assets"] == cash
        assert packet["reported_cash_after_ppe"] == notes["reported_cash_after_ppe"]
        assert packet[software_key] == software
    other = rows["other_productive_assets_cash_paid"]
    prior, current = other["prior"], other["current"]
    other["prior"] = {**prior, "companyfacts_receipt_id": "unrelated"}
    assert (
        "prior"
        not in reported_issuer_cash_notes(payload)["reported_cash_after_other_productive_assets"]
    )
    other["prior"] = prior
    for invalid in (
        "no_fact_for_scope",
        rows["ppe_cash_paid"]["current"],
        {**current, "companyfacts_body_sha256": "b" * 64},
        {**current, "period_start": "2026-07-01"},
        {**current, "amount": "-1"},
    ):
        other["current"] = invalid
        assert reported_issuer_cash_notes(payload) == {
            aggregate_key: aggregate,
            "reported_cash_after_ppe": notes["reported_cash_after_ppe"],
            software_key: software,
        }
    rows["ppe_cash_paid"]["current"] = "unmapped_concept_or_unit"
    other["current"] = current
    assert reported_issuer_cash_notes(payload) == {
        aggregate_key: aggregate,
        "reported_cash_after_other_productive_assets": cash,
        software_key: software,
    }
    aggregate_row = rows["productive_assets_cash_paid"]
    aggregate_row["prior"] = {**aggregate_row["prior"], "companyfacts_receipt_id": "unrelated"}
    assert "prior" not in reported_issuer_cash_notes(payload)[aggregate_key]
    aggregate_row["current"] = rows["other_productive_assets_cash_paid"]["current"]
    assert aggregate_key not in reported_issuer_cash_notes(payload)


def test_reported_software_development_cash_is_independent_and_keeps_unknowns(tmp_path):
    source = tmp_path / "runs.sqlite"
    assert _publish(source, _financial_input(supplemental=True, total_cash=(None, None))) == (
        "published"
    )
    payload = _read(source)["candidates"][0]["financial_model"]["payload"]
    rows = {row["metric"]: row for row in payload["issuer_observations"]["periodic"]}
    key = "reported_software_development_cash_facts"
    software = reported_issuer_cash_notes(payload)[key]
    row = rows["software_development_cash_paid"]
    current, prior = row["current"], row["prior"]
    # No total CFO/PPE is needed to retain an independently reported cash outlay.
    rows["ppe_cash_paid"]["current"] = "no_fact_for_scope"
    assert reported_issuer_cash_notes(payload) == {key: software}
    row["prior"] = {**prior, "companyfacts_receipt_id": "different"}
    assert "prior" not in reported_issuer_cash_notes(payload)[key]
    row["prior"] = {**prior, "companyfacts_received_at": "2026-11-09T11:00:00Z"}
    assert "prior" not in reported_issuer_cash_notes(payload)[key]
    row["prior"] = prior
    for invalid in (
        "no_fact_for_scope",
        rows["other_productive_assets_cash_paid"]["current"],
        {**current, "amount": "-2"},
        {**current, "period_start": "2026-07-01"},
        {**current, "filing": {**current["filing"], "accession": "0001234567-26-000001"}},
    ):
        row["current"] = invalid
        only_prior = reported_issuer_cash_notes(payload)[key]
        assert "current" not in only_prior
        assert only_prior["prior"] == software["prior"]
    row["prior"] = "no_fact_for_scope"
    assert reported_issuer_cash_notes(payload) == {}
    row["current"] = {**current, "amount": "0"}
    only_current = reported_issuer_cash_notes(payload)[key]
    assert only_current["current"]["amount_usd"] == 0
    assert "prior" not in only_current


def test_reported_software_development_cash_keeps_direct_annual_columns():
    quarter = sec_fixture._filing()
    current = SecReportedDuration(date(2025, 10, 1), date(2026, 9, 30))
    prior = SecReportedDuration(date(2024, 10, 1), date(2025, 9, 30))
    filing = replace(quarter.filing, form="10-K")
    data = {
        "cik": int(filing.issuer_cik),
        "facts": {
            "us-gaap": {
                "PaymentsToDevelopSoftware": {
                    "units": {
                        "USD": [
                            {
                                "accn": filing.accession,
                                "form": "10-K",
                                "start": period.start.isoformat(),
                                "end": period.end.isoformat(),
                                "val": amount,
                            }
                            for period, amount in ((current, 12), (prior, 7))
                        ]
                    }
                }
            }
        },
    }
    body = dumps(data).encode()
    annual = SecFiscalYearInput(
        replace(quarter.capture, body=body, body_sha256=sha256(body).hexdigest()),
        filing,
        current,
        prior,
        SecPublicFilingObservation(
            filing.issuer_cik,
            filing.accession,
            sec_fixture._CUTOFF,
            "public:index",
            sec_filing_index_url(filing.issuer_cik, filing.accession),
            current.end,
        ),
    )
    (issuer,) = observe_sec_issuer_financials(
        [], {filing.issuer_cik: annual}, cutoff=sec_fixture._CUTOFF
    )
    notes = reported_issuer_cash_notes(
        {
            "source": "sec_edgar",
            "market": "US",
            "issuer_cik": issuer.issuer_cik,
            "issuer_observations": asdict(issuer),
        }
    )
    assert set(notes) == {"reported_software_development_cash_facts"}
    software = notes["reported_software_development_cash_facts"]
    assert software["period_kind"] == "annual"
    assert software["current"]["amount_usd"] == 12
    assert software["prior"]["amount_usd"] == 7
    assert software["current"]["period_start"] == "2025-10-01"
    assert software["prior"]["period_end"] == "2025-09-30"


@pytest.mark.parametrize("total_cash", [(-2, 14), (None, None)])
def test_continuing_operating_cash_reaches_research_without_filling_total(
    tmp_path, capsys, total_cash
):
    baseline_path = tmp_path / "baseline.sqlite"
    source = tmp_path / "runs.sqlite"
    assert (
        _publish(baseline_path, _financial_input(supplemental=True, total_cash=total_cash))
        == "published"
    )
    assert (
        _publish(
            source, _financial_input(supplemental=True, continuing_cash=True, total_cash=total_cash)
        )
        == "published"
    )
    case = _read(source)
    (candidate,) = case["candidates"]
    (baseline,) = _read(baseline_path)["candidates"]
    assert candidate["financial_screening"] == baseline["financial_screening"]
    payload = candidate["financial_model"]["payload"]
    before = baseline["financial_model"]["payload"]
    rows = {row["metric"]: row for row in payload["issuer_observations"]["periodic"]}
    row = rows["operating_cash_flow_continuing_operations"]
    assert (row["current"]["amount"], row["prior"]["amount"]) == ("8", "-3")
    assert row["basis"] == "year_to_date"
    assert row["current"]["concept"] == (
        "us-gaap:NetCashProvidedByUsedInOperatingActivitiesContinuingOperations"
    )
    notes = reported_issuer_cash_notes(payload)
    before_notes = reported_issuer_cash_notes(before)
    software_key = "reported_software_development_cash_facts"
    expected_notes = {k: v for k, v in before_notes.items() if k != software_key}
    checked_notes = {k: dict(v) for k, v in notes.items() if k != software_key}
    if total_cash == (-2, 14):
        for key, note in checked_notes.items():
            assert note["interpretation"] == expected_notes[key]["interpretation"] + (
                "当期・比較期の発行体全体の営業CFと継続事業の営業CFは報告額が異なる。"
                "設備取得・売上と継続事業の範囲の一致は未確認であり、"
                "継続事業の設備取得後CFや対売上比とみなさない。"
            )
            note["interpretation"] = expected_notes[key]["interpretation"]
    assert checked_notes == expected_notes
    # Adding the distinctly reported continuing CFO changes the original JSON's
    # digest, not the software amount, period or fact paths.
    software = notes[software_key]
    before_software = before_notes[software_key]
    assert software["companyfacts_body_sha256"] != before_software["companyfacts_body_sha256"]
    assert (
        software["companyfacts_body_sha256"]
        == rows["software_development_cash_paid"]["current"]["companyfacts_body_sha256"]
    )
    assert {k: v for k, v in software.items() if k != "companyfacts_body_sha256"} == {
        k: v for k, v in before_software.items() if k != "companyfacts_body_sha256"
    }
    if total_cash == (None, None):
        assert rows["operating_cash_flow"]["current"] == "no_fact_for_scope"
        assert rows["operating_cash_flow"]["prior"] == "no_fact_for_scope"
        assert set(notes) == {"reported_software_development_cash_facts"}
    else:
        assert rows["operating_cash_flow"]["current"]["amount"] == "-2"
        assert len(notes) == 3
    for options in ([], ["--model", "company_financials"]):
        assert (
            opportunity(
                [
                    "evidence",
                    "--runs-path",
                    str(source),
                    "--market",
                    "US",
                    "--generation-id",
                    case["generation_id"],
                    "--subject",
                    candidate["instrument_id"],
                    *options,
                ]
            )
            == 0
        )
        packet = loads(capsys.readouterr().out)
        saved = (
            packet["observation"]
            if options
            else next(
                model for model in packet["models"] if model["model_id"] == "company_financials"
            )
        )
        assert saved == candidate["financial_model"]
        assert {
            key: val
            for key, val in packet.items()
            if key.startswith("reported_cash_after_")
            or key == "reported_software_development_cash_facts"
        } == notes


def test_sec_cash_keeps_exact_amounts_and_rejects_mixed_periods_or_sources(tmp_path):
    source = tmp_path / "runs.sqlite"
    assert _publish(source, _financial_input()) == "published"
    payload = _read(source)["candidates"][0]["financial_model"]["payload"]
    rows = {row["metric"]: row for row in payload["issuer_observations"]["periodic"]}
    paid = rows["ppe_cash_paid"]
    current, prior = paid["current"], paid["prior"]
    cash = reported_issuer_cash_notes(payload).get("reported_cash_after_ppe")
    assert cash is not None
    unchanged = {key: value for key, value in cash.items() if key != "prior"}
    for invalid_prior in (
        "no_fact_for_scope",
        current,
        {**prior, "period_start": "2025-07-01"},
        {**prior, "companyfacts_receipt_id": "other"},
        {**prior, "companyfacts_body_sha256": "b" * 64},
        {**prior, "filing": {**prior["filing"], "accession": "other"}},
    ):
        paid["prior"] = invalid_prior
        assert reported_issuer_cash_notes(payload).get("reported_cash_after_ppe") == unchanged
    paid["prior"] = {**prior, "amount": "0"}
    assert (
        reported_issuer_cash_notes(payload).get("reported_cash_after_ppe")["prior"][
            "operating_cash_flow_after_ppe"
        ]
        == 14
    )
    paid["prior"] = prior
    for invalid in (
        "no_fact_for_scope",
        paid["prior"],
        rows["operating_income"]["current"],
        {**current, "amount": "-4"},
        {**current, "amount": "1.5"},
        {**current, "unit": "EUR"},
        {**current, "scope": "segment"},
        {**current, "period_start": "2026-07-01"},
        {**current, "companyfacts_receipt_id": "other"},
        {**current, "companyfacts_body_sha256": "b" * 64},
        {**current, "filing": {**current["filing"], "accession": "other"}},
    ):
        paid["current"] = invalid
        assert reported_issuer_cash_notes(payload).get("reported_cash_after_ppe") is None
    paid["current"] = {**current, "amount": "0"}
    assert (
        reported_issuer_cash_notes(payload).get("reported_cash_after_ppe")[
            "operating_cash_flow_after_ppe"
        ]
        == -2
    )
    rows["operating_cash_flow"]["current"]["amount"] = "9007199254740993"
    paid["current"] = {**current, "amount": "9007199254740992"}
    assert (
        reported_issuer_cash_notes(payload).get("reported_cash_after_ppe")[
            "operating_cash_flow_after_ppe"
        ]
        == 1
    )


def test_roster_provenance_does_not_change_short_close_or_research_readback(tmp_path):
    # The roster's actual clock remains provenance, not the trading session epoch.
    previous = date(2026, 11, 25)
    ready = _financial_input(previous=previous)
    source = tmp_path / "runs.sqlite"
    assert _publish(source, ready) == "published"
    restored = tmp_path / "restored.sqlite"
    create_snapshot(source, restored, compact=True)
    saved = read_publication(path=restored, market="US")
    assert saved is not None
    assert saved.generation.as_of == sec_fixture._SESSION
    assert saved.generation.inputs["split"].descriptor["listing_session"] == str(previous)
    assert saved.generation.inputs["split"].descriptor["session"] == str(sec_fixture._SESSION)
    assert saved.generation.inputs["split"].descriptor["listing_received_at"] == (
        "2026-11-25T22:00:00+00:00"
    )
    (candidate,) = _read(restored)["candidates"]
    assert candidate["symbol"] == "GOOG"
    assert candidate["financial_screening"]["growth"]["matched_paths"] == ["operating_recovery"]
    assert [row.instrument_id for row in saved.selection.result.rows if row.admits_research] == [
        candidate["instrument_id"]
    ]


def test_financial_match_can_publish_with_current_targets_observed_at_the_close(tmp_path):
    ready = _financial_input()
    late = replace(ready.technical, listing_received_at=ready.technical.closed_at)
    target = tmp_path / "runs.sqlite"
    assert _publish(target, replace(ready, technical=late)) == "published"
    saved = read_publication(path=target, market="US")
    assert saved is not None
    assert saved.generation.as_of == ready.technical.price_session


def test_later_operand_does_not_become_earlier_evidence(tmp_path):
    target = tmp_path / "runs.sqlite"
    assert _publish(target, _financial_input(future=True)) == "published"
    result = _read(target)
    assert not result["candidates"]
    assert result["financial_input_unresolved_count"] == 2


def test_mismatched_financial_cutoff_does_not_block_current_prices(tmp_path):
    ready = _financial_input()
    sec = replace(ready.financial.sec, cutoff=ready.technical.cutoff_at + timedelta(seconds=1))
    ready = replace(ready, financial=replace(ready.financial, sec=sec))
    path = tmp_path / "current-prices.sqlite"
    assert _publish(path, ready) == "published"
    saved = read_publication(path=path, market="US")
    assert saved is not None
    assert "financial" not in saved.generation.inputs
    assert saved.generation.as_of == ready.technical.price_session


@pytest.mark.parametrize(
    ("title", "within_cutoff", "expected_stock", "admitted"),
    [
        ("Preferred Stock", True, False, False),
        (
            "Redeemable Warrants, each whole warrant exercisable for one ordinary share",
            True,
            False,
            False,
        ),
        (
            "Units, each consisting of one ordinary share and one redeemable warrant",
            True,
            False,
            False,
        ),
        ("Preferred Stock", False, None, True),
        ("Unspecified security", True, None, True),
        ("Common Stock", True, True, True),
    ],
)
def test_ordinary_discovery_excludes_only_verified_non_common_while_keeping_technical_evidence(
    tmp_path, title, within_cutoff, expected_stock, admitted
):
    ready = _financial_input(future=not within_cutoff)
    first = ready.technical.rows[0]
    instrument = first.target.instrument_id
    mic, symbol = first.target.listing_key
    observed_stock = cover._observe(
        cover._capture(cover._row(title, symbol, "Nasdaq")), symbol=symbol, venue=mic
    ).common_stock
    measured = GeneratedModel(
        model_id="technical_analysis",
        subject=instrument,
        calculation_revision="fixture",
        payload={
            "market": "US",
            "primary_mic": mic,
            "ticker": symbol,
            "price_source": "alpaca_sip_daily_split",
        },
    )
    first = replace(
        first,
        technical=TechnicalDiscovery("matched", ready.technical.price_session.isoformat(), True),
        missing_current=False,
    )
    finance = replace(
        ready.financial,
        operands_by_instrument={
            instrument: replace(
                ready.financial.operands_by_instrument[instrument], common_stock=observed_stock
            )
        },
    )
    fixed = replace(
        ready,
        financial=finance,
        technical=replace(
            ready.technical, models=(measured,), rows=(first, *ready.technical.rows[1:])
        ),
    )
    path = tmp_path / "runs.sqlite"
    assert _publish(path, fixed) == "published"
    saved = read_publication(path=path, market="US")
    member = next(row for row in saved.selection.result.rows if row.instrument_id == instrument)
    assert instrument in saved.selection.universe_tickers
    assert member.technical_state == "matched"
    assert member.financial.common_stock is expected_stock
    assert member.admits_research is admitted

    discovery = _read(path)
    assert discovery["universe_count"] == 2
    assert discovery["technical_matched_count"] == 1
    assert discovery["financial_candidate_count"] == int(expected_stock is True)
    assert discovery["financial_input_unresolved_count"] == (2 if expected_stock is None else 1)
    assert discovery["matched_count"] == int(admitted)
    assert [entry["instrument_id"] for entry in discovery["candidates"]] == (
        [instrument] if admitted else []
    )
    for question in ("earning_power", "operating_recovery"):
        expected = (
            [instrument] if expected_stock is True and question == "operating_recovery" else []
        )
        assert [
            entry["instrument_id"] for entry in _read(path, question=question)["candidates"]
        ] == expected


def _with_price(ready, target, *, rebound=False):
    days = _DAYS[-21:]
    assert days[-1] == ready.technical.price_session
    civil = (days[0] + timedelta(days=n) for n in range((days[-1] - days[0]).days + 1))
    prices = (100, *((90,) * 19), 95) if rebound else (100,) * len(days)
    model = _technical_model(
        target.listing_key,
        target.instrument_id,
        [PriceBar(day, price, None) for day, price in zip(days, prices, strict=True)],
        price_calendar({day: day in days for day in civil}, as_of=days[-1]),
        0,
        starter=True,
    )
    decision = evaluate_us_technical_strategy(
        target.instrument_id, model=model, price_session=days[-1]
    )
    assert decision.state == ("matched" if rebound else "not_matched")
    rows = tuple(
        replace(r, technical=decision, missing_current=False) if r.target == target else r
        for r in ready.technical.rows
    )
    return replace(ready, technical=replace(ready.technical, models=(model,), rows=rows))


@pytest.mark.parametrize("rebound", [False, True])
def test_us_financial_only_reuses_the_same_selection_without_technical_matches(
    tmp_path, capsys, rebound
):
    ready = _financial_input()
    path = tmp_path / "runs.sqlite"
    priced = _with_price(ready, ready.technical.rows[0].target, rebound=rebound)
    assert _publish(path, priced) == "published"
    case = _read(path)
    (candidate,) = case["candidates"]
    assert case["financial_candidate_count"] == 1
    capsys.readouterr()
    status = main(
        [
            "selection-context",
            "--request",
            "Find financial leads not already found by price",
            "--market",
            "US",
            "--scope",
            "discover_new",
            "--runs-path",
            str(path),
            "--research-asof",
            case["research_as_of"],
            "--known-at",
            case["input_known_at"],
            "--screening-selection-id",
            case["screening_selection_id"],
            "--generation-id",
            case["generation_id"],
            "--discovery-question",
            "financial_only",
        ]
    )
    assert status == 0
    assert loads(capsys.readouterr().out) == {
        **case,
        "discovery_question": "financial_only",
        "matched_count": 0 if rebound else 1,
        "candidates": [] if rebound else [candidate],
    }


@pytest.mark.parametrize(("income", "has_current"), [((30, None), True), ((None, 10), False)])
def test_input_review_distinguishes_current_margin_from_missing_comparison(
    tmp_path, income, has_current
):
    ready = _financial_input(income=income)
    target = ready.technical.rows[0].target
    path = tmp_path / "runs.sqlite"
    assert _publish(path, _with_price(ready, target)) == "published"
    saved = read_publication(path=path, market="US")
    member = next(r for r in saved.selection.result.rows if r.instrument_id == target.instrument_id)
    assert member.financial.growth.state == "input_unresolved"
    assert not member.admits_research
    gaps = _read(path, question="input_gap")
    visible = next(r for r in gaps["subjects"] if r["instrument_id"] == target.instrument_id)
    reasons = visible["financial"]["growth"]["missing"]
    assert reasons == list(member.financial.growth.missing)
    assert "quarter_operating_margin_increase" in reasons
    assert ("quarter_operating_margin_observed" in reasons) is not has_current
    assert not visible["admits_research"]
    assert _read(path)["candidates"] == []


def test_input_review_distinguishes_unknown_margin_applicability_from_missing_amounts(tmp_path):
    ready = _financial_input()
    ((instrument, operand),) = ready.financial.operands_by_instrument.items()
    financial = replace(
        ready.financial,
        operands_by_instrument={instrument: replace(operand, operating_margin_applicable=None)},
    )
    path = tmp_path / "runs.sqlite"
    assert _publish(path, replace(ready, financial=financial)) == "published"
    gaps = _read(path, question="input_gap")
    row = next(r for r in gaps["subjects"] if r["instrument_id"] == instrument)
    reasons = row["financial"]["growth"]["missing"]
    reason = "operating_margin_applicability_unverified"
    assert reason in reasons
    assert "annual_quarter_basis" in reasons
    assert "quarter_operating_margin_increase" not in reasons
    assert "quarter_operating_margin_observed" not in reasons
    assert gaps["financial_coverage"]["reasons_with_model"][reason] == 1
    assert not row["admits_research"]
    assert _read(path)["candidates"] == []


def test_input_review_explains_a_financial_gap_even_with_a_price_without_admitting_it(tmp_path):
    ready = _financial_input()
    # The second class has a price and a negative technical result, but its
    # own SEC stock class was never confirmed; the first class cannot lend it proof.
    fixed = _with_price(ready, ready.technical.rows[1].target)
    path = tmp_path / "runs.sqlite"
    assert _publish(path, fixed) == "published"
    before = sha256(path.read_bytes()).digest()

    gaps = _read(path, question="input_gap")
    assert gaps["purpose"] == "screening_input_inspection"
    assert gaps["financial_screening_included"]
    assert gaps["financial_coverage"] == {
        "models_saved": 2,
        "models_missing": 0,
        "growth_states": {"research_candidate": 1, "input_unresolved": 1},
        "reasons_with_model": {"common_stock_unverified": 1},
        "reasons_without_model": {},
        "recovery_input_gaps": {},
    }
    assert gaps["subject_count"] == gaps["universe_count"] == 2
    assert "candidates" not in gaps
    has_gap, not_admitted = gaps["subjects"]
    assert has_gap["admits_research"]
    assert not has_gap["price_ready"]
    assert not_admitted["price_ready"]
    assert not not_admitted["admits_research"]
    assert not_admitted["technical_state"] == "not_matched"
    assert not_admitted["financial"]["growth"]["missing"] == ["common_stock_unverified"]
    normal = _read(path)
    assert "financial_coverage" not in normal
    assert [row["symbol"] for row in normal["candidates"]] == [has_gap["symbol"]]
    for key in ("generation_id", "screening_selection_id", "selection_sha256"):
        assert gaps[key] == normal[key]
    assert sha256(path.read_bytes()).digest() == before


@pytest.mark.parametrize(
    ("annual_cash", "total_cash", "priced_class", "margin_applicable", "expected_count", "prior"),
    [
        (True, (25, 14), 0, True, 1, 11),
        (True, (25, 0), 0, False, 1, -3),
        (True, (25, None), 0, None, 1, None),
        (True, (15, 14), 0, True, 0, None),
        (False, (25, 14), 0, True, 0, None),
        (True, (25, 14), 1, True, 0, None),
    ],
)
def test_reported_annual_cash_is_only_a_compact_us_input_inspection(
    tmp_path,
    capsys,
    annual_cash,
    total_cash,
    priced_class,
    margin_applicable,
    expected_count,
    prior,
):
    ready = _financial_input(
        annual_cash=annual_cash,
        total_cash=total_cash,
        supplemental=True,
        reported_shares=annual_cash and margin_applicable is True,
    )
    ((instrument, operand),) = ready.financial.operands_by_instrument.items()
    ready = replace(
        ready,
        financial=replace(
            ready.financial,
            operands_by_instrument={
                instrument: replace(operand, operating_margin_applicable=margin_applicable)
            },
        ),
    )
    ready = _with_price(ready, ready.technical.rows[priced_class].target)
    path = tmp_path / "runs.sqlite"
    assert _publish(path, ready) == "published"
    normal = _read(path)
    before = sha256(path.read_bytes()).digest()
    output = tmp_path / "annual-cash.json"
    capsys.readouterr()
    options = [
        "selection-context",
        "--request",
        "Inspect reported cash sources, not a candidate selection",
        "--market",
        "US",
        "--scope",
        "discover_new",
        "--runs-path",
        str(path),
        "--research-asof",
        normal["research_as_of"],
        "--known-at",
        normal["input_known_at"],
        "--screening-selection-id",
        normal["screening_selection_id"],
        "--generation-id",
        normal["generation_id"],
        "--discovery-question",
        "reported_cash_generation",
    ]
    assert main(options) == 3
    assert loads(capsys.readouterr().out)["status"] == "invalid_source"
    assert (
        main([*options, "--screening-page", "1", "--all-screening-rows", "--out", str(output)]) == 3
    )
    assert loads(capsys.readouterr().out)["status"] == "invalid_source"
    assert not output.exists()
    assert main([*options, "--all-screening-rows", "--out", str(output)]) == 0
    assert loads(capsys.readouterr().out)["exported_rows"] == expected_count
    view = loads(output.read_text())
    assert view["purpose"] == "screening_input_inspection"
    assert view["discovery_question"] == "reported_cash_generation"
    assert view["financial_screening_included"]
    assert view["reported_cash_inspection_scope"] == {
        "common_price_ready": int(priced_class == 0),
        "financial_models_read": int(priced_class == 0),
    }
    assert view["subject_count"] == len(view["subjects"]) == expected_count
    assert view["next_page"] is None
    assert "candidates" not in view
    for key in ("generation_id", "screening_selection_id", "selection_sha256", "price_session"):
        assert view[key] == normal[key]
    if expected_count:
        (subject,) = view["subjects"]
        assert subject["symbol"] == "GOOG"
        assert not subject["admits_research"]
        assert subject["financial"]["growth"]["missing"] == ["quarter_comparatives_missing"]
        assert subject["reported_technical_adjusted_close"] == {
            "status": "available",
            "expected_price_date": view["price_session"],
            "adjusted_close": 100,
            "price_date": view["price_session"],
            "price_source": "alpaca_sip_daily_split",
            "current_row_state": "priced",
            "price_basis": "price_adjusted_close",
            "price_unit": "USD_per_share",
            "adjustment_as_of": None,
            "read_semantics": "fixed_vendor_split_at_receipt_not_original_vintage",
            "unavailable_reason": None,
        }
        detail = subject["reported_annual_cash_generation"]
        assert detail["period_kind"] == "annual"
        assert detail["annual_source_role"] == "selected_annual"
        assert "latest_ytd" not in detail
        assert (detail["period_start"], detail["period_end"]) == ("2025-10-01", "2026-09-30")
        assert detail["amount_unit"] == "USD"
        assert detail["scope"] == "filing_entity"
        assert detail["source_doc_id"] == sec_fixture._filing().filing.accession
        assert detail["companyfacts_receipt_id"] == "cf:original"
        assert len(detail["companyfacts_body_sha256"]) == 64
        assert detail["operating_cash_flow"] == 25
        assert detail["capex_ppe_reported"] == 15
        assert detail["operating_cash_flow_after_ppe"] == 10
        assert detail["revenue_usd"] == 120
        assert detail["revenue_concept"] == "us-gaap:Revenues"
        assert detail["operating_margin_applicable"] is margin_applicable
        assert detail["issuer_capitalization_usd"] is None
        supplemental = detail["reported_supplemental_cash_facts"]
        assert supplemental["source_role"] == "selected_annual"
        assert {row["metric"] for row in supplemental["rows"]} == {
            "other_productive_assets_cash_paid",
            "software_development_cash_paid",
            "software_cash_paid",
            "lease_equipment_acquisition_cash_paid",
            "share_based_compensation_non_cash",
            "finance_lease_principal_paid",
            "noncontrolling_dividends_cash_paid",
            "preferred_dividends_cash_paid",
            "common_stock_repurchases_cash_paid",
            "common_stock_dividends_cash_paid",
            "long_term_debt_repayments_cash_paid",
            "long_term_debt_issuance_cash_received",
            "income_taxes_paid_net",
            "interest_paid_excluding_capitalized",
            "investment_purchase_cash_paid",
            "investment_sale_maturity_collection_cash_received",
        }
        preferred = next(
            row for row in supplemental["rows"] if row["metric"] == "preferred_dividends_cash_paid"
        )
        assert (preferred["current"]["amount"], preferred["prior"]["amount"]) == ("6", "7")
        assert preferred["current"]["filing"]["accession"] == detail["source_doc_id"]
        shares = detail["reported_common_shares"]
        if margin_applicable is True:
            assert shares["shares"] == 123_456_789
            assert shares["measurement_date"] == "2026-10-23"
            assert shares["filing"]["issuer_cik"] == sec_fixture._CIK
            assert shares["filing"]["accession"] == detail["source_doc_id"]
            assert shares["companyfacts_body_sha256"] == detail["companyfacts_body_sha256"]
        else:
            assert shares is None
        if prior is None:
            assert detail["prior"] is None
        else:
            assert detail["prior"]["operating_cash_flow_after_ppe"] == prior
            assert detail["prior"]["revenue_usd"] == 100
    after = _read(path)
    assert after["candidates"] == normal["candidates"]
    assert after["selection_sha256"] == normal["selection_sha256"]
    assert sha256(path.read_bytes()).digest() == before


@pytest.mark.parametrize(
    ("alteration", "reason"),
    [
        ("missing_model", "technical_model_missing"),
        ("missing_path", "price_path_missing"),
        ("wrong_date", "price_path_invalid"),
        ("stale_current", "price_path_invalid"),
        ("wrong_unit", "price_path_invalid"),
        ("wrong_basis", "price_path_invalid"),
        ("invented_adjustment_vintage", "price_path_invalid"),
        ("no_trade", "current_close_unavailable"),
        ("boolean_price", "price_path_invalid"),
        ("zero_price", "price_path_invalid"),
        ("wrong_identity", None),
    ],
)
def test_annual_cash_inspection_keeps_cash_when_fixed_adjusted_close_is_unavailable(
    tmp_path, mocker, alteration, reason
):
    ready = _financial_input(annual_cash=True, total_cash=(25, 14))
    target = ready.technical.rows[0].target
    ready = _with_price(ready, target)
    path = tmp_path / "runs.sqlite"
    assert _publish(path, ready) == "published"
    normal = _read(path)
    inputs = dict(
        path=path,
        as_of=ready.technical.price_session,
        known_at=datetime.now(UTC),
        generation_id=normal["generation_id"],
        selection_id=normal["screening_selection_id"],
        page=0,
        question="reported_cash_generation",
        all_rows=True,
    )
    before = read_us_discovery_context(**inputs)
    assert before["subject_count"] == 1
    assert before["subjects"][0]["reported_technical_adjusted_close"]["adjusted_close"] == 100

    # Simulate an incomplete or inconsistent constituent of the same saved generation.
    with closing(connect(path)) as conn, conn:
        key = (normal["generation_id"], target.instrument_id)
        if alteration == "missing_model":
            conn.execute(
                "DELETE FROM generated_model WHERE generation_id=? AND subject=? "
                "AND model_id='technical_analysis'",
                key,
            )
        else:
            (packed,) = conn.execute(
                "SELECT payload_gzip FROM generated_model WHERE generation_id=? AND subject=? "
                "AND model_id='technical_analysis'",
                key,
            ).fetchone()
            payload = loads(decompress(packed))
            price_path = payload["price_path"]
            if alteration == "missing_path":
                del payload["price_path"]
            elif alteration == "wrong_date":
                price_path["expected_price_date"] = "2026-01-01"
            elif alteration == "stale_current":
                price_path["latest_observed_price_date"] = "2026-01-01"
            elif alteration == "wrong_unit":
                payload["price_unit"] = "JPY_per_share"
            elif alteration == "wrong_basis":
                price_path["price_basis"] = "unadjusted_close"
            elif alteration == "invented_adjustment_vintage":
                price_path["adjustment_as_of"] = before["price_session"]
            elif alteration == "no_trade":
                price_path.update(
                    current_row_state="no_trade",
                    current_price=None,
                    freshness="missing_expected_close",
                )
            elif alteration == "boolean_price":
                price_path["current_price"] = True
            elif alteration == "zero_price":
                price_path["current_price"] = 0
            elif alteration == "wrong_identity":
                payload["price_source"] = "different_evidence"
            conn.execute(
                "UPDATE generated_model SET payload_gzip=? WHERE generation_id=? "
                "AND subject=? AND model_id='technical_analysis'",
                (compress(dumps(payload).encode(), mtime=0), *key),
            )
    saved = sha256(path.read_bytes()).digest()
    read_slice = mocker.spy(us_selection_context, "read_research_slice")
    if reason is None:
        with pytest.raises(ValueError, match="differs from its saved technical evidence"):
            read_us_discovery_context(**inputs)
    else:
        actual = read_us_discovery_context(**inputs)
        (subject,) = actual["subjects"]
        mark = subject.pop("reported_technical_adjusted_close")
        assert mark["status"] == "unavailable"
        assert mark["adjusted_close"] is None
        assert mark["price_date"] is None
        assert mark["expected_price_date"] == before["price_session"]
        assert mark["unavailable_reason"] == reason
        before["subjects"][0].pop("reported_technical_adjusted_close")
        assert actual == before
    assert read_slice.call_count == 1
    assert read_slice.call_args.kwargs["targets"] == (target.instrument_id,)
    assert read_slice.call_args.kwargs["stock_model_ids"] == ("technical_analysis",)
    assert sha256(path.read_bytes()).digest() == saved


@pytest.mark.parametrize(
    ("latest_cfo", "latest_ppe", "latest_after", "latest_sbc", "latest_acquisition"),
    [
        ((-5, 14), (None, 3), (None, 11), (21, 23), (0, 34_931_000)),
        ((None, 14), (12, 3), (None, 11), (0, -3), (None, 34_931_000)),
        ((None, 14), (None, 3), (None, 11), (None, 23), (0, None)),
        ((-5, 14), (3, 3), (-8, 11), (21, None), (642_900_000, 12_100_000)),
        (
            (7_170_000, 38_340_000),
            (4_364_000, 10_943_000),
            (2_806_000, 27_397_000),
            (2_464_000, 4_376_000),
            (642_900_000, None),
        ),
    ],
)
def test_preceding_annual_cash_query_keeps_negative_and_missing_latest_ytd_separate(
    tmp_path, latest_cfo, latest_ppe, latest_after, latest_sbc, latest_acquisition
):
    ready = _financial_input(
        preceding_cash=True,
        total_cash=latest_cfo,
        ppe_cash=latest_ppe,
        income=(None, 10),
        supplemental=True,
        supplemental_sbc=latest_sbc,
        latest_acquisition=latest_acquisition,
        reported_balance=True,
        reported_shares=True,
    )
    asset = ready.technical.rows[0].target
    ready = _with_price(ready, asset)
    issuer = ready.financial.sec.by_issuer[sec_fixture._CIK]
    assert issuer.preceding_annual_cash is not None
    # Every declared cash column must reach the preceding annual source in wire order.
    assert tuple(row.metric for row in issuer.preceding_annual_cash) == (
        "revenue",
        *(metric for metric, _ in SEC_CASH_COMPARISON_CONCEPTS),
    )
    baseline = replace(
        ready,
        financial=replace(
            ready.financial,
            sec=replace(
                ready.financial.sec,
                by_issuer={
                    issuer.issuer_cik: replace(
                        issuer,
                        preceding_annual_cash=None,
                        periodic=tuple(
                            row
                            for row in issuer.periodic
                            if not row.metric.endswith("_increase_decrease")
                            and row.metric != "business_acquisition_cash_paid_net_of_cash_acquired"
                        ),
                    )
                },
            ),
        ),
    )
    path, old_path = tmp_path / "runs.sqlite", tmp_path / "old.sqlite"
    assert _publish(path, ready) == _publish(old_path, baseline) == "published"
    normal, old = _read(path), _read(old_path)
    assert normal["financial_candidate_count"] == old["financial_candidate_count"] == 0
    assert normal["candidates"] == old["candidates"] == []
    before = sha256(path.read_bytes()).digest()
    view = read_us_discovery_context(
        path=path,
        as_of=ready.technical.price_session,
        known_at=datetime.now(UTC),
        generation_id=normal["generation_id"],
        selection_id=normal["screening_selection_id"],
        page=0,
        question="reported_cash_generation",
        all_rows=True,
    )
    (subject,) = view["subjects"]
    assert view["purpose"] == "screening_input_inspection"
    assert not subject["admits_research"]
    assert view["selection_sha256"] == normal["selection_sha256"]
    detail = subject["reported_annual_cash_generation"]
    assert detail["annual_source_role"] == "preceding_annual"
    assert detail["source_doc_id"] == f"{sec_fixture._CIK}-26-000099"
    assert (detail["period_start"], detail["period_end"]) == ("2025-01-01", "2025-12-31")
    assert detail["revenue_usd"] == 1200
    assert detail["operating_cash_flow_after_ppe"] == 10
    assert detail["prior"]["operating_cash_flow_after_ppe"] == 11
    latest = detail["latest_ytd"]
    assert latest["source_doc_id"] == issuer.periodic_accession
    assert latest["source_doc_id"] != detail["source_doc_id"]
    assert (latest["period_start"], latest["period_end"]) == ("2026-01-01", "2026-09-30")
    assert latest["operating_cash_flow"] == latest_cfo[0]
    assert latest["capex_ppe_reported"] == latest_ppe[0]
    assert latest["operating_cash_flow_after_ppe"] == latest_after[0]
    assert latest["prior"]["operating_cash_flow_after_ppe"] == latest_after[1]
    latest_supplemental = latest["reported_supplemental_cash_facts"]
    assert latest_supplemental["source_role"] == "selected_year_to_date"
    latest_rows = {row["metric"]: row for row in latest_supplemental["rows"]}
    assert list(latest_rows) == [
        "other_productive_assets_cash_paid",
        "software_development_cash_paid",
        "software_cash_paid",
        "lease_equipment_acquisition_cash_paid",
        "share_based_compensation_non_cash",
        "finance_lease_principal_paid",
        "noncontrolling_dividends_cash_paid",
        "preferred_dividends_cash_paid",
        "common_stock_repurchases_cash_paid",
        "common_stock_dividends_cash_paid",
        "long_term_debt_repayments_cash_paid",
        "long_term_debt_issuance_cash_received",
        "income_taxes_paid_net",
        "interest_paid_excluding_capitalized",
        "investment_purchase_cash_paid",
        "investment_sale_maturity_collection_cash_received",
        "accounts_receivable_increase_decrease",
        "inventories_increase_decrease",
        "trade_accounts_payable_increase_decrease",
        "accrued_liabilities_increase_decrease",
        "business_acquisition_cash_paid_net_of_cash_acquired",
    ]
    for metric, pair in {
        "other_productive_assets_cash_paid": (7, 5),
        "software_development_cash_paid": (2, 1),
        "software_cash_paid": (171, 164),
        "lease_equipment_acquisition_cash_paid": (4095, 5303),
        "share_based_compensation_non_cash": latest_sbc,
        "finance_lease_principal_paid": (4, 3),
        "noncontrolling_dividends_cash_paid": (5, 6),
        "preferred_dividends_cash_paid": (6, 7),
        "common_stock_repurchases_cash_paid": (11, 12),
        "common_stock_dividends_cash_paid": (0, 8),
        "long_term_debt_repayments_cash_paid": (17, 18),
        "long_term_debt_issuance_cash_received": (19, 0),
        "income_taxes_paid_net": (-4, 5),
        "interest_paid_excluding_capitalized": (0, 13),
        "investment_purchase_cash_paid": (31, 32),
        "investment_sale_maturity_collection_cash_received": (33, 0),
        "accounts_receivable_increase_decrease": (8, -3),
        "inventories_increase_decrease": (0, 9),
        "trade_accounts_payable_increase_decrease": (None, 11),
        "accrued_liabilities_increase_decrease": (4, -6),
        "business_acquisition_cash_paid_net_of_cash_acquired": latest_acquisition,
    }.items():
        row = latest_rows[metric]
        assert row["basis"] == "year_to_date"
        for label, amount, year in zip(("current", "prior"), pair, (2026, 2025), strict=True):
            fact = row[label]
            if amount is None:
                assert fact == "no_fact_for_scope"
                continue
            assert fact["amount"] == str(amount)
            assert fact["concept"] == dict(SEC_SUPPLEMENTAL_CASH_CONCEPTS)[metric]
            assert fact["filing"]["accession"] == latest["source_doc_id"]
            assert fact["period_start"] == f"{year}-01-01"
            assert fact["period_end"] == f"{year}-09-30"
            assert fact["companyfacts_body_sha256"] == latest["companyfacts_body_sha256"]
    assert latest["companyfacts_body_sha256"] == detail["companyfacts_body_sha256"]
    assert latest["filing_accepted_at"] > detail["filing_accepted_at"]
    assert latest["public_index_receipt_id"] != detail["public_index_receipt_id"]
    assert detail["issuer_capitalization_usd"] is None
    balance = detail["reported_balance_facts"]
    assert balance["filing"]["accession"] == issuer.periodic_accession
    assert balance["measurement_date"] == "2026-09-30"
    shares = detail["reported_common_shares"]
    assert shares["filing"]["accession"] == issuer.periodic_accession
    assert shares["measurement_date"] == "2026-10-23"
    supplemental = detail["reported_supplemental_cash_facts"]
    assert supplemental["source_role"] == "preceding_annual"
    # The query forwards every declared supplemental column from that same source.
    assert [row["metric"] for row in supplemental["rows"]] == [
        metric for metric, _ in SEC_SUPPLEMENTAL_CASH_CONCEPTS
    ]
    amounts = {row["metric"]: row["current"]["amount"] for row in supplemental["rows"]}
    for metric, amount in {
        "operating_cash_flow_continuing_operations": "100",
        "productive_assets_cash_paid": "24",
        "other_productive_assets_cash_paid": "101",
        "software_development_cash_paid": "2",
        "software_cash_paid": "367",
        "lease_equipment_acquisition_cash_paid": "7493",
        "share_based_compensation_non_cash": "21",
        "finance_lease_principal_paid": "1",
        "noncontrolling_dividends_cash_paid": "7",
        "preferred_dividends_cash_paid": "9",
        "common_stock_repurchases_cash_paid": "13",
        "common_stock_dividends_cash_paid": "15",
        "long_term_debt_repayments_cash_paid": "23",
        "long_term_debt_issuance_cash_received": "25",
        "income_taxes_paid_net": "27",
        "interest_paid_excluding_capitalized": "29",
        "investment_purchase_cash_paid": "31",
        "investment_sale_maturity_collection_cash_received": "33",
        "common_stock_issuance_cash_received": "115",
        "equity_issuance_or_sale_cash_received": "116",
        "accounts_receivable_increase_decrease": "10",
        "inventories_increase_decrease": "11",
        "trade_accounts_payable_increase_decrease": "12",
        "accrued_liabilities_increase_decrease": "13",
        "business_acquisition_cash_paid_net_of_cash_acquired": "38930000",
    }.items():
        assert amounts[metric] == amount
    for row in supplemental["rows"]:
        assert row["current"]["filing"]["accession"] == detail["source_doc_id"]
    acquisition = next(
        row
        for row in supplemental["rows"]
        if row["metric"] == "business_acquisition_cash_paid_net_of_cash_acquired"
    )
    assert acquisition["basis"] == "annual"
    assert acquisition["prior"]["amount"] == "6187000"
    assert acquisition["prior"]["filing"]["accession"] == detail["source_doc_id"]
    assert acquisition["prior"]["period_start"] == "2024-01-01"
    assert acquisition["prior"]["period_end"] == "2024-12-31"
    assert acquisition["prior"]["companyfacts_body_sha256"] == detail["companyfacts_body_sha256"]
    current_facts = {row.metric: row for row in issuer.periodic}
    assert current_facts["finance_lease_principal_paid"].current.amount == 4
    assert current_facts["noncontrolling_dividends_cash_paid"].current.amount == 5
    assert current_facts["preferred_dividends_cash_paid"].current.amount == 6
    assert current_facts["common_stock_repurchases_cash_paid"].current.amount == 11
    assert current_facts["common_stock_dividends_cash_paid"].current.amount == 0
    assert current_facts["long_term_debt_repayments_cash_paid"].current.amount == 17
    assert current_facts["long_term_debt_issuance_cash_received"].prior.amount == 0
    assert current_facts["income_taxes_paid_net"].current.amount == -4
    assert current_facts["interest_paid_excluding_capitalized"].current.amount == 0

    saved = read_publication(path=path, market="US")
    generation = read_generation(saved.selection.generation_id, path=path, market="US")
    model = generation.result("company_financials", asset.instrument_id)
    payload = loads(dumps(model.payload))
    notes = reported_issuer_cash_notes(payload)
    assert (
        notes["reported_preceding_annual_cash"]["reported_cash_after_ppe"]["source_doc_id"]
        == detail["source_doc_id"]
    )
    aggregate = next(
        row for row in supplemental["rows"] if row["metric"] == "productive_assets_cash_paid"
    )
    assert aggregate["prior"]["amount"] == "9"
    assert aggregate["current"]["concept"] == "us-gaap:PaymentsToAcquireProductiveAssets"
    annual_aggregate = notes["reported_preceding_annual_cash"][
        "reported_cash_after_productive_assets"
    ]
    assert annual_aggregate["operating_cash_flow_after_productive_assets"] == 1
    assert annual_aggregate["prior"]["operating_cash_flow_after_productive_assets"] == 5
    assert notes["reported_balance_facts"] == balance
    assert sha256(path.read_bytes()).digest() == before
    changed = loads(dumps(payload))
    latest_software = next(
        r
        for r in changed["issuer_observations"]["periodic"]
        if r["metric"] == "software_development_cash_paid"
    )
    latest_software["current"]["filing"]["accession"] = detail["source_doc_id"]
    mismatched = _reported_annual_cash_detail(changed, price_session=ready.technical.price_session)
    assert mismatched["reported_supplemental_cash_facts"] == supplemental
    actual_latest = mismatched["latest_ytd"]
    assert actual_latest.pop("reported_supplemental_cash_facts") == {
        "source_role": "selected_year_to_date",
        "rows": [
            r
            for r in latest_supplemental["rows"]
            if r["metric"] != "software_development_cash_paid"
        ],
    }
    assert actual_latest == {
        k: v for k, v in latest.items() if k != "reported_supplemental_cash_facts"
    }
    for field, value in (
        ("companyfacts_receipt_id", "different:receipt"),
        ("companyfacts_received_at", "2026-10-28T00:00:00Z"),
    ):
        changed = loads(dumps(payload))
        changed["issuer_observations"]["preceding_annual_cash"][0]["current"][field] = value
        assert (
            _reported_annual_cash_detail(changed, price_session=ready.technical.price_session)
            is None
        )


def test_us_annual_cash_inspection_keeps_exact_revenue_and_capitalization_basis(tmp_path):
    ready = _financial_input(annual_cash=True, total_cash=(25, 14))
    ready = _with_price(ready, ready.technical.rows[0].target)
    path = tmp_path / "runs.sqlite"
    assert _publish(path, ready) == "published"
    saved = read_publication(path=path, market="US")
    assert saved is not None
    generation = read_generation(saved.selection.generation_id, path=path, market="US")
    assert generation is not None
    model = generation.result("company_financials", ready.technical.rows[0].target.instrument_id)
    assert model is not None
    session = ready.technical.price_session
    original = model.payload
    good = _reported_annual_cash_detail(original, price_session=session)
    assert good is not None
    assert good["operating_cash_flow_after_ppe"] == 10

    for key, value in (
        ("companyfacts_receipt_id", "other:receipt"),
        ("companyfacts_received_at", "2026-10-28T00:00:00Z"),
        ("concept", "us-gaap:OperatingIncomeLoss"),
        ("period_start", "2025-10-02"),
        ("amount", "0"),
    ):
        changed = loads(dumps(original))
        revenue = next(
            r for r in changed["issuer_observations"]["periodic"] if r["metric"] == "revenue"
        )
        revenue["current"][key] = value
        assert _reported_annual_cash_detail(changed, price_session=session) is None

    changed = loads(dumps(original))
    revenue = next(
        r for r in changed["issuer_observations"]["periodic"] if r["metric"] == "revenue"
    )
    revenue["prior"]["companyfacts_receipt_id"] = "other:receipt"
    result = _reported_annual_cash_detail(changed, price_session=session)
    assert result["prior"]["operating_cash_flow_after_ppe"] == 11
    assert result["prior"]["revenue_usd"] is None

    changed = loads(dumps(original))
    capital = {
        "issuer_cik": sec_fixture._CIK,
        "price_session": session.isoformat(),
        "amount_usd": "1000",
    }
    changed["operands"]["capitalization"] = capital
    result = _reported_annual_cash_detail(changed, price_session=session)
    assert result["issuer_capitalization_usd"] == "1000"
    capital["price_session"] = (session - timedelta(days=1)).isoformat()
    result = _reported_annual_cash_detail(changed, price_session=session)
    assert result["issuer_capitalization_usd"] is None
    assert model.payload == original


@pytest.mark.parametrize("preceding", [False, True])
def test_reported_cash_scope_warning_preserves_raw_revenue_and_comparison(tmp_path, preceding):
    ready = _financial_input(
        annual_cash=not preceding,
        preceding_cash=preceding,
        continuing_cash=True,
        total_cash=(25, 14),
    )
    ready = _with_price(ready, ready.technical.rows[0].target)
    path = tmp_path / "runs.sqlite"
    assert _publish(path, ready) == "published"
    saved = read_publication(path=path, market="US")
    generation = read_generation(saved.selection.generation_id, path=path, market="US")
    model = generation.result("company_financials", ready.technical.rows[0].target.instrument_id)
    session = ready.technical.price_session
    original = model.payload
    field = "preceding_annual_cash" if preceding else "periodic"
    for current, prior, invalid, expected in (
        ("0", "-3", None, "当期・比較期"),
        ("25", "-3", None, "比較期"),
        ("0", "14", None, "当期"),
        ("25", "14", None, None),
        ("0", "14", "receipt", None),
        ("0", "14", "filing", None),
        ("0", "14", "date", None),
        ("0", "14", "row_period", None),
        ("0", "14", "missing", None),
        ("0", "14", "duplicate", None),
        ("25", "-3", "receipt", "比較期"),
    ):
        payload = loads(dumps(original))
        comparisons = payload["issuer_observations"][field]
        continuing = next(
            r for r in comparisons if r["metric"] == "operating_cash_flow_continuing_operations"
        )
        continuing["current"]["amount"] = current
        continuing["prior"]["amount"] = prior
        if invalid == "receipt":
            continuing["current"]["companyfacts_receipt_id"] = "other:receipt"
        elif invalid == "filing":
            continuing["current"]["filing"]["accession"] = "different"
        elif invalid == "date":
            continuing["current"]["period_start"] = "2025-10-02"
        elif invalid == "row_period":
            continuing["current_period"]["start"] = "2025-10-02"
        elif invalid == "missing":
            continuing["current"] = "no_fact_for_scope"
        elif invalid == "duplicate":
            comparisons.append(continuing)
        detail = _reported_annual_cash_detail(payload, price_session=session)
        # For a preceding annual pair, a changed source receipt/date also fails
        # that broader existing fiscal-source validation rather than creating data.
        if detail is None:
            assert preceding
            assert invalid in ("receipt", "filing", "date", "row_period")
            continue
        note = reported_issuer_cash_notes(payload)
        if preceding:
            note = note["reported_preceding_annual_cash"]
        note = note["reported_cash_after_ppe"]
        assert detail["interpretation"] == note["interpretation"]
        assert detail["operating_cash_flow"] == 25
        assert detail["capex_ppe_reported"] == 15
        assert detail["operating_cash_flow_after_ppe"] == 10
        assert detail["prior"]["operating_cash_flow"] == 14
        assert detail["prior"]["operating_cash_flow_after_ppe"] == 11
        assert detail["revenue_usd"] == (1200 if preceding else 120)
        if expected is None:
            assert "継続事業の営業CFは報告額が異なる" not in note["interpretation"]
        else:
            assert note["interpretation"].endswith(
                f"{expected}の発行体全体の営業CFと継続事業の営業CFは報告額が異なる。"
                "設備取得・売上と継続事業の範囲の一致は未確認であり、"
                "継続事業の設備取得後CFや対売上比とみなさない。"
            )
    assert model.payload == original


@pytest.mark.parametrize(
    ("preceding", "reason"),
    [
        (False, "no_fact_for_scope"),
        (True, "unmapped_concept_or_unit"),
        (False, "semantic_equivalence_unverified"),
        (True, "conflicting_amounts"),
    ],
)
def test_positive_annual_cash_does_not_require_resolved_revenue(tmp_path, preceding, reason):
    ready = _financial_input(
        annual_cash=not preceding,
        preceding_cash=preceding,
        total_cash=(25, 14),
        income=(None, 10),
    )
    target = ready.technical.rows[0].target
    ready = _with_price(ready, target)
    issuer = ready.financial.sec.by_issuer[sec_fixture._CIK]
    field = "preceding_annual_cash" if preceding else "periodic"
    rows = getattr(issuer, field)
    revenue = next(r for r in rows if r.metric == "revenue")
    current = revenue.current
    if reason in {"semantic_equivalence_unverified", "conflicting_amounts"}:
        alternative = replace(
            current,
            concept="us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax",
            amount=current.amount + int(reason == "conflicting_amounts"),
        )
        unavailable = SecRevenueAmbiguity((current, alternative))
    else:
        unavailable = reason
    changed = replace(
        issuer,
        **{
            field: tuple(
                replace(r, current=unavailable) if r.metric == "revenue" else r for r in rows
            )
        },
    )
    ready = replace(
        ready,
        financial=replace(
            ready.financial,
            sec=replace(
                ready.financial.sec,
                by_issuer={**ready.financial.sec.by_issuer, issuer.issuer_cik: changed},
            ),
        ),
    )
    path = tmp_path / "runs.sqlite"
    assert _publish(path, ready) == "published"
    before = sha256(path.read_bytes()).digest()
    normal = _read(path)
    view = read_us_discovery_context(
        path=path,
        as_of=ready.technical.price_session,
        known_at=datetime.now(UTC),
        generation_id=normal["generation_id"],
        selection_id=normal["screening_selection_id"],
        page=0,
        question="reported_cash_generation",
        all_rows=True,
    )
    (subject,) = view["subjects"]
    assert view["purpose"] == "screening_input_inspection"
    assert view["selection_sha256"] == normal["selection_sha256"]
    assert not subject["admits_research"]
    detail = subject["reported_annual_cash_generation"]
    assert detail["annual_source_role"] == ("preceding_annual" if preceding else "selected_annual")
    assert detail["operating_cash_flow"] == 25
    assert detail["capex_ppe_reported"] == 15
    assert detail["operating_cash_flow_after_ppe"] == 10
    assert detail["revenue_usd"] is detail["revenue_concept"] is None
    assert detail["revenue_unavailable_reason"] == reason
    assert detail["prior"]["operating_cash_flow_after_ppe"] == 11
    model = read_generation(normal["generation_id"], path=path, market="US").result(
        "company_financials", target.instrument_id
    )
    payload = loads(dumps(model.payload))
    paid = next(r for r in payload["issuer_observations"][field] if r["metric"] == "ppe_cash_paid")
    paid["current"]["companyfacts_receipt_id"] = "different:receipt"
    assert (
        _reported_annual_cash_detail(payload, price_session=ready.technical.price_session) is None
    )
    if isinstance(unavailable, SecRevenueAmbiguity):
        payload = loads(dumps(model.payload))
        raw = next(r for r in payload["issuer_observations"][field] if r["metric"] == "revenue")
        raw["current"]["candidates"][0]["companyfacts_receipt_id"] = "different:receipt"
        assert (
            _reported_annual_cash_detail(payload, price_session=ready.technical.price_session)
            is None
        )
    assert sha256(path.read_bytes()).digest() == before


def test_financial_coverage_distinguishes_the_same_gap_before_and_after_model_binding(tmp_path):
    ready = _financial_input()
    first, second = (row.target.instrument_id for row in ready.technical.rows)
    sec = ready.financial.sec
    (issuer,) = sec.by_issuer.values()
    bound = replace(
        sec,
        by_instrument={first: sec.by_instrument[first]},
        by_issuer={
            issuer.issuer_cik: replace(
                issuer,
                periodic="periodic_source_missing",
                periodic_accession=None,
                periodic_period_end=None,
            )
        },
        unbound={second: "periodic_source_missing"},
    )
    fixed = replace(ready, financial=replace(ready.financial, sec=bound))
    path = tmp_path / "runs.sqlite"
    assert _publish(path, fixed) == "published"
    bytes_before = sha256(path.read_bytes()).digest()
    expected = {
        "models_saved": 1,
        "models_missing": 1,
        "growth_states": {"input_unresolved": 2},
        "reasons_with_model": {"periodic_source_missing": 1},
        "reasons_without_model": {"periodic_source_missing": 1},
        "recovery_input_gaps": {},
    }
    for question in ("input_gap", "universe"):
        inspection = _read(path, question=question)
        assert inspection["financial_coverage"] == expected
        assert [row["admits_research"] for row in inspection["subjects"]] == [False, False]
    assert sha256(path.read_bytes()).digest() == bytes_before


@pytest.mark.parametrize("with_price", [False, True])
def test_recovery_gap_survives_missing_equity_without_counting_a_stock_twice(tmp_path, with_price):
    ready = _financial_input(income=(-5, -30))
    target = ready.technical.rows[0].target
    operand = ready.financial.operands_by_instrument[target.instrument_id]
    operands = {target.instrument_id: replace(operand, equity=None)}
    ready = replace(ready, financial=replace(ready.financial, operands_by_instrument=operands))
    path = tmp_path / "runs.sqlite"
    assert _publish(path, _with_price(ready, target) if with_price else ready) == "published"

    gaps = _read(path, question="input_gap")
    row = next(r for r in gaps["subjects"] if r["instrument_id"] == target.instrument_id)
    assert "positive_net_assets" in row["financial"]["growth"]["missing"]
    reason = "issuer_capitalization_unverified"
    assert row["financial"].get("recovery_input_gap") == (reason if with_price else None)
    assert gaps["financial_coverage"]["recovery_input_gaps"] == ({reason: 1} if with_price else {})
    normal = _read(path)
    assert normal["financial_input_unresolved_count"] == gaps["subject_count"] == 2
    assert normal["financial_candidate_count"] == int(with_price)
    assert row["admits_research"] is with_price
    if with_price:
        assert (
            Decimal(row["financial"]["operating_recovery"]["operating_income_improvement_usd"])
            == 25
        )
        (candidate,) = normal["candidates"]
        assert candidate["instrument_id"] == target.instrument_id
        assert candidate["financial_model"]["payload"]["operands"]["capitalization"] is None
        assert candidate["financial_screening"] == row["financial"]
    else:
        assert row["financial"]["operating_recovery"] is None
        assert normal["candidates"] == []


@pytest.mark.parametrize(
    ("common_stock", "income", "with_price", "gap"),
    [
        (True, (-5, -30), True, True),
        (True, (-30, -5), True, False),
        (False, (-5, -30), True, False),
        (False, (-5, -30), False, False),
    ],
    ids=["loss-narrows", "loss-widens", "non-common-class", "non-common-missing-quote"],
)
def test_recovery_admits_only_actual_improvement_with_price_and_keeps_cap_gap(
    tmp_path, common_stock, income, with_price, gap
):
    # No issuer cap, negative equity, no technical candidate.
    # Only the common stock whose observed loss narrows and margin grows warrants follow-up.
    ready = _financial_input(income=income)
    target = ready.technical.rows[0].target
    operand = ready.financial.operands_by_instrument[target.instrument_id]
    operand = replace(
        operand, common_stock=common_stock, equity=replace(operand.equity, amount_usd=Decimal(-1))
    )
    ready = replace(
        ready,
        financial=replace(ready.financial, operands_by_instrument={target.instrument_id: operand}),
    )
    path = tmp_path / "runs.sqlite"
    assert _publish(path, _with_price(ready, target) if with_price else ready) == "published"
    inspected = _read(path, question="universe")
    coverage = inspected["financial_coverage"]
    assert coverage["growth_states"] == {"not_selected": 1, "input_unresolved": 1}
    assert coverage["recovery_input_gaps"] == (
        {"issuer_capitalization_unverified": 1} if gap else {}
    )
    row = next(r for r in inspected["subjects"] if r["instrument_id"] == target.instrument_id)
    assert row["price_ready"] is with_price
    assert row["technical_state"] == ("not_matched" if with_price else "unavailable")
    assert row["financial"]["growth"] == {
        "state": "not_selected",
        "matched_paths": [],
        "missing": [],
    }
    recovery = row["financial"]["operating_recovery"]
    if gap:
        assert Decimal(recovery["operating_income_improvement_usd"]) == 25
        assert Decimal(recovery["operating_margin_improvement"]) > 0
        assert set(recovery) == {"operating_income_improvement_usd", "operating_margin_improvement"}
    else:
        assert recovery is None
    assert row["financial"].get("recovery_input_gap") == (
        "issuer_capitalization_unverified" if gap else None
    )
    assert row["admits_research"] is gap
    assert (row in _read(path, question="input_gap")["subjects"]) is (gap or not with_price)
    normal = _read(path)
    assert _read(path, question="operating_recovery")["candidates"] == normal["candidates"]
    assert normal["financial_candidate_count"] == len(normal["candidates"]) == int(gap)
    if gap:
        (candidate,) = normal["candidates"]
        assert candidate["instrument_id"] == target.instrument_id
        assert candidate["financial_model"]["payload"]["operands"]["capitalization"] is None
    # The other class always lacks its own common-stock evidence. Count this
    # additional class only when its independent recovery path lacks a price denominator.
    assert normal["financial_input_unresolved_count"] == 1 + int(gap)


def test_growth_reaches_research_without_turning_a_deficit_into_an_issuer_price(tmp_path):
    ready = _financial_input()
    ((instrument, operand),) = ready.financial.operands_by_instrument.items()
    end = operand.equity.period_end
    operand = replace(
        operand,
        equity=replace(operand.equity, amount_usd=Decimal(-1)),
        annual=USTTMOperatingIncome(
            operand.issuer_cik, SecReportedDuration(end - timedelta(days=363), end), Decimal(90)
        ),
    )
    financial = replace(ready.financial, operands_by_instrument={instrument: operand})
    path = tmp_path / "runs.sqlite"
    target = ready.technical.rows[0].target
    assert _publish(path, _with_price(replace(ready, financial=financial), target)) == "published"
    (candidate,) = _read(path, question="earning_power")["candidates"]
    assert candidate["technical_state"] == "not_matched"
    assert candidate["instrument_id"] == instrument
    assert candidate["financial_screening"]["growth"]["matched_paths"] == ["profit_growth"]
    assert candidate["financial_screening"]["operating_recovery"] is None
    assert not candidate["financial_screening"].get("recovery_input_gap")
    amounts = candidate["financial_model"]["payload"]["operands"]
    assert amounts["equity"]["amount_usd"] == "-1"
    assert amounts["capitalization"] is None
    assert _read(path, question="operating_recovery")["candidates"] == []


@pytest.mark.parametrize("later", [False, True], ids=["preclose", "postclose"])
def test_published_input_gap_compares_release_clock_against_the_actual_short_close(tmp_path, later):
    published_at = sec_fixture._CLOSE + timedelta(minutes=10 if later else -10)
    # 赤字縮小に絞る。増収・黒字なら時価比較とは別に増益の調査対象になりうる。
    ready = _financial_input(published_at=published_at, income=(-5, -30))
    target = ready.technical.rows[0].target
    instrument = target.instrument_id
    operand = ready.financial.operands_by_instrument[instrument]
    path = tmp_path / "positive-growth.sqlite"
    assert _publish(path, _with_price(ready, target)) == "published"
    (growth,) = _read(path)["candidates"]
    assert growth["instrument_id"] == instrument
    assert growth["financial_screening"]["growth"]["state"] == "research_candidate"

    # The same proven timing is relevant to economic recovery only if it can
    # compare with the price; growth without a price cannot supply that proof.
    ready = replace(
        ready,
        financial=replace(
            ready.financial,
            operands_by_instrument={
                instrument: replace(operand, equity=replace(operand.equity, amount_usd=Decimal(-1)))
            },
        ),
    )
    negative = tmp_path / "growth-not-selected.sqlite"
    assert _publish(negative, _with_price(ready, target)) == "published"
    rows = _read(negative, question="input_gap")["subjects"]
    missing_cap = tuple(item for item in rows if item["instrument_id"] == instrument)
    if later:
        assert not missing_cap
    else:
        (member,) = missing_cap
        assert member["financial"]["recovery_input_gap"] == "issuer_capitalization_unverified"
    assert len(_read(negative)["candidates"]) == int(not later)


@pytest.mark.parametrize(
    ("reason", "rebound", "corrupt"),
    [
        ("remove_required_financial", True, True),
        ("replace_optional_technical", False, True),
        ("technical_only", True, False),
        ("financial_only", False, False),
    ],
)
def test_cli_verifies_saved_candidate_models(tmp_path, capsys, mocker, reason, rebound, corrupt):
    ready = _financial_input()
    target = ready.technical.rows[0].target
    if reason == "technical_only":
        ready = replace(ready, financial=None)
    if reason != "financial_only":
        ready = _with_price(ready, target, rebound=rebound)
    writer, restored = tmp_path / "writer.sqlite", tmp_path / "restored.sqlite"
    assert _publish(writer, ready) == "published"
    source = _read(writer)
    (expected,) = source["candidates"]
    assert expected["instrument_id"] == target.instrument_id
    assert expected["technical_state"] == ready.technical.rows[0].technical.state
    assert (expected["technical_model"] is not None) is (reason != "financial_only")
    assert (expected.get("financial_model") is not None) is (reason != "technical_only")

    create_snapshot(writer, restored, compact=True)
    # Reopen the same index and clock after a constituent model went missing
    # or differed. The selection fingerprint alone cannot prove its models.
    if corrupt:
        with closing(connect(restored)) as conn, conn:
            key = (source["generation_id"], target.instrument_id)
            if reason == "remove_required_financial":
                conn.execute(
                    "DELETE FROM generated_model WHERE generation_id=? AND subject=? "
                    "AND model_id='company_financials'",
                    key,
                )
            else:
                (packed,) = conn.execute(
                    "SELECT payload_gzip FROM generated_model WHERE generation_id=? AND subject=? "
                    "AND model_id='technical_analysis'",
                    key,
                ).fetchone()
                model_payload = loads(decompress(packed))
                model_payload["price_source"] = "different_evidence"
                conn.execute(
                    "UPDATE generated_model SET payload_gzip=? WHERE generation_id=? "
                    "AND subject=? AND model_id='technical_analysis'",
                    (compress(dumps(model_payload).encode(), mtime=0), *key),
                )

    evidence_cutoff = datetime.now(UTC)
    # 同じ読取中に、1社の根拠のために全銘柄の対象計画を再展開しない。
    plan = mocker.spy(GenerationMetadata, "model_validate_json")
    capsys.readouterr()
    status = main(
        [
            "selection-context",
            "--request",
            "Inspect a fixed candidate",
            "--market",
            "US",
            "--scope",
            "discover_new",
            "--runs-path",
            str(restored),
            "--screening-selection-id",
            source["screening_selection_id"],
            "--known-at",
            evidence_cutoff.isoformat(),
        ],
        now=evidence_cutoff,
    )
    assert plan.call_count == 1
    if not corrupt:
        assert status == 0
        assert loads(capsys.readouterr().out)["candidates"] == [expected]
    else:
        assert status == 3
        assert loads(capsys.readouterr().out)["status"] == "invalid_source"


@pytest.mark.parametrize("from_prepared", [False, True], ids=["new", "saved"])
@pytest.mark.parametrize("field", ["reference", "annual", "equity", "capitalization"])
def test_issuer_amounts_must_belong_to_the_exact_sec_financial_input(from_prepared, field):
    ready = _financial_input()
    ((instrument, operand),) = ready.financial.operands_by_instrument.items()
    issuer = operand.issuer_cik
    end = operand.equity.period_end
    ytd_next = end + timedelta(days=1)
    period = SecReportedDuration(ytd_next.replace(year=ytd_next.year - 1), end)
    operand = replace(
        operand,
        annual=USTTMOperatingIncome(issuer, period, Decimal(30)),
        capitalization=USIssuerCapitalization(issuer, ready.technical.price_session, Decimal(500)),
    )
    financial = replace(ready.financial, operands_by_instrument={instrument: operand})
    value = "fixture:other-sec-inputs" if field == "reference" else "0000000001"
    problem = "fixed SEC source" if field == "reference" else "different issuer"

    if not from_prepared:
        altered = (
            value if field == "reference" else replace(getattr(operand, field), issuer_cik=value)
        )
        with pytest.raises(ValueError, match=problem):
            replace(
                financial, operands_by_instrument={instrument: replace(operand, **{field: altered})}
            )
        return

    packet = PreparedUSFinancial(
        split_sha256=ready.sha256,
        raw_day_sha256=ready.raw_sha256,
        raw_scope_sha256="d" * 64,
        split_cutoff=ready.technical.cutoff_at,
        prepared_at=financial.sec.cutoff,
        financial=financial,
    )
    assert PreparedUSFinancial.model_validate_json(packet.model_dump_json()).financial == financial
    body = packet.model_dump(mode="json")
    saved = body["financial"]["operands_by_instrument"][instrument]
    if field == "reference":
        saved[field] = value
    else:
        saved[field]["issuer_cik"] = value
    with pytest.raises(ValueError, match=problem):
        PreparedUSFinancial.model_validate_json(dumps(body), strict=True)
