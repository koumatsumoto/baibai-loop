"""公開実原本と有限反例。外部取得・本番storeの更新は行わない。"""

import hashlib
import json
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from decimal import Context, localcontext

import pytest
from tests.helpers.edinet_comparisons import (
    ASOF,
    FIXTURES,
    archive,
    metadata,
)
from tests.helpers.edinet_documents import store_edinet_documents
from tests.helpers.financial_documents import canonical_financial_document
from tests.helpers.model_generation import fixture_plan

from baibai_engine.data_collection.providers.edinet.archives import retain_source_archive
from baibai_engine.investment_judgment.workflow.generated_inputs import project_generated_inputs
from baibai_engine.machine_analysis.generation.contracts import InputSnapshot, ModelInputSlice
from baibai_engine.machine_analysis.generation.financial_models import (
    generate_financial_and_price_models,
)
from baibai_engine.machine_analysis.models.company_financials.metrics.models import (
    DEFAULT_TTM_RULES,
)
from baibai_engine.machine_analysis.models.company_financials.reported_comparisons import (
    reported_filing_comparisons,
)
from baibai_engine.machine_analysis.models.company_growth.models import CompanyGrowth, InputRelease
from baibai_engine.machine_analysis.observations.financials.edinet_comparison_models import REVISION
from baibai_engine.machine_analysis.observations.financials.edinet_comparison_reader import (
    read_comparison_population,
)
from baibai_engine.machine_analysis.observations.financials.edinet_comparisons import (
    extract_comparisons,
    reusable_comparison_seed,
)
from baibai_engine.machine_analysis.observations.financials.pdf_statements import PdfStatement
from baibai_engine.storage.sqlite.source_cache.schema import open_connection

RELEASE = InputRelease(release_id="synthetic-comparisons", manifest_sha256="a" * 64)


def extract(doc="S100YRSR", **kwargs):
    row = metadata(doc)
    return extract_comparisons(
        content=archive(doc, **kwargs),
        ticker=row["secCode"][:-1],
        doc_id=doc,
        submitted=row["submitDateTime"],
        document_type=row["docTypeCode"],
    )


def seed(path, doc="S100YRSR"):
    row = metadata(doc)
    day = date.fromisoformat(row["submitDateTime"][:10])
    store_edinet_documents(path, day, [row], response_json=json.dumps({"results": [row]}))
    with closing(open_connection(path)) as connection:
        retain_source_archive(connection, doc, 1, archive(doc), stored_on=ASOF)
    return row


@pytest.mark.parametrize(
    ("doc", "metric", "prior", "current", "start", "end", "precision"),
    [
        ("S100YRSR", "sales", "3126231000", "3525761000", "2024-05-01", "2025-04-30", "-3"),
        (
            "S100YRSR",
            "operating_profit",
            "1232568000",
            "1500178000",
            "2024-05-01",
            "2025-04-30",
            "-3",
        ),
        ("S100YV6Y", "sales", "1048867000000", "1000495000000", "2025-01-01", "2025-06-30", "-6"),
        (
            "S100YV6Y",
            "operating_profit",
            "616882000000",
            "618713000000",
            "2025-01-01",
            "2025-06-30",
            "-6",
        ),
        (
            "S100YV6Y",
            "parent_profit",
            "223527000000",
            "263147000000",
            "2025-01-01",
            "2025-06-30",
            "-6",
        ),
    ],
)
def test_native_pairs_keep_precision_period_scope_and_locator(
    doc, metric, prior, current, start, end, precision
):
    result = extract(doc)
    assert result.reason is None
    pair = next(p for p in result.pairs if p.metric == metric)
    assert pair.reason is None
    assert pair.comparative.amount == prior
    assert pair.current.amount == current
    assert (pair.comparative.period_start.isoformat(), pair.comparative.period_end.isoformat()) == (
        start,
        end,
    )
    assert pair.current.decimals == pair.comparative.decimals == precision
    assert pair.comparative.currency == "JPY"
    assert pair.comparative.presentation_role.endswith("StatementOfProfitOrLossIFRS")
    assert pair.comparative.locators
    assert result.source_sha256 == hashlib.sha256(archive(doc)).hexdigest()
    assert result.source_submit_datetime.utcoffset() == timedelta(hours=9)
    if doc == "S100YRSR":
        assert result.statement_basis == "nonconsolidated"
        assert not any(p.metric == "parent_profit" for p in result.pairs)
    else:
        assert result.statement_basis == "consolidated"
        assert pair.current.period_end == date(2026, 6, 30)
        assert metadata(doc)["periodEnd"] == "2026-12-31"


