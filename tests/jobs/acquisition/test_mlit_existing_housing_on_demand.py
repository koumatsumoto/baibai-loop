import json
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256

import pytest
from tests.engine.data_collection.providers.test_mlit_existing_housing import (
    LATEST,
    LISTING,
    RELEASE,
    XLSX,
    workbook_bytes,
)

from baibai_engine.data_collection.acquisition import policy
from baibai_engine.data_collection.catalog import load_sources, require_source
from baibai_engine.data_collection.providers import mlit_existing_housing as provider
from baibai_engine.data_collection.receipts.native_sources import store
from baibai_engine.data_collection.receipts.native_sources.documents import (
    SourceDocument,
    read_documents,
    store_document,
)
from baibai_jobs.acquisition import economic_cli
from baibai_jobs.acquisition.source_inputs import input_key
from baibai_jobs.integration import economic_handoff
from baibai_jobs.integration.native_source_merge import reconcile_stores, verify_stores

SID = "mlit-existing-housing-volume"
DAILY_GROUPS = (
    "boj",
    "cao_consumer_confidence",
    "cftc",
    "ecb_fx",
    "estat",
    "frb_h15",
    "fred_csv",
    "jquants",
    "matsui_margin",
    "mof_jgb",
    "multpl",
    "nikkei_indexes",
    "spglobal_pmi",
    "tsr_bankruptcies",
    "umich_sca",
    "yahoo",
)


def test_actual_daily_plan_membership_unchanged_and_manual_group_absent(capsys, monkeypatch):
    assert require_source(SID).acquisition == "on_demand"
    assert policy.acquisition_groups() == DAILY_GROUPS
    assert all(SID not in economic_handoff.selected_sources(group) for group in DAILY_GROUPS)
    with pytest.raises(ValueError, match="source must belong"):
        economic_handoff.selected_sources("mlit_existing_housing")
    with pytest.raises(ValueError, match="unsupported source input group"):
        input_key("economic-mlit_existing_housing")
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    assert (
        economic_handoff.main(["plan", "--group", "all", "--asof", "2026-12-28", "--scheduled"])
        == 0
    )
    assert json.loads(capsys.readouterr().out) == [{"group": g} for g in DAILY_GROUPS]
    assert (
        economic_handoff.main(["plan", "--group", "mlit_existing_housing", "--asof", "2026-12-28"])
        == 1
    )
    # Generic policy, not a provider-ID exception: another source on an existing provider
    # can be explicitly on-demand without entering its ordinary acquisition group.
    catalog = load_sources()
    alias = replace(catalog["fred-payems"], source_id="manual-fred", acquisition="on_demand")
    monkeypatch.setattr(policy, "load_sources", lambda: {**catalog, alias.source_id: alias})
    assert policy.acquisition_groups() == DAILY_GROUPS
    assert "manual-fred" not in economic_handoff.selected_sources("fred_csv")


