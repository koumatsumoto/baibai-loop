"""Read one fixed JPX bundle without hydrating unrelated Market datasets."""

from __future__ import annotations

import hashlib
import json
from contextlib import closing
from datetime import UTC, date, datetime
from types import SimpleNamespace

import pypdf
import pytest
from tests.helpers.lake_policy import narrow_release_policy
from tests.helpers.lake_release import market_store
from tests.helpers.quarterly_balance_pdf import (
    RESOURCE,
    URL,
    quarterly_balance_pages,
)

from baibai_engine.cli.app import main
from baibai_engine.data_collection.providers.jpx import fixed_reader
from baibai_engine.data_collection.providers.jpx.models import JPXResponse
from baibai_engine.data_collection.providers.jpx.receipts import (
    complete_bundle,
    create_bundle,
    retain_bundle_response,
)
from baibai_engine.storage.snapshots.release import create_release
from baibai_engine.storage.snapshots.sources import sha256_file
from baibai_engine.storage.snapshots.writer import export_dataset_snapshot, sealed_sqlite_snapshot
from baibai_engine.storage.sqlite.source_cache.schema import open_connection
from baibai_jobs.publication.datasets import LAKE_DATASETS
from baibai_jobs.publication.policy import release_policy_for_profile

_DATASETS = ("jquants.daily_bars", "jpx.source_bundles", "jpx.source_responses")
_BODY = b"%PDF-fixed-synthetic"
_OTHER = ("pdf:20260810512346", "https://www2.jpx.co.jp/disc/12340/140120260810512346.pdf")
_START = datetime(2026, 8, 31, 23, 58, tzinfo=UTC)
_FIRST = datetime(2026, 8, 31, 23, 59, tzinfo=UTC)
_COMPLETE = datetime(2026, 9, 1, 0, 1, tzinfo=UTC)
_AS_OF = date(2026, 9, 1)


def _release(tmp_path, monkeypatch, *, missing_member=False, complete=True):
    narrow_release_policy(monkeypatch, datasets=_DATASETS)
    source = market_store(tmp_path / "original.sqlite")
    with closing(open_connection(source)) as conn:
        bundle = create_bundle(
            conn, "financial_statements", _AS_OF, _START, ((RESOURCE, URL), _OTHER)
        )
        retain_bundle_response(
            conn, bundle, RESOURCE, JPXResponse(URL, _FIRST, "application/pdf", _BODY)
        )
        retain_bundle_response(
            conn,
            bundle,
            _OTHER[0],
            JPXResponse(_OTHER[1], _COMPLETE, "application/pdf", b"%PDF-other"),
        )
        if complete:
            complete_bundle(conn, bundle)
        if missing_member:
            conn.execute(
                "DELETE FROM jpx_source_responses WHERE bundle_id=? AND resource_name=?",
                (bundle, _OTHER[0]),
            )
            conn.commit()
        # One unrelated bundle shares the target response month, another lies
        # outside the interval. Neither can contribute to a complete target.
        for received in (
            datetime(2026, 9, 15, tzinfo=UTC),
            datetime(2026, 10, 15, tzinfo=UTC),
        ):
            unrelated = create_bundle(
                conn, "financial_statements", received.date(), received, ((RESOURCE, URL),)
            )
            retain_bundle_response(
                conn,
                unrelated,
                RESOURCE,
                JPXResponse(URL, received, "application/pdf", b"%PDF-unrelated"),
            )
            complete_bundle(conn, unrelated)
    mirror = tmp_path / "mirror"
    built = datetime(2026, 10, 16, tzinfo=UTC)
    with sealed_sqlite_snapshot(sqlite_path=source, mirror_root=mirror) as snapshot:
        manifests = [
            export_dataset_snapshot(
                dataset=LAKE_DATASETS[name],
                mirror_root=mirror,
                source_snapshot=snapshot,
                producer_git_commit="a" * 40,
                build_id=f"jpx-fixed-{name.replace('.', '-')}",
                created_at=built,
            ).manifest_path
            for name in _DATASETS
        ]
    manifest_path, release = create_release(
        dataset_manifest_paths=manifests,
        mirror_root=mirror,
        release_id="jpx-balance-fixed",
        created_at=built,
        catalog=LAKE_DATASETS,
        policy=release_policy_for_profile("production"),
    )
    fixed = [
        "--release",
        release.release_id,
        "--manifest-sha256",
        sha256_file(manifest_path),
        "--mirror",
        str(mirror),
        "--bundle-started-on",
        _START.date().isoformat(),
    ]
    common = [
        "opportunity",
        "retained-jp-balance-sheet",
        "--bundle-id",
        bundle,
        "--resource-name",
        RESOURCE,
        "--as-of",
        _AS_OF.isoformat(),
        "--known-at",
        _COMPLETE.isoformat(),
    ]
    return source, common, fixed