@pytest.mark.parametrize(
    ("replace", "reason"),
    [
        ({b">IFRS<": b">JP<"}, "comparison_accounting_standard_unsupported"),
        ({b">IFRS<": b">unknown<"}, "comparison_accounting_standard_unsupported"),
        (
            {b"<xbrli:endDate>2025-04-30": b"<xbrli:endDate>2025-03-31"},
            "comparison_periods_incomparable",
        ),
    ],
)
def test_unknown_or_changed_native_contract_is_not_inferred(replace, reason):
    assert extract(replace=replace).reason == reason


def test_q1_is_not_inferred_from_supported_annual_source():
    row = metadata()
    result = extract_comparisons(
        content=archive(),
        ticker="436A",
        doc_id="S100YRSR",
        submitted=row["submitDateTime"],
        document_type="140",
    )
    assert result.reason == "comparison_document_type_unsupported"
    assert not result.pairs


def _operating_profit_fact(value: str) -> bytes:
    original = (FIXTURES / "S100YRSR.xbrl").read_bytes()
    ending = f">{value}</jpigp_cor:OperatingProfitLossIFRS>".encode()
    stop = original.index(ending) + len(ending)
    start = original.rindex(b"<jpigp_cor:OperatingProfitLossIFRS", 0, stop)
    return original[start:stop]


def test_unrelated_context_and_namespace_do_not_add_an_operating_fact():
    baseline = extract()
    fact = _operating_profit_fact("1232568000")
    unrelated_context = fact.replace(
        b"Prior1YearDuration_NonConsolidatedMember", b"FilingDateInstant"
    )
    unrelated_namespace = fact.replace(b"jpigp_cor:", b"jppfs_cor:")
    end = b"</xbrli:xbrl>"
    result = extract(replace={end: unrelated_context + unrelated_namespace + end})

    assert result.reason is None
    assert result.pairs == baseline.pairs
    assert result.source_sha256 != baseline.source_sha256


@pytest.mark.parametrize(
    ("reported", "missing", "observed", "unchanged"),
    [
        ("1232568000", "comparative", "current", "1500178000"),
        ("1500178000", "current", "comparative", "1232568000"),
    ],
)
def test_a_conflicting_column_leaves_the_other_operand_and_sales_observed(
    reported, missing, observed, unchanged
):
    fact = _operating_profit_fact(reported)
    conflict = fact.replace(reported.encode(), str(int(reported) + 1).encode())
    result = extract(replace={fact: fact + conflict})
    pairs = {p.metric: p for p in result.pairs}
    operating = pairs["operating_profit"]
    assert operating.reason == "comparison_fact_conflict"
    assert getattr(operating, missing) is None
    assert getattr(operating, observed).amount == unchanged
    assert pairs["sales"].current.amount == "3525761000"
    assert pairs["sales"].comparative.amount == "3126231000"
    (report,) = reported_filing_comparisons((result,), ticker=result.ticker, as_of=ASOF)
    assert [change.metric for change in report.changes] == ["sales"]
    assert reusable_comparison_seed(result.model_dump(mode="json")) == result