def test_named_cli_one_link_one_workbook_existing_raw_store_and_native_canonical_merge(
    tmp_path, monkeypatch
):
    body = workbook_bytes(LATEST)
    calls = []

    def fake_fetch(_session, url, **kwargs):
        calls.append(url)
        return {provider.LANDING: LISTING, XLSX: body}[url]

    when = datetime(2026, 12, 28, 1, 2, 3, tzinfo=UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return when.astimezone(tz or UTC)

    monkeypatch.setattr(provider, "datetime", Clock)
    monkeypatch.setattr(provider, "fetch_bytes", fake_fetch)
    monkeypatch.setattr(economic_cli, "load_project_env", lambda: None)
    local = tmp_path / "source.sqlite"
    assert (
        economic_cli.main(
            ["refresh", SID, "--all-history", "--end", "2026-12-28", "--db", str(local)]
        )
        == 0
    )
    assert calls == [provider.LANDING, XLSX]
    with closing(store.open_read_only_connection(local)) as con:
        documents = tuple(read_documents(con, SID))
        assert len(documents) == 1
        d = documents[0]
        assert (d.source_url, d.request_key, d.fetched_at, d.payload) == (
            XLSX,
            RELEASE.isoformat(),
            when,
            body,
        )
        assert d.metadata["landing_sha256"] == sha256(LISTING).hexdigest()
        assert d.metadata["latest_month"] == LATEST.isoformat()
        assert d.metadata["terms_url"] == provider.TERMS
        assert len(provider.read_volume_series(d.payload, latest_month=LATEST)) == 675
        assert con.execute("SELECT COUNT(*) FROM economic_source_records").fetchone()[0] == 0
        assert con.execute("SELECT status,record_count FROM economic_source_runs").fetchone()[
            :
        ] == ("ok", 1)

    canonical = tmp_path / "canonical.sqlite"
    other = SourceDocument(
        source_id="tsr-bankruptcies",
        request_key="history",
        source_url="https://example.test/other",
        content_type="application/json",
        fetched_at=when,
        payload=b"{}",
        metadata={},
    )
    with closing(store.initialize_database(canonical)) as con, con:
        store_document(con, other)
    reconcile_stores(canonical, local)
    verify_stores(canonical, local)
    with closing(store.open_read_only_connection(local)) as con:
        assert tuple(read_documents(con, "tsr-bankruptcies")) == (other,)
        assert tuple(read_documents(con, SID)) == documents
    assert calls == [provider.LANDING, XLSX]


def test_past_asof_does_not_acquire_a_later_workbook(tmp_path, monkeypatch):
    calls = []

    def fake_fetch(_session, url, **kwargs):
        calls.append(url)
        assert url == provider.LANDING
        return LISTING

    monkeypatch.setattr(provider, "fetch_bytes", fake_fetch)
    monkeypatch.setattr(economic_cli, "load_project_env", lambda: None)
    db = tmp_path / "source.sqlite"
    assert (
        economic_cli.main(["refresh", SID, "--all-history", "--end", "2026-12-24", "--db", str(db)])
        == 1
    )
    assert calls == [provider.LANDING]
    with closing(store.open_read_only_connection(db)) as con:
        assert not tuple(read_documents(con, SID))
        assert con.execute("SELECT status FROM economic_source_runs").fetchone()[0] == "failed"


def test_read_named_publication_at_cutoff_no_network_or_other_version(
    tmp_path, monkeypatch, capsys
):
    original = workbook_bytes(LATEST)
    revised = workbook_bytes(LATEST, alteration="zero")
    first = datetime(2026, 12, 26, 1, 2, 3, tzinfo=UTC)
    later = datetime(2026, 12, 27, 1, 2, 3, tzinfo=UTC)
    d = SourceDocument(
        source_id=SID,
        request_key=RELEASE.isoformat(),
        source_url=XLSX,
        content_type=provider.XLSX_TYPE,
        fetched_at=first,
        payload=original,
        metadata={
            "representation": provider.REPRESENTATION,
            "published_on": RELEASE.isoformat(),
            "latest_month": LATEST.isoformat(),
            "first_month": provider.FIRST_MONTH.isoformat(),
            "landing_url": provider.LANDING,
            "landing_sha256": sha256(LISTING).hexdigest(),
        },
    )
    db = tmp_path / "fixed.sqlite"
    with closing(store.initialize_database(db)) as con, con:
        store_document(con, d)
        store_document(con, replace(d, fetched_at=later, payload=revised))
        store_document(
            con, replace(d, request_key="2026-12-20", payload=b"unrelated earlier edition")
        )
        store_document(
            con,
            replace(
                d,
                fetched_at=datetime(2026, 12, 28, tzinfo=UTC),
                payload=b"broken later retained body",
            ),
        )

    def forbidden(*args, **kwargs):
        pytest.fail("read must not acquire or load environment")

    monkeypatch.setattr(provider, "fetch_bytes", forbidden)
    monkeypatch.setattr(economic_cli, "load_project_env", forbidden)
    monkeypatch.setattr(economic_cli, "refresh_sources", forbidden)
    before = sha256(db.read_bytes()).hexdigest()
    prefix = ["read", SID, "--published-on", RELEASE.isoformat(), "--db", str(db), "--cutoff"]
    assert economic_cli.main([*prefix, "2026-12-26T10:02:03+09:00"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["published_on"] == RELEASE.isoformat()
    assert result["publisher"] == "国土交通省"
    assert result["terms_url"] == provider.TERMS
    assert result["received_at"] == first.isoformat()
    assert result["body_sha256"] == sha256(original).hexdigest()
    assert result["source_url"] == XLSX
    assert result["landing_sha256"] == d.metadata["landing_sha256"]
    assert len(result["points"]) == 675
    assert {p["series_id"] for p in result["points"]} == {
        "national_total",
        "national_condominium_ge30",
        "south_kanto_condominium_ge30",
    }
    assert result["points"][0]["observed_month"] == "2008-01-01"
    assert result["points"][0]["index_cell"] == "B9"
    assert economic_cli.main([*prefix, later.isoformat()]) == 0
    new = json.loads(capsys.readouterr().out)
    assert new["received_at"] == later.isoformat()
    assert new["body_sha256"] == sha256(revised).hexdigest()
    changed = next(
        p
        for p in new["points"]
        if p["series_id"] == "national_condominium_ge30" and p["observed_month"] == "2008-01-01"
    )
    assert (changed["index"], changed["sample_count"]) == (0, 0)
    for cutoff in ("2026-12-25T23:59:00Z", "2026-12-27T01:02:03", "2026-12-28T00:00:00Z"):
        assert economic_cli.main([*prefix, cutoff]) == 1
        out = capsys.readouterr()
        assert not out.out
        assert "error:" in out.err
    assert sha256(db.read_bytes()).hexdigest() == before
    absent = tmp_path / "never-created.sqlite"
    assert (
        economic_cli.main(
            [
                "read",
                SID,
                "--published-on",
                RELEASE.isoformat(),
                "--db",
                str(absent),
                "--cutoff",
                later.isoformat(),
            ]
        )
        == 1
    )
    assert not absent.exists()
