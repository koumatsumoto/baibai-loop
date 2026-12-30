"""Finite native-text contract cases; real PDF acceptance remains a separate operation."""

import hashlib
import json
import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime, timedelta

import pytest
from tests.helpers.pdf_statements import (
    ASOF,
    FY_URL,
    STAMP,
    URL,
    base,
    pages,
    statement,
)

from baibai_engine.data_collection.providers.jpx.models import (
    JPXAcquisitionError,
    JPXResponse,
    validate_jpx_url,
)
from baibai_engine.data_collection.providers.jpx.receipts import (
    complete_bundle,
    create_bundle,
    retain_bundle_response,
)
from baibai_engine.machine_analysis.generation.financial_models import (
    generate_financial_and_price_models,
)
from baibai_engine.machine_analysis.models.company_financials.metrics.models import (
    DEFAULT_TTM_RULES,
)
from baibai_engine.machine_analysis.models.company_growth.models import CompanyGrowth, InputRelease
from baibai_engine.machine_analysis.observations.financials.forecast_pdf import (
    ForecastPdfEvidence,
)
from baibai_engine.machine_analysis.observations.financials.pdf_statement_reader import (
    read_forecast_pdfs,
    read_pdf_statements,
)
from baibai_engine.machine_analysis.observations.financials.pdf_statements import (
    build_pdf_supplement,
    extract_pages,
)
from baibai_engine.primitives.json import canonical_json
from baibai_engine.storage.sqlite.source_cache.schema import open_connection
from baibai_jobs.acquisition.financial_pdfs import receive
from baibai_jobs.integration.jpx_handoff import export_handoff, import_handoff


def test_display_precision_and_same_document_operands():
    current = statement()
    assert current.reason is None
    assert current.pairs[1].comparative == 1979
    assert current.pairs[1].current == 3528
    assert current.pairs[1].pdf_page == 3
    assert current.comparative_basis_page == 2
    result = build_pdf_supplement([statement(True), current], as_of=ASOF)
    assert {x.metric: x.amount for x in result.ttm} == {
        "sales": 353037,
        "operating_profit": 11386,
        "parent_profit": 3027,
    }
    assert all(x.period_start == date(2025, 7, 1) for x in result.ttm)
    assert all(x.precision_kind == "derived_from_truncated_display_amounts" for x in result.ttm)
    assert "context_id" not in current.model_dump_json()
    assert result.read_semantics == "retained_document_vintages_not_canonical_earnings"


@pytest.mark.parametrize(
    ("index", "old", "new", "reason"),
    [
        (0, "IFRS", "日本基準", "pdf_headline_columns_unknown"),
        (0, "9268", "1605", "pdf_issuer_mismatch"),
        (0, "百万円未満切捨て", "千円", "pdf_precision_unknown"),
        (1, "組み替えて", "そのまま", "pdf_comparative_basis_not_explicit"),
        (2, "2025年4月1日", "2024年4月1日", "pdf_comparative_period_mismatch"),
        (2, "単位:百万円", "単位:千円", "pdf_statement_unit_unknown"),
        (2, "1,979", "1,978", "pdf_headline_statement_conflict:operating_profit"),
        (0, "2027年3月期第1四半期", "2027年4月期第1四半期", "pdf_headline_period_conflict"),
    ],
)
def test_unverified_inputs_do_not_manufacture_numbers(index, old, new, reason):
    source = pages()
    source[index] = source[index].replace(old, new)
    value = extract_pages(base(), source)
    assert value.reason == reason
    assert not value.pairs


def test_missing_ambiguous_and_future_annual_do_not_fill_ttm():
    annual, current = statement(True), statement()
    assert not build_pdf_supplement([current], as_of=ASOF).ttm
    changed = annual.model_copy(update={"source_sha256": "c" * 64})
    assert not build_pdf_supplement([annual, changed, current], as_of=ASOF).ttm
    assert len(build_pdf_supplement([annual, annual, current], as_of=ASOF).ttm) == 3
    future = annual.model_copy(update={"published_on": date(2026, 9, 1)})
    assert not build_pdf_supplement([future, current], as_of=ASOF).ttm
    assert build_pdf_supplement([current], as_of=date(2026, 8, 6)) is None
    changed_basis = annual.model_copy(update={"accounting_standard": None})
    assert not build_pdf_supplement([changed_basis, current], as_of=ASOF).ttm


def test_publication_date_is_japanese_calendar_not_utc_day():
    captured = base().model_copy(update={"received_at": datetime(2026, 8, 6, 16, tzinfo=UTC)})
    assert extract_pages(captured, pages()).reason is None


def seed(path, monkeypatch, purpose):
    def fake_extract(**kwargs):
        annual = kwargs["source_url"] == FY_URL
        observed = statement(annual)
        source = {
            "bundle_id": kwargs["bundle_id"],
            "resource_name": kwargs["resource_name"],
            "received_at": kwargs["received_at"],
            "source_sha256": hashlib.sha256(kwargs["content"]).hexdigest(),
        }
        if purpose == "forecast":
            return ForecastPdfEvidence(
                ticker=observed.ticker,
                disclosure_number=observed.disclosure_number,
                source_url=observed.source_url,
                published_on=observed.published_on,
                **source,
            )
        return observed.model_copy(update=source)

    extractor = "extract_forecast_pdf" if purpose == "forecast" else "extract_pdf"
    monkeypatch.setattr(
        f"baibai_engine.machine_analysis.observations.financials.pdf_statement_reader.{extractor}",
        fake_extract,
    )
    monkeypatch.setattr(f"baibai_jobs.integration.jpx_handoff.{extractor}", fake_extract)
    prefix = "forecast:" if purpose == "forecast" else "pdf:"
    with closing(open_connection(path)) as conn:
        resources = ((prefix + "20260804508616", URL), (prefix + "20260511521258", FY_URL))
        bundle = create_bundle(conn, "financial_statements", STAMP.date(), STAMP, resources)
        for offset, (resource, url) in enumerate(resources):
            retain_bundle_response(
                conn,
                bundle,
                resource,
                JPXResponse(
                    url,
                    STAMP + timedelta(seconds=offset),
                    "application/pdf",
                    ("%PDF-" + url).encode(),
                ),
            )
        complete_bundle(conn, bundle)
    return bundle