@pytest.mark.parametrize(
    ("first", "equivalent"),
    [("1232568000", "1232568000.0"), ("0", "-0.00")],
)
def test_equivalent_decimal_spellings_keep_source_amount_and_all_locations(first, equivalent):
    fact = _operating_profit_fact("1232568000")
    repeated = fact.replace(b"1232568000", first.encode()) + fact.replace(
        b"1232568000", equivalent.encode()
    )
    result = extract(replace={fact: repeated})
    pair = next(pair for pair in result.pairs if pair.metric == "operating_profit")
    assert pair.reason is None
    assert pair.current.amount == "1500178000"
    assert pair.comparative.amount == first
    assert len(pair.comparative.locators) == 2
    assert reusable_comparison_seed(result.model_dump(mode="json")) == result
    if first == "0":
        (report,) = reported_filing_comparisons((result,), ticker=result.ticker, as_of=ASOF)
        with localcontext(Context(prec=6)):
            assert reported_filing_comparisons((result,), ticker=result.ticker, as_of=ASOF) == (
                report,
            )
        change = next(change for change in report.changes if change.metric == "operating_profit")
        assert change.from_value == 0
        assert change.difference == 1500178000
        assert change.rate is None
        assert change.reason == "nonpositive_base"


def test_equal_amounts_do_not_resolve_conflicting_reported_precision():
    fact = _operating_profit_fact("1232568000")
    modified = fact.replace(b'decimals="-3"', b'decimals="-2"')
    result = extract(replace={fact: fact + modified})
    pair = next(pair for pair in result.pairs if pair.metric == "operating_profit")
    assert pair.reason == "comparison_fact_conflict"
    assert pair.comparative is None
    assert pair.current.amount == "1500178000"


@pytest.mark.parametrize("conflicting_measure", [b"iso4217:USD", b"xbrli:pure"])
def test_ambiguous_unit_does_not_hide_unrelated_comparison(conflicting_measure):
    original_unit = b'<xbrli:unit id="JPY">'

    def unit(measure):
        return (
            b'<xbrli:unit id="competing"><xbrli:measure>'
            + measure
            + b"</xbrli:measure></xbrli:unit>\n  "
        )

    result = extract(
        replace={
            original_unit: unit(conflicting_measure) + unit(b"iso4217:JPY") + original_unit,
            b'unitRef="JPY">1232568000': b'unitRef="competing">1232568000',
        }
    )
    pairs = {pair.metric: pair for pair in result.pairs}
    assert pairs["operating_profit"].reason == "comparison_currency_unsupported"
    assert pairs["operating_profit"].comparative is None
    assert pairs["operating_profit"].current.amount == "1500178000"
    assert pairs["sales"].reason is None
    assert pairs["sales"].current.amount == "3525761000"
    assert pairs["sales"].comparative.amount == "3126231000"


def test_receipt_reader_obeys_publication_clock_and_preserves_bytes(tmp_path):
    path = tmp_path / "market.sqlite"
    row = seed(path)
    published = datetime.fromisoformat(row["submitDateTime"]).replace(
        tzinfo=extract().source_submit_datetime.tzinfo
    )
    with closing(open_connection(path)) as connection:
        assert (
            read_comparison_population(connection, as_of=published.date() - timedelta(days=1)) == {}
        )
        assert (
            read_comparison_population(
                connection, as_of=ASOF, known_at=published - timedelta(seconds=1)
            )
            == {}
        )
        result = read_comparison_population(connection, as_of=ASOF, known_at=published)["436A"]
        assert result[0].pairs[0].comparative.amount == "3126231000"
        assert (
            bytes(
                connection.execute("SELECT zip_content FROM edinet_source_archives").fetchone()[0]
            )
            == archive()
        )


def test_unrelated_orphan_event_does_not_remove_annual_comparison(tmp_path):
    path = tmp_path / "market.sqlite"
    seed(path)
    event = {
        "seqNumber": 1,
        "docID": "S100OTHER",
        "secCode": "436A0",
        "docTypeCode": "350",
        "docInfoEditStatus": "1",
    }
    store_edinet_documents(
        path, date(2026, 7, 25), [event], response_json=json.dumps({"results": [event]})
    )
    with closing(open_connection(path)) as connection:
        assert read_comparison_population(connection, as_of=ASOF)["436A"][0].reason is None