def test_fixed_balance_reads_exact_cross_month_bundle(tmp_path, monkeypatch, capsys):
    source, common, fixed = _release(tmp_path, monkeypatch)
    materialize = fixed_reader.materialize_partitions
    scopes = []

    def scoped(cache, *, dataset, partitions):
        scopes.append(
            (dataset.name, tuple((p.values["year"], p.values["month"]) for p in partitions))
        )
        return materialize(cache, dataset=dataset, partitions=partitions)

    def pdf(stream):
        assert stream.read() == _BODY
        return SimpleNamespace(
            pages=[
                SimpleNamespace(extract_text=lambda text=text: text)
                for text in quarterly_balance_pages()
            ]
        )

    monkeypatch.setattr(fixed_reader, "materialize_partitions", scoped)
    monkeypatch.setattr(pypdf, "PdfReader", pdf)
    before = source.read_bytes()
    assert main(common + fixed) == 0
    evidence = json.loads(capsys.readouterr().out)
    assert evidence.pop("release_id") == fixed[1]
    assert evidence.pop("release_manifest_sha256") == fixed[3]
    assert evidence["source_sha256"] == hashlib.sha256(_BODY).hexdigest()
    assert evidence["received_at"] == _FIRST.isoformat().replace("+00:00", "Z")
    assert evidence["reason"] is None
    assert evidence["current_debt_components_display_sum"] == 203
    assert scopes == [
        ("jpx.source_bundles", ((2026, 8),)),
        ("jpx.source_responses", ((2026, 8), (2026, 9))),
    ]
    assert (
        main(
            [*common, "--receipts-path", str(source), "--source-sha256", evidence["source_sha256"]]
        )
        == 0
    )
    assert evidence == json.loads(capsys.readouterr().out)
    assert source.read_bytes() == before


@pytest.mark.parametrize(
    ("case", "reason", "expected_scopes"),
    [
        ("missing", "missing or unexpected resources", 2),
        ("incomplete", "bundle is incomplete", 1),
        ("late", "bundle completed after the research cutoff", 1),
        ("wrong-digest", "pinned source digest", 2),
        ("wrong-day", "named UTC start day", 1),
    ],
)
def test_fixed_balance_rejects_unbound_bundle_before_pdf(
    case, reason, expected_scopes, tmp_path, monkeypatch, capsys
):
    _, common, fixed = _release(
        tmp_path, monkeypatch, missing_member=case == "missing", complete=case != "incomplete"
    )
    materialize = fixed_reader.materialize_partitions
    scopes = []

    def scoped(cache, *, dataset, partitions):
        scopes.append(dataset.name)
        return materialize(cache, dataset=dataset, partitions=partitions)

    if case == "late":
        common[common.index("--known-at") + 1] = _FIRST.isoformat()
    elif case == "wrong-digest":
        common.extend(["--source-sha256", "a" * 64])
    elif case == "wrong-day":
        fixed[fixed.index("--bundle-started-on") + 1] = "2026-08-30"
    monkeypatch.setattr(fixed_reader, "materialize_partitions", scoped)
    monkeypatch.setattr(pypdf, "PdfReader", lambda *args: pytest.fail("unbound source reached PDF"))
    assert main(common + fixed) == 1
    output = capsys.readouterr()
    assert reason in output.err
    assert output.out == ""
    assert len(scopes) == expected_scopes
