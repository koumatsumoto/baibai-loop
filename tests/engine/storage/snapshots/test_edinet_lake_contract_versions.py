"""Current EDINET Lake wire preserves the reported signed evidence without aliases."""

import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from tests.helpers.edinet_csv_zip import csv_archive
from tests.helpers.lake_policy import narrow_release_policy

from baibai_engine.machine_analysis.observations.financials.edinet_decode import (
    decode_cash_currency_contrast,
    decode_ordinary_share_basis,
    decode_reported_cash_flow_evidence,
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.csv import (
    parse_csv_zip_metric_record,
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.revision import (
    EDINET_METRIC_REVISION,
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.service import (
    _metric_record_payload,
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.store import (
    read_edinet_metric_baseline,
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.write import (
    store_edinet_metrics,
)
from baibai_engine.machine_analysis.observations.financials.snapshot_contracts import EDINET_METRICS
from baibai_engine.storage.snapshots import writer
from baibai_engine.storage.snapshots.duck import lake_session
from baibai_engine.storage.snapshots.hydrate import hydrate_market_store
from baibai_engine.storage.snapshots.keys import current_release_pointer_key
from baibai_engine.storage.snapshots.models import canonical_lake_model_bytes
from baibai_engine.storage.snapshots.objects import LakeObjectCache, LocalMirrorSource
from baibai_engine.storage.snapshots.reader import accepted_dataset, resolve_current_release
from baibai_engine.storage.snapshots.release import LakeReleasePointer, create_release
from baibai_engine.storage.snapshots.sources import sha256_file
from baibai_engine.storage.sqlite.source_cache.schema import open_connection
from baibai_jobs.publication.policy import release_policy_for_profile

NOW = datetime(2026, 11, 16, tzinfo=UTC)
SHARE_EVIDENCE = {
    "issued_shares": 1000,
    "reported_filing_date_shares": 1000,
    "archive_sha256": "e" * 64,
    "treasury_shares": 0,
    "source_context": "CurrentYearDuration_NonConsolidatedMember",
    "method": "annual_note_no_treasury",
}


def test_current_v9_roundtrip_keeps_reported_cash_details_and_balance_date(tmp_path, monkeypatch):
    dataset = EDINET_METRICS
    assert dataset.contract_version == 9
    narrow_release_policy(monkeypatch, datasets=(dataset.name,))
    policy = release_policy_for_profile("production")
    source = tmp_path / "current.sqlite"
    record, payload = _native_cash_evidence()
    currency_source = Path(__file__).parents[3] / "fixtures/edinet/S100YUQZ-cash-currency.tsv"
    currency = parse_csv_zip_metric_record(
        ticker="6269",
        doc_id="S100YUQZ",
        doc_type_code="160",
        content=csv_archive(currency_source.read_text(), encoding="utf-16-le"),
        period_start=date(2026, 1, 1),
        period_end=date(2026, 12, 31),
        submit_datetime="2026-08-07 12:44",
    )
    assert currency.reported_cash_currency_contrast is not None
    currency_payload = _metric_record_payload(
        currency, extractor_revision=EDINET_METRIC_REVISION, source_document_revision="d" * 64
    )
    assert (
        store_edinet_metrics(
            source,
            NOW.date(),
            [
                {
                    "ticker": "1826",
                    "cash": 100,
                    "consolidation_basis": "consolidated",
                    "source_doc_id": "S100TEST",
                    "document_type": "160",
                    "source_submit_datetime": "2026-11-16 15:00",
                    "source_period_start": "2026-04-01",
                    "source_period_end": "2027-03-31",
                    "balance_sheet_date": "2026-09-30",
                    "fcf_ttm": 80,
                    "financing_lease_repayments_cash_effect": -3,
                    "financing_noncontrolling_dividends_cash_effect": -5,
                    "reported_ordinary_share_basis": SHARE_EVIDENCE,
                    "ocf_unearned_revenue_cash_effect": -12,
                    "ocf_construction_advances_cash_effect": -32,
                    "extractor_revision": EDINET_METRIC_REVISION,
                },
                payload,
                currency_payload,
            ],
        )
        == 3
    )
    baseline = read_edinet_metric_baseline(source, NOW.date())
    assert baseline is not None
    assert baseline.rows["6466"].record == record
    assert baseline.rows["6269"].record == currency
    assert baseline.rows["1826"].record.reported_cash_flow_evidence is None
    assert baseline.rows["1826"].record.balance_sheet_date == date(2026, 9, 30)
    mirror = tmp_path / "mirror"
    with writer.sealed_sqlite_snapshot(sqlite_path=source, mirror_root=mirror) as sealed:
        exported = writer.export_dataset_snapshot(
            dataset=dataset,
            source_snapshot=sealed,
            mirror_root=mirror,
            producer_git_commit="b" * 40,
            created_at=NOW,
            build_id="current-edinet",
        )
    assert exported.manifest.contract_version == 9
    path, release = create_release(
        catalog={dataset.name: dataset},
        policy=policy,
        dataset_manifest_paths=[exported.manifest_path],
        mirror_root=mirror,
        created_at=NOW,
        release_id="current-edinet-release",
    )
    pointer = LakeReleasePointer(
        release_id=release.release_id,
        manifest_key=path.relative_to(mirror).as_posix(),
        manifest_sha256=sha256_file(path),
    )
    pointer_path = mirror / current_release_pointer_key()
    pointer_path.parent.mkdir(parents=True, exist_ok=True)
    pointer_path.write_bytes(canonical_lake_model_bytes(pointer))
    cache = LakeObjectCache(root=tmp_path / "cache", source=LocalMirrorSource(mirror))
    fixed = resolve_current_release(cache.source, catalog={dataset.name: dataset}, policy=policy)
    assert accepted_dataset(fixed, dataset) is dataset
    hydrated = tmp_path / "hydrated.sqlite"
    with closing(open_connection(hydrated)):
        pass
    with lake_session() as session:
        hydrate_market_store(
            session,
            catalog={dataset.name: dataset},
            release=fixed,
            cache=cache,
            store=hydrated,
            dataset_names=(dataset.name,),
        )
    with closing(sqlite3.connect(hydrated)) as connection:
        (row,) = connection.execute(
            "SELECT fcf_ttm,financing_lease_repayments_cash_effect,"
            "financing_noncontrolling_dividends_cash_effect,reported_ordinary_share_basis,"
            "ocf_unearned_revenue_cash_effect,ocf_construction_advances_cash_effect FROM edinet_metrics WHERE ticker='1826'"
        ).fetchall()
    assert row[:3] == (80, -3, -5)
    assert decode_ordinary_share_basis(row[3]) == decode_ordinary_share_basis(SHARE_EVIDENCE)
    assert row[4:] == (-12, -32)
    with (
        closing(sqlite3.connect(hydrated)) as connection,
        closing(sqlite3.connect(source)) as original,
    ):
        all_rows = "SELECT * FROM edinet_metrics ORDER BY ticker"
        assert connection.execute(all_rows).fetchall() == original.execute(all_rows).fetchall()
        sql = "SELECT reported_cash_flow_evidence FROM edinet_metrics WHERE ticker='6466'"
        (wire_value,) = connection.execute(sql).fetchone()
        assert (wire_value,) == original.execute(sql).fetchone()
        assert decode_reported_cash_flow_evidence(wire_value) == record.reported_cash_flow_evidence
        assert connection.execute(
            "SELECT reported_cash_flow_evidence FROM edinet_metrics WHERE ticker='1826'"
        ).fetchone() == (None,)
        assert connection.execute(
            "SELECT balance_sheet_date FROM edinet_metrics WHERE ticker='1826'"
        ).fetchone() == ("2026-09-30",)
        (wire_currency,) = connection.execute(
            "SELECT reported_cash_currency_contrast FROM edinet_metrics WHERE ticker='6269'"
        ).fetchone()
        assert (
            decode_cash_currency_contrast(wire_currency) == currency.reported_cash_currency_contrast
        )
        assert connection.execute(
            "SELECT reported_cash_currency_contrast FROM edinet_metrics WHERE ticker='1826'"
        ).fetchone() == (None,)


def _native_cash_evidence():
    fixture = Path(__file__).parents[3] / "fixtures/edinet/cash_evidence/S100ZPXW.tsv"
    record = parse_csv_zip_metric_record(
        ticker="6466",
        doc_id="S100ZPXW",
        doc_type_code="120",
        content=csv_archive(fixture.read_text()),
        period_start=date(2025, 10, 1),
        period_end=date(2026, 9, 30),
    )
    assert record.reported_cash_flow_evidence is not None
    return record, _metric_record_payload(
        record, extractor_revision=EDINET_METRIC_REVISION, source_document_revision="a" * 64
    )


def test_wrong_record_scope_cannot_replace_a_valid_cash_evidence_baseline(tmp_path):
    source = tmp_path / "current.sqlite"
    record, payload = _native_cash_evidence()
    assert store_edinet_metrics(source, NOW.date(), [payload]) == 1
    with pytest.raises(ValueError, match="outside the selected statement"):
        store_edinet_metrics(source, NOW.date(), [{**payload, "document_type": "160"}])
    baseline = read_edinet_metric_baseline(source, NOW.date())
    assert baseline is not None
    assert baseline.rows["6466"].record == record