@pytest.mark.parametrize("clear_code", [False, True])
def test_native_sparse_edit_preserves_omission_and_explicit_null(tmp_path, clear_code):
    path = tmp_path / "market.sqlite"
    seed(path)
    event = {"seqNumber": 1, "docID": "S100YRSR", "docInfoEditStatus": "1"}
    if clear_code:
        event["secCode"] = None
    store_edinet_documents(
        path,
        date(2026, 7, 25),
        [event],
        response_json=json.dumps({"results": [event]}),
    )
    with closing(open_connection(path)) as connection:
        result = read_comparison_population(connection, as_of=ASOF)
    if clear_code:
        assert result == {}
    else:
        assert result["436A"][0].pairs[0].comparative.amount == "3126231000"


def test_unreceived_correction_remains_a_separate_vintage(tmp_path):
    path = tmp_path / "market.sqlite"
    row = seed(path)
    correction = {
        **row,
        "docID": "S100FIX",
        "docTypeCode": "130",
        "parentDocID": row["docID"],
        "submitDateTime": "2026-07-25 15:31",
    }
    store_edinet_documents(path, date(2026, 7, 25), [correction])
    with closing(open_connection(path)) as connection:
        result = read_comparison_population(connection, as_of=ASOF)["436A"]
    assert [r.source_doc_id for r in result] == ["S100YRSR", "S100FIX"]
    assert result[0].reason is None
    assert result[1].reason == "comparison_archive_not_received"
    assert not result[1].pairs


def test_financial_model_owns_native_comparison_without_rewriting_jquants_or_ttm():
    native = extract()
    raw = {
        "Code": "436A0",
        "DiscDate": "2025-07-24",
        "DiscNo": "synthetic-jp",
        "DocType": "FYFinancialStatements_NonConsolidated_JP",
        "CurPerType": "FY",
        "CurPerSt": "2024-05-01",
        "CurPerEn": "2025-04-30",
        "CurFYEn": "2025-04-30",
        "Sales": "3000000000",
        "OP": "1000000000",
    }
    document = canonical_financial_document(raw)
    old = document.document_payload
    kwargs = dict(
        ticker="436A",
        documents=[document],
        adjusted_bars=(),
        adjustment_events=(),
        trading_dates=(),
        expected_price_date=None,
        sector=None,
        as_of=ASOF,
        input_release=RELEASE,
        ttm_rules=DEFAULT_TTM_RULES,
    )
    baseline = generate_financial_and_price_models(**kwargs)
    changed = generate_financial_and_price_models(**kwargs, comparisons=[native])
    comparison = changed[0].payload["financial"]["reported_comparisons"][0]
    assert comparison["changes"][1]["difference"] == 267610000
    assert comparison["read_semantics"] == "each_document_vintage_not_latest_or_ttm"
    assert "reported_comparisons" not in changed[1].payload
    assert changed[0].payload["earnings_price"] == baseline[0].payload["earnings_price"]
    assert changed[1].payload["periods"] == baseline[1].payload["periods"]
    assert changed[1].payload["changes"] == baseline[1].payload["changes"]
    assert document.document_payload == old
    # The current financial owner carries the filing, not the growth contract.
    assert "reported_comparisons" not in CompanyGrowth.model_fields
    filtered = generate_financial_and_price_models(
        **kwargs, comparisons=[native], growth_start=date(2026, 8, 1)
    )
    assert filtered[0].payload == changed[0].payload