@pytest.mark.parametrize(
    ("purpose", "reader"), [("actual", read_pdf_statements), ("forecast", read_forecast_pdfs)]
)
def test_original_union_and_receipt_cutoff(tmp_path, monkeypatch, purpose, reader):
    source, target, stage = [
        tmp_path / name for name in ("source.sqlite", "market.sqlite", "stage.sqlite")
    ]
    bundle = seed(source, monkeypatch, purpose)
    selected = export_handoff(source, stage, since=STAMP, collection="financial_statements")
    result = import_handoff(stage, target, selected, collection="financial_statements")
    assert result.complete
    assert result.report["raw_rows_added"] == 3
    assert result.report["retained_bundles"] == [bundle]
    assert (
        import_handoff(stage, target, selected, collection="financial_statements").report[
            "raw_rows_added"
        ]
        == 0
    )
    with closing(open_connection(target)) as conn:
        completed = STAMP + timedelta(seconds=1)
        assert reader(conn, as_of=ASOF, known_at=STAMP - timedelta(seconds=1)) == {}
        assert reader(conn, as_of=ASOF, known_at=completed - timedelta(microseconds=1)) == {}
        assert reader(conn, as_of=date(2026, 5, 14)) == {}
        for cutoff in (completed, completed + timedelta(seconds=1), None):
            observed = reader(conn, as_of=ASOF, known_at=cutoff)["9268"]
            assert {statement.source_url: statement.received_at for statement in observed} == {
                URL: STAMP,
                FY_URL: completed,
            }

        # An earlier complete receipt remains available while the later packet is incomplete.
        older = STAMP - timedelta(seconds=1)
        resource = ("forecast:" if purpose == "forecast" else "pdf:") + "20260511521258"
        earlier_bundle = create_bundle(
            conn, "financial_statements", older.date(), older, ((resource, FY_URL),)
        )
        retain_bundle_response(
            conn,
            earlier_bundle,
            resource,
            JPXResponse(FY_URL, older, "application/pdf", ("%PDF-" + FY_URL).encode()),
        )
        complete_bundle(conn, earlier_bundle)
        observed = reader(conn, as_of=ASOF, known_at=STAMP)["9268"]
        assert [(row.bundle_id, row.received_at) for row in observed] == [(earlier_bundle, older)]


def test_models_share_supplement_without_overwriting_precise_or_historical_values():
    kwargs = dict(
        ticker="9268",
        documents=(),
        adjusted_bars=(),
        adjustment_events=(),
        trading_dates=(),
        expected_price_date=None,
        sector=None,
        as_of=ASOF,
        input_release=InputRelease(release_id="synthetic", manifest_sha256="a" * 64),
        ttm_rules=DEFAULT_TTM_RULES,
    )
    old = generate_financial_and_price_models(**kwargs)
    new = generate_financial_and_price_models(
        **kwargs, pdf_statements=[statement(True), statement()]
    )
    assert new[0].payload["financial"]["pdf_supplement"] == new[1].payload["pdf_supplement"]
    assert new[0].payload["earnings_price"] == old[0].payload["earnings_price"]
    assert new[1].payload["periods"] == old[1].payload["periods"]
    assert "pdf_supplement" not in old[1].payload
    assert canonical_json(
        CompanyGrowth.model_validate(old[1].payload).model_dump(mode="json")
    ) == canonical_json(old[1].payload)


def test_receipt_import_checks_bytes_and_preserves_capture_clock(tmp_path):
    body = b"%PDF-synthetic"
    (tmp_path / "source.pdf").write_bytes(body)
    manifest = tmp_path / "receipts.json"
    record = {
        "requested_url": URL,
        "request_started_at": STAMP.isoformat(),
        "captured_at": (STAMP + timedelta(seconds=1)).isoformat(),
        "http_status": 200,
        "content_type": "application/pdf",
        "file": "source.pdf",
        "sha256": hashlib.sha256(body).hexdigest(),
    }
    manifest.write_text(json.dumps([record]))
    result = receive(manifest, tmp_path / "handoff")
    assert result["source"] == "jpx-financial-pdfs"
    with closing(sqlite3.connect(tmp_path / "handoff" / "receipts.sqlite")) as conn:
        row = conn.execute("SELECT received_at_utc FROM jpx_source_responses").fetchone()
        assert datetime.fromisoformat(row[0]) == STAMP + timedelta(seconds=1)
    with pytest.raises(FileExistsError):
        receive(manifest, tmp_path / "handoff")
    record["sha256"] = "0" * 64
    manifest.write_text(json.dumps([record]))
    with pytest.raises(ValueError, match="bytes differ"):
        receive(manifest, tmp_path / "bad")
    validate_jpx_url(URL)
    with pytest.raises(JPXAcquisitionError, match="JPX source"):
        validate_jpx_url("https://www2.jpx.co.jp/disc/92680/other.pdf")