def test_filing_only_evidence_is_not_a_growth_series_or_available_before_submission():
    native = extract()
    kwargs = dict(
        ticker=native.ticker,
        documents=(),
        adjusted_bars=(),
        adjustment_events=(),
        trading_dates=(),
        expected_price_date=None,
        sector=None,
        input_release=RELEASE,
        ttm_rules=DEFAULT_TTM_RULES,
        comparisons=(native,),
    )
    early = generate_financial_and_price_models(**kwargs, as_of=date(2026, 7, 23))
    assert "reported_comparisons" not in early[0].payload["financial"]
    assert "edinet-comparisons" not in early[0].calculation_revision
    after = generate_financial_and_price_models(**kwargs, as_of=ASOF)
    assert "edinet-comparisons-v2" in after[0].calculation_revision
    saved = after[0].payload["financial"]["reported_comparisons"]
    assert [filing["observation"] for filing in saved] == [native.model_dump(mode="json")]
    assert saved[0]["changes"]

    # 同じ発行体のPDFが数値を補わない場合も、二つの出典と版を同時に残す。
    pdf = PdfStatement(
        ticker=native.ticker,
        disclosure_number="synthetic",
        source_url="synthetic:pdf",
        source_sha256=hashlib.sha256(b"synthetic-pdf").hexdigest(),
        bundle_id="synthetic",
        resource_name="pdf:synthetic",
        received_at=datetime(2026, 7, 22, tzinfo=UTC),
        published_on=date(2026, 7, 22),
        reason="pdf_accounting_basis_unsupported",
    )
    combined = generate_financial_and_price_models(**kwargs, as_of=ASOF, pdf_statements=(pdf,))[0]
    assert "v19-pdf-native-cohort" in combined.calculation_revision
    assert "edinet-comparisons-v2" in combined.calculation_revision
    financial = combined.payload["financial"]
    assert financial["pdf_supplement"]["statements"] == [pdf.model_dump(mode="json")]
    assert financial["reported_comparisons"] == saved

    for _, growth, _ in (early, after):
        assert growth.payload["status"] == "unavailable"
        assert growth.payload["periods"] == []
        assert "reported_comparisons" not in growth.payload
    with pytest.raises(ValueError, match="different ticker"):
        generate_financial_and_price_models(**{**kwargs, "ticker": "1234"}, as_of=ASOF)


@pytest.mark.parametrize(
    ("prior", "current", "source_reason", "difference", "rate", "reason"),
    [
        ("100000000000000000001", "100000000000000000002", None, 1.0, 1e-20, None),
        ("0", "-10", None, -10.0, None, "nonpositive_base"),
        ("-5", "7", "source_reason", 12.0, None, "source_reason"),
        (None, "7", "comparison_operand_nil", None, None, "comparison_operand_nil"),
    ],
)
def test_reported_filing_change_keeps_native_amounts_and_exact_wire_fields(
    prior, current, source_reason, difference, rate, reason
):
    native = extract()
    pair = native.pairs[0]
    before = pair.comparative.model_copy(update={"amount": prior})
    after = pair.current.model_copy(update={"amount": current})
    native = native.model_copy(
        update={
            "pairs": (
                pair.model_copy(
                    update={"comparative": before, "current": after, "reason": source_reason}
                ),
            )
        }
    )
    (reported,) = reported_filing_comparisons((native,), ticker=native.ticker, as_of=ASOF)
    assert reported.model_dump(mode="json") == {
        "observation": native.model_dump(mode="json"),
        "changes": [
            {
                "metric": "sales",
                "measurement": "reported",
                "comparison": "year_over_year",
                "from_start": before.period_start.isoformat(),
                "from_end": before.period_end.isoformat(),
                "to_start": after.period_start.isoformat(),
                "to_end": after.period_end.isoformat(),
                "from_value": float(prior) if prior is not None else None,
                "to_value": float(current),
                "difference": difference,
                "rate": rate,
                "reason": reason,
            }
        ],
        "read_semantics": "each_document_vintage_not_latest_or_ttm",
    }


@pytest.mark.parametrize(
    ("doc", "amounts", "precision"),
    [
        (
            "S100XU9L",
            [
                ("2265837000000", "2011351000000"),
                ("1271789000000", "1135440000000"),
                ("427344000000", "393836000000"),
            ],
            "-6",
        ),
        (
            "S100YG7Z",
            [("15668000000", "15943000000"), ("340000000", "676000000"), ("81000000", "578000000")],
            "-6",
        ),
        (
            "S100Z3FV",
            [
                ("25370424000", "25634193000"),
                ("-1155922000", "1100296000"),
                ("-1711953000", "465710000"),
            ],
            "-3",
        ),
    ],
)
def test_consolidated_annual_native_pairs_keep_period_and_scope(doc, amounts, precision):
    result = extract(doc)
    assert result.reason is None
    assert result.statement_basis == "consolidated"
    assert result.extractor_revision == REVISION
    assert result.current_period_start.isoformat() == metadata(doc)["periodStart"]
    assert result.current_period_end.isoformat() == metadata(doc)["periodEnd"]
    assert [pair.metric for pair in result.pairs] == ["sales", "operating_profit", "parent_profit"]
    for pair, expected in zip(result.pairs, amounts, strict=True):
        assert pair.reason is None
        if doc == "S100Z3FV" and pair.metric == "sales":
            for amount in (pair.comparative, pair.current):
                assert amount.concept.endswith("}Revenue2IFRS")
                assert len(amount.locators) == 2
        assert (pair.comparative.amount, pair.current.amount) == expected
        for amount in (pair.comparative, pair.current):
            assert amount.decimals == precision
            assert amount.currency == "JPY"
            assert amount.presentation_role.endswith("/rol_ConsolidatedStatementOfProfitOrLossIFRS")
            assert amount.locators
        assert pair.comparative.context_id == "Prior1YearDuration"
        assert pair.current.context_id == "CurrentYearDuration"
        assert pair.current.period_start == result.current_period_start
        assert pair.current.period_end == result.current_period_end
        assert pair.comparative.period_end.year == pair.current.period_end.year - 1


@pytest.mark.parametrize(
    ("doc", "before", "after"),
    [
        (
            "S100YG7Z",
            b"rol_ConsolidatedStatementOfProfitOrLossIFRS",
            b"rol_StatementOfProfitOrLossIFRS",
        ),
        (
            "S100YRSR",
            b"rol_StatementOfProfitOrLossIFRS",
            b"rol_ConsolidatedStatementOfProfitOrLossIFRS",
        ),
        (
            "S100YG7Z",
            b"rol_ConsolidatedStatementOfProfitOrLossIFRS",
            b"rol_ConsolidatedStatementOfComprehensiveIncomeIFRS",
        ),
        ("S100YG7Z", b"/role/jpigp/", b"/role/issuer/"),
    ],
)
def test_main_statement_role_must_match_dei_scope_and_exact_standard_role(doc, before, after):
    result = extract(doc, replace={before: after})
    assert result.reason == "comparison_main_statement_unknown"
    assert not result.pairs


def test_unused_sales_locator_does_not_mask_the_reported_revenue_pair():
    origin = b"</link:presentationLink>"
    extra = b'<link:loc xlink:href="#jpigp_cor_NetSalesIFRS" />'
    result = extract("S100Z3FV", replace={origin: extra + origin})
    sales = result.pairs[0]
    assert sales.reason is None
    assert sales.current.amount == "25634193000"
    assert sales.comparative.amount == "25370424000"


def test_revenue2_cannot_replace_a_missing_column_of_an_established_sales_line():
    doc = "S100Z3FV"
    current = b'<jpigp_cor:Revenue2IFRS contextRef="CurrentYearDuration"'
    line = next(
        line for line in (FIXTURES / (doc + ".xbrl")).read_bytes().splitlines() if current in line
    )
    origin = b"</link:presentationLink>"
    extra = b'<link:loc xlink:href="#jpigp_cor_NetSalesIFRS" />'
    result = extract(
        doc,
        replace={
            origin: extra + origin,
            line: line + line.replace(b"Revenue2IFRS", b"NetSalesIFRS"),
        },
    )
    sales, operating, parent = result.pairs
    assert sales.current.concept.endswith("}NetSalesIFRS")
    assert sales.comparative is None
    assert sales.reason == "comparison_operand_not_observed"
    assert operating.reason is parent.reason is None


_ANNUAL_PL = b"rol_ConsolidatedStatementOfProfitOrLossIFRS"
_ANNUAL_PL_OCI = b"rol_ConsolidatedStatementOfComprehensiveIncomeSingleStatementIFRS"


_INTERIM_PL = b"rol_CondensedSemiAnnualConsolidatedStatementOfProfitOrLossIFRS"
_INTERIM_OCI = b"rol_CondensedSemiAnnualConsolidatedStatementOfComprehensiveIncomeIFRS"
_INTERIM_PL_OCI = (
    b"rol_CondensedSemiAnnualConsolidatedStatementOfComprehensiveIncomeSingleStatementIFRS"
)


@pytest.mark.parametrize("document_type", ["160", "170"])
def test_interim_single_statement_keeps_same_reported_pairs_as_profit_or_loss(document_type):
    doc = "S100YV6Y"
    row = metadata(doc)
    result = extract_comparisons(
        content=archive(doc, replace={_INTERIM_PL: _INTERIM_PL_OCI}),
        ticker=row["secCode"][:-1],
        doc_id=doc,
        submitted=row["submitDateTime"],
        document_type=document_type,
    )
    reference = extract(doc)
    assert reference.reason is None
    assert result.reason is None
    assert [pair.metric for pair in result.pairs] == ["sales", "operating_profit", "parent_profit"]
    for actual, separate in zip(result.pairs, reference.pairs, strict=True):
        assert actual.reason is None
        for amount, original in (
            (actual.current, separate.current),
            (actual.comparative, separate.comparative),
        ):
            assert amount.presentation_role == original.presentation_role.replace(
                _INTERIM_PL.decode(), _INTERIM_PL_OCI.decode()
            )
            assert (
                amount.model_copy(update={"presentation_role": original.presentation_role})
                == original
            )


def test_interim_oci_only_or_both_profit_statements_do_not_supply_operands():
    doc = "S100YV6Y"
    # The combined layout is an alternative to the separate P/L, not a second source of operands.
    for replacement in (
        {_INTERIM_PL: _INTERIM_OCI},
        {
            b"</link:linkbase>": b'<link:presentationLink xlink:role="http://disclosure.edinet-fsa.go.jp/role/jpigp/'
            + _INTERIM_PL_OCI
            + b'" /></link:linkbase>'
        },
    ):
        result = extract(doc, replace=replacement)
        assert result.reason == "comparison_main_statement_unknown"
        assert not result.pairs


@pytest.mark.parametrize("document_type", ["120", "130"])
def test_consolidated_annual_combined_statement_keeps_three_pairs_in_same_document(document_type):
    # Standard EDINET role 520010 is a combined P/L + OCI statement, not the OCI-only 522010.
    row = metadata("S100YG7Z")
    result = extract_comparisons(
        content=archive("S100YG7Z", replace={_ANNUAL_PL: _ANNUAL_PL_OCI}),
        ticker=row["secCode"][:-1],
        doc_id=row["docID"],
        submitted=row["submitDateTime"],
        document_type=document_type,
    )
    assert result.reason is None
    assert result.statement_basis == "consolidated"
    assert {p.metric: (p.comparative.amount, p.current.amount) for p in result.pairs} == {
        "sales": ("15668000000", "15943000000"),
        "operating_profit": ("340000000", "676000000"),
        "parent_profit": ("81000000", "578000000"),
    }
    for pair in result.pairs:
        assert pair.reason is None
        assert pair.comparative.context_id == "Prior1YearDuration"
        assert pair.current.context_id == "CurrentYearDuration"
        assert pair.current.presentation_role.endswith("/" + _ANNUAL_PL_OCI.decode("ascii"))
        assert pair.comparative.presentation_role == pair.current.presentation_role
        assert pair.comparative.locators
        assert pair.current.locators


@pytest.mark.parametrize(
    ("second_role", "ambiguous"),
    [(b"rol_StatementOfProfitOrLossIFRS", False), (_ANNUAL_PL, True), (_ANNUAL_PL_OCI, True)],
)
def test_consolidated_role_does_not_pool_a_second_presentation_link(second_role, ambiguous):
    original = (FIXTURES / "S100YG7Z_pre.xml").read_bytes()
    start = original.index(b"<link:presentationLink ")
    end = original.index(b"</link:presentationLink>") + len(b"</link:presentationLink>")
    second = original[start:end].replace(_ANNUAL_PL, second_role)
    result = extract("S100YG7Z", replace={b"</link:linkbase>": second + b"</link:linkbase>"})
    assert result.reason == ("comparison_main_statement_unknown" if ambiguous else None)
    if ambiguous:
        assert not result.pairs
    else:
        assert result.pairs[1].current.amount == "676000000"


@pytest.mark.parametrize(
    ("before", "after", "reason"),
    [
        (b"iso4217:JPY", b"iso4217:USD", "comparison_currency_unsupported"),
        (
            b"#jpigp_cor_OperatingProfitLossIFRS",
            b"#issuer_OperatingProfitLossIFRS",
            "comparison_operand_not_observed",
        ),
    ],
)
def test_consolidated_role_does_not_bypass_currency_or_main_statement_membership(
    before, after, reason
):
    result = extract("S100YG7Z", replace={before: after})
    assert result.reason is None
    assert result.pairs[1].reason == reason
    assert result.pairs[1].current is None


@pytest.mark.parametrize("doc", ["S100XU9L", "S100YG7Z", "S100Z3FV"])
def test_consolidated_comparisons_reach_l3_without_replacing_series_or_ttm(doc):
    native = extract(doc)
    assert native.reason is None
    row = metadata(doc)
    document = canonical_financial_document(
        {
            "Code": row["secCode"],
            "DiscDate": row["submitDateTime"][:10],
            "DiscNo": "synthetic-series-not-native",
            "DocType": "FYFinancialStatements_Consolidated_IFRS",
            "CurPerType": "FY",
            "CurPerSt": row["periodStart"],
            "CurPerEn": row["periodEnd"],
            "CurFYEn": row["periodEnd"],
            "Sales": "3000000000",
            "OP": "1000000000",
        }
    )
    kwargs = dict(
        ticker=native.ticker,
        documents=[document],
        adjusted_bars=(),
        adjustment_events=(),
        trading_dates=(),
        expected_price_date=None,
        sector=None,
        as_of=ASOF,
        input_release=RELEASE,
        ttm_rules=DEFAULT_TTM_RULES,
    )
    baseline = generate_financial_and_price_models(**kwargs)
    changed = generate_financial_and_price_models(**kwargs, comparisons=[native])
    comparison = changed[0].payload["financial"]["reported_comparisons"][0]
    assert comparison["read_semantics"] == "each_document_vintage_not_latest_or_ttm"
    assert "reported_comparisons" not in changed[1].payload
    assert changed[0].payload["earnings_price"] == baseline[0].payload["earnings_price"]
    assert changed[1].payload["periods"] == baseline[1].payload["periods"]
    assert changed[1].payload["changes"] == baseline[1].payload["changes"]
    saved = ModelInputSlice(
        schema_version=2,
        subject_plan=fixture_plan(changed),
        generation_id="synthetic-role-comparison",
        as_of=ASOF,
        evaluation_time=datetime(2026, 10, 31, tzinfo=UTC),
        inputs={"market": InputSnapshot(kind="lake_release", reference="fixed", sha256="a" * 64)},
        subjects=(native.ticker,),
        models=tuple(changed),
    )
    before = saved.model_dump_json()
    displayed = project_generated_inputs(saved)
    reported = displayed["securities"][native.ticker]["models"]["company_financials"]["financial"][
        "reported_comparisons"
    ]
    assert reported == [comparison]
    if doc == "S100Z3FV":
        changes = {change["metric"]: change for change in reported[0]["changes"]}
        sales = changes["sales"]
        assert sales["difference"] == 263_769_000
        assert sales["rate"] == pytest.approx(263_769_000 / 25_370_424_000)
        operating = changes["operating_profit"]
        assert operating["difference"] == 2_256_218_000
        assert operating["rate"] is None
        assert operating["reason"] == "nonpositive_base"
    reported[0]["observation"]["pairs"][1]["current"]["amount"] = "display-only-change"
    assert saved.model_dump_json() == before
