"""同じ固定原本のSQL/native読取で、比較vintage・欠測・障害を保つ。"""

import hashlib
import io
import json
import sqlite3
import zipfile
from contextlib import closing
from datetime import date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID

import pytest
from tests.helpers.edinet_comparisons import (
    ASOF,
    AT,
    NativeOnlyConnection,
    archive,
    archive_connection,
    correction,
    fixed_archives,
    metadata,
)
from tests.helpers.edinet_documents import store_edinet_documents
from tests.helpers.edinet_research_sources import damaged_xbrl_member
from tests.helpers.r2_store import MemoryR2Store

from baibai_engine.data_collection.providers.edinet.archive_native import (
    HEAD_KEY as ARCHIVE_HEAD,
)
from baibai_engine.data_collection.providers.edinet.archive_native import (
    EdinetArchiveL1,
    NativeArchive,
)
from baibai_engine.data_collection.providers.edinet.archives import retain_source_archive
from baibai_engine.data_collection.providers.edinet.list_native import HEAD_KEY as LIST_HEAD
from baibai_engine.data_collection.providers.edinet.list_native import (
    EdinetListL1,
    NativeListReceipt,
)
from baibai_engine.data_collection.providers.edinet.models import EdinetResponse
from baibai_engine.data_collection.providers.edinet.selection import (
    select_document_candidates,
    select_folded_candidates,
)
from baibai_engine.machine_analysis.generation.edinet_inputs import (
    read_edinet_input,
    retain_edinet_input,
)
from baibai_engine.machine_analysis.observations.disclosures import edinet_document_store
from baibai_engine.machine_analysis.observations.financials import edinet_comparison_reader as owner
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.eligibility import (
    read_eligible_edinet_metrics,
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.planning import (
    make_metric_extraction_plan,
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.revision import (
    EDINET_METRIC_REVISION,
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.service import (
    _metric_record_payload,
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.write import (
    store_edinet_metrics,
)
from baibai_engine.machine_analysis.observations.financials.edinet_models import EdinetMetricRecord
from baibai_engine.storage.objects.r2 import LakePublishError
from baibai_jobs.integration.edinet_archive_native import materialize_archives
from baibai_jobs.integration.edinet_list_native import materialize_lists


@pytest.fixture(params=["sql", "native"])
def route(request):
    return request.param


@pytest.fixture
def work(tmp_path):
    with TemporaryDirectory(prefix="case-", dir=tmp_path) as directory:
        yield Path(directory)


def population(monkeypatch, documents, rows, route):
    def read_documents(connection, *, through):
        assert through == ASOF
        return documents

    monkeypatch.setattr(edinet_document_store, "read_observed_documents", read_documents)
    native = route == "native"
    bodies = {(doc, 1): body for doc, body in rows}
    with archive_connection(bodies, native=native) as connection:
        return owner.read_comparison_population(
            connection,
            as_of=ASOF,
            archives=fixed_archives(bodies)[1] if native else None,
        )


def no_parse(**kwargs):
    pytest.fail("blocked original must retain its byte hash without being parsed")


def test_unreceived_families_are_not_empty_successful_vintages(monkeypatch, route):
    assert population(monkeypatch, [metadata(), correction()], [], route) == {}


@pytest.mark.parametrize(
    "case", ["disjoint", "overlap", "unreported", "corrected", "edited_correction", "withdrawn"]
)
def test_old_metadata_edit_only_spares_an_independent_later_comparison(monkeypatch, route, case):
    current = metadata()
    edit = {
        **current,
        "docID": "S100OLD",
        "docInfoEditStatus": "1",
        "periodStart": "2024-05-01",
        "periodEnd": "2025-04-30",
        "docDescription": None,
        "submitDateTime": "2025-07-24 15:31",
        "opeDateTime": "2026-08-13 12:00",
    }
    body = archive()
    documents = [current, edit]
    if case == "overlap":
        edit["periodEnd"] = "2025-05-01"
    elif case == "unreported":
        edit["periodEnd"] = None
    elif case == "edited_correction":
        edit.update(docTypeCode="130", parentDocID=documents[0]["docID"])
    elif case == "withdrawn":
        documents[0]["withdrawalStatus"] = "2"
    elif case == "corrected":
        documents.append(correction())
    values = population(monkeypatch, documents, [("S100YRSR", body)], route)["436A"]
    assert values[0].source_sha256 == hashlib.sha256(body).hexdigest()
    if case == "disjoint":
        assert values[0].reason is None
        assert values[0].pairs
    elif case == "withdrawn":
        assert values[0].reason == "comparison_document_unavailable"
        assert not values[0].pairs
    else:
        assert all(value.reason == "comparison_document_events_unresolved" for value in values)
        assert not any(value.pairs for value in values)


def test_received_correction_keeps_missing_ancestors_and_related_descendants(monkeypatch, route):
    sibling = correction("S100NEXT", parent="S100FIX")
    sibling.update(submitDateTime="2026-07-26 15:31", secCode=None)
    unrelated = {**metadata(), "docID": "S100OTHER"}
    result = population(
        monkeypatch, [metadata(), correction(), sibling, unrelated], [("S100FIX", archive())], route
    )["436A"]
    assert [value.source_doc_id for value in result] == ["S100YRSR", "S100FIX", "S100NEXT"]
    assert result[0].reason == result[2].reason == "comparison_archive_not_received"
    assert result[0].source_sha256 is None
    assert result[1].reason is None
    assert result[1].parent_doc_id == "S100YRSR"
    assert result[1].pairs
    assert not result[0].pairs
    assert not result[2].pairs


@pytest.mark.parametrize("blocked", ["orphan_correction", "withdrawn", "unresolved_event"])
def test_blocked_received_original_retains_actual_bytes_hash(monkeypatch, blocked, route):
    original = metadata()
    selected_id = original["docID"]
    if blocked == "orphan_correction":
        selected_id = "S100FIX"
        documents = [correction(parent="S100LOST")]
        reason = "comparison_correction_ancestry_unknown"
    elif blocked == "withdrawn":
        documents = [
            original,
            {
                **original,
                "docID": "S100EVENT",
                "parentDocID": original["docID"],
                "withdrawalStatus": "1",
                "submitDateTime": "2026-07-25 15:31",
                "opeDateTime": "2026-07-25 15:31",
            },
        ]
        reason = "comparison_document_unavailable"
    else:
        documents = [
            original,
            {
                **correction("S100LOST"),
                "docInfoEditStatus": "1",
                "opeDateTime": "2026-07-25 15:31",
            },
        ]
        reason = "comparison_document_events_unresolved"
    content = b"retained blocked original is still actually read"
    monkeypatch.setattr(owner, "extract_comparisons", no_parse)
    result = population(monkeypatch, documents, [(selected_id, content)], route)["436A"]
    assert len(result) == 1
    assert result[0].source_doc_id == selected_id
    assert result[0].reason == reason
    assert result[0].source_sha256 == hashlib.sha256(content).hexdigest()
    assert not result[0].pairs


def test_retained_bad_zip_is_a_labelled_parse_reason_not_an_absent_archive(monkeypatch, route):
    content = b"not a ZIP"
    result = population(monkeypatch, [metadata()], [("S100YRSR", content)], route)["436A"]
    assert len(result) == 1
    assert result[0].reason == "zip_invalid"
    assert result[0].source_sha256 == hashlib.sha256(content).hexdigest()
    assert not result[0].pairs


@pytest.mark.parametrize("ending", [".xbrl", "_pre.xml"])
@pytest.mark.parametrize("deflate", [False, True])
def test_selected_member_damage_preserves_retained_comparison_parse_reason(
    monkeypatch, route, ending, deflate
):
    content = damaged_xbrl_member(archive(), ending, deflate=deflate)
    result = population(monkeypatch, [metadata()], [("S100YRSR", content)], route)["436A"]
    assert len(result) == 1
    assert result[0].source_sha256 == hashlib.sha256(content).hexdigest()
    assert not result[0].pairs
    if deflate:
        assert result[0].reason == "zip_invalid"
    else:
        assert "Bad CRC-32" in result[0].reason


def test_damaged_research_only_label_does_not_enter_ifrs_comparison(monkeypatch, route):
    normal = archive()
    buffer = io.BytesIO(normal)
    with zipfile.ZipFile(buffer, "a") as bundle:
        bundle.writestr("XBRL/PublicDoc/ignored_lab.xml", "<ignored/>")
    damaged = damaged_xbrl_member(buffer.getvalue(), "_lab.xml")
    expected = population(monkeypatch, [metadata()], [("S100YRSR", normal)], route)["436A"][0]
    actual = population(monkeypatch, [metadata()], [("S100YRSR", damaged)], route)["436A"][0]
    assert actual.source_sha256 == hashlib.sha256(damaged).hexdigest()
    assert actual.model_copy(update={"source_sha256": expected.source_sha256}) == expected
    assert actual.pairs


@pytest.mark.parametrize("damage", ["missing", "changed"])
@pytest.mark.parametrize("blocked", [False, True])
def test_native_member_damage_is_not_missing_acquisition_or_sql_fallback(
    monkeypatch, damage, blocked
):
    document = metadata()
    if blocked:
        document["xbrlFlag"] = "0"
    body = archive()
    store, fixed = fixed_archives({("S100YRSR", 1): body})
    key = f"l1/edinet/archives/v1/objects/{hashlib.sha256(body).hexdigest()}.zip"
    if damage == "missing":
        del store.values[key]
    else:
        store.store_object(key, b"changed")
    monkeypatch.setattr(
        edinet_document_store, "read_observed_documents", lambda *a, **k: [document]
    )
    with pytest.raises(LakePublishError):
        owner.read_comparison_population(NativeOnlyConnection(), as_of=ASOF, archives=fixed)


def test_comparison_reads_only_selected_type_one_and_keeps_publication_cutoff(monkeypatch, route):
    document = metadata()
    other = {**document, "docID": "S100OTHER", "secCode": "12340"}
    body = archive()
    retained = {
        ("S100YRSR", 1): body,
        ("S100YRSR", 5): b"unrelated CSV",
        ("S100OTHER", 1): b"unselected issuer",
    }
    store, fixed = fixed_archives(retained)
    native = route == "native"
    archives = fixed if native else None
    monkeypatch.setattr(
        edinet_document_store, "read_observed_documents", lambda *a, **k: [document, other]
    )
    parse = owner.extract_comparisons
    parsed = []

    def record_parse(**kwargs):
        parsed.append(kwargs["content"])
        return parse(**kwargs)

    monkeypatch.setattr(owner, "extract_comparisons", record_parse)
    published = datetime.fromisoformat(document["submitDateTime"] + "+09:00")
    with archive_connection(retained, native=native) as connection:
        assert (
            owner.read_comparison_population(
                connection,
                as_of=ASOF,
                tickers=("436A",),
                known_at=published - timedelta(seconds=1),
                archives=archives,
            )
            == {}
        )
        assert store.get_keys == parsed == []
        result = owner.read_comparison_population(
            connection,
            as_of=ASOF,
            tickers=("436A",),
            known_at=published,
            archives=archives,
        )
    assert set(result) == {"436A"}
    assert result["436A"][0].reason is None
    assert parsed == [body]
    assert store.get_keys == (
        [f"l1/edinet/archives/v1/objects/{hashlib.sha256(body).hexdigest()}.zip"] if native else []
    )


def test_saved_partial_pair_survives_heads_and_does_not_borrow_sql_original(work):
    store = MemoryR2Store()
    list_owner = EdinetListL1(store, work / "lists")
    list_owner.freeze(require_existing=False)
    documents = [{**metadata(), "seqNumber": 1}, {**correction(), "seqNumber": 2, "secCode": None}]
    lists = list_owner.publish(
        [
            NativeListReceipt.from_response(
                ASOF,
                EdinetResponse(
                    AT,
                    json.dumps(
                        {"metadata": {"resultset": {"count": 2}}, "results": documents}
                    ).encode(),
                ),
                UUID(int=1).hex,
            )
        ]
    )
    archive_owner = EdinetArchiveL1(store, work / "archives")
    archive_owner.initialize()
    archives = archive_owner.publish(
        [NativeArchive.from_response("S100YRSR", 1, EdinetResponse(AT, archive()))]
    )
    saved = retain_edinet_input(store, lists, archives, selected_at=AT)
    path = work / "market.sqlite"
    materialize_lists(lists, path)
    materialize_archives(archives, path)
    with closing(sqlite3.connect(path)) as connection, connection:
        expected = owner.read_comparison_population(connection, as_of=ASOF)
        retain_source_archive(connection, "S100FIX", 1, archive(), stored_on=ASOF)
    archive_owner.publish(
        [NativeArchive.from_response("S100FIX", 1, EdinetResponse(AT, archive()))]
    )
    del store.values[LIST_HEAD]
    del store.values[ARCHIVE_HEAD]
    fixed = read_edinet_input(store, saved)
    before = path.read_bytes()
    before_objects = dict(store.values)
    store.get_keys.clear()

    def deny_raw_reads(action, table, *unused):
        return (
            sqlite3.SQLITE_DENY
            if action == sqlite3.SQLITE_READ and table == "edinet_source_archives"
            else sqlite3.SQLITE_OK
        )

    with closing(sqlite3.connect(path)) as connection:
        connection.set_authorizer(deny_raw_reads)
        actual = owner.read_comparison_population(connection, as_of=ASOF, archives=fixed.archives)
    assert actual == expected
    assert actual["436A"][1].reason == "comparison_archive_not_received"
    assert path.read_bytes() == before
    assert store.values == before_objects
    assert LIST_HEAD not in store.get_keys
    assert ARCHIVE_HEAD not in store.get_keys


def test_sparse_annual_correction_reads_own_xbrl_at_cutoff_without_revising_origin(work):
    early, late = metadata(), {**correction(), "secCode": None}
    # An interim document with no security code is deliberately outside this annual rule.
    interim = {
        **late,
        "seqNumber": 1,
        "docID": "S100OTHER",
        "docTypeCode": "170",
    }
    path = work / "market.sqlite"
    store_edinet_documents(path, date(2026, 7, 24), [early])
    store_edinet_documents(path, date(2026, 7, 25), [late, interim])
    old, new = archive(), archive(replace={b"3525761000": b"3600000000"})
    with closing(sqlite3.connect(path)) as connection:
        for key, body in (("S100YRSR", old), ("S100FIX", new), ("S100OTHER", b"unrelated type")):
            retain_source_archive(connection, key, 1, body, stored_on=ASOF)
    store, fixed = fixed_archives(
        {
            ("S100YRSR", 1): old,
            ("S100FIX", 1): new,
            ("S100OTHER", 1): b"unrelated type",
        }
    )
    before = path.read_bytes(), dict(store.values)
    cutoff = datetime.fromisoformat(late["submitDateTime"] + "+09:00")
    with closing(sqlite3.connect(path)) as connection:
        early = owner.read_comparison_population(
            connection, as_of=ASOF, known_at=cutoff - timedelta(microseconds=1), archives=fixed
        )["436A"]
        assert [record.source_doc_id for record in early] == ["S100YRSR"]
        assert store.get_keys == [
            f"l1/edinet/archives/v1/objects/{hashlib.sha256(old).hexdigest()}.zip"
        ]
        native = owner.read_comparison_population(
            connection, as_of=ASOF, known_at=cutoff, tickers=("436A",), archives=fixed
        )["436A"]
        # Observe ZIP payload reads, not just the final result after Python filtering.
        opened = []

        def open_body(doc_id, body):
            opened.append(doc_id)
            return body

        connection.create_function("open_body", 2, open_body)
        connection.execute(
            "CREATE TEMP VIEW edinet_source_archives AS SELECT doc_id, source_type, "
            "open_body(doc_id, zip_content) AS zip_content FROM main.edinet_source_archives"
        )
        for tickers in (("436A",), ("436A", "8306"), None, ()):
            opened.clear()
            sql = owner.read_comparison_population(
                connection, as_of=ASOF, known_at=cutoff, tickers=tickers
            )
            assert sql == ({"436A": native} if tickers != () else {})
            assert sorted(opened) == (["S100FIX", "S100YRSR"] if tickers != () else [])
    assert native[:1] == early
    revised = native[1]
    assert revised.source_doc_id == "S100FIX"
    assert revised.parent_doc_id == "S100YRSR"
    assert revised.source_sha256 == hashlib.sha256(new).hexdigest()
    assert revised.reason is None
    assert [read.pairs[0].current.amount for read in native] == ["3525761000", "3600000000"]
    assert (path.read_bytes(), dict(store.values)) == before


@pytest.mark.parametrize(
    "damage",
    [
        "orphan",
        "future_parent",
        "withdrawn_parent",
        "conflicting_security",
        "conflicting_issuer",
        "nonannual_parent",
    ],
)
def test_sparse_correction_does_not_guess_unusable_ancestry(monkeypatch, route, damage):
    origin = metadata()
    sparse = {**correction(), "secCode": None}
    documents = [origin, sparse]
    if damage == "orphan":
        sparse["parentDocID"] = "S100MISSING"
    elif damage == "future_parent":
        origin["submitDateTime"] = "2026-07-25 15:31:00.000001"
    elif damage == "withdrawn_parent":
        origin.update(legalStatus="0", withdrawalStatus="2")
    elif damage == "conflicting_issuer":
        sparse["edinetCode"] = "E00001"
    elif damage == "nonannual_parent":
        origin["docTypeCode"] = "160"
    else:
        intermediate = correction("S100MID")
        intermediate["secCode"] = "12340"
        sparse["parentDocID"] = "S100MID"
        documents.append(intermediate)
    observed = population(
        monkeypatch,
        documents,
        [("S100YRSR", archive()), ("S100FIX", archive(replace={b"3525761000": b"3600000000"}))],
        route,
    )
    assert [row.source_doc_id for row in observed["436A"]] == ["S100YRSR"]
    assert all(row.source_doc_id != "S100FIX" for rows in observed.values() for row in rows)


def test_sparse_annual_correction_still_requires_own_xbrl_security_identity(monkeypatch, route):
    body = archive(replace={b">436A0<": b">12340<"})
    observed = population(
        monkeypatch, [metadata(), {**correction(), "secCode": None}], [("S100FIX", body)], route
    )["436A"]
    original, revised = observed
    assert original.reason == "comparison_archive_not_received"
    assert revised.source_doc_id == "S100FIX"
    assert revised.reason == "comparison_security_mismatch"
    assert revised.source_sha256 == hashlib.sha256(body).hexdigest()
    assert not revised.pairs


@pytest.mark.parametrize(
    "case",
    [
        "missing_parent",
        "withdrawn_origin",
        "late_parent_link",
        "known_withdrawal",
        "legal_status_only",
        "unrelated_parent_after_edit",
        "explicit_null_after_edit",
    ],
)
def test_explicit_withdrawal_final_graph_protects_csv_and_comparisons(work, case):
    # The saved excerpt is a real source. The withdrawal and its descendants
    # below are synthetic list events, not reports ever attributed to the issuer.
    root = metadata() | {"doc_date": "2026-07-24"}
    child = correction() | {"doc_date": "2026-07-25"}
    grandchild = correction("S100NEXT", "S100FIX") | {
        "doc_date": "2026-07-26",
        "submitDateTime": "2026-07-26 15:31",
    }
    unrelated = metadata() | {
        "doc_date": "2026-07-24",
        "docID": "S100OTHER",
        "seqNumber": 243,
        "secCode": "83060",
        "edinetCode": "E03606",
    }
    withdrawal = {
        "doc_date": "2026-07-27",
        "seqNumber": 1,
        "docID": "S100EVENT",
        "parentDocID": root["docID"],
        "withdrawalStatus": "1",
        "docInfoEditStatus": "0",
        "disclosureStatus": "0",
        "legalStatus": "0",
        "opeDateTime": "2026-07-27 10:00",
    }
    edit = child | {
        "doc_date": "2026-07-27",
        "seqNumber": 2,
        "opeDateTime": "2026-07-27 11:00",
        "docInfoEditStatus": "1",
    }
    healthy = [root, child, grandchild, unrelated]
    if case == "missing_parent":
        documents = [child, grandchild, unrelated, withdrawal]
    elif case == "withdrawn_origin":
        documents = [root | {"withdrawalStatus": "2"}, *healthy[1:]]
    elif case == "late_parent_link":
        documents = [root, child | {"parentDocID": None}, grandchild, unrelated, withdrawal, edit]
    elif case == "known_withdrawal":
        documents = [*healthy, withdrawal]
    elif case == "legal_status_only":
        documents = [root | {"legalStatus": "0"}, *healthy[1:]]
    elif case == "explicit_null_after_edit":
        documents = [child, grandchild, unrelated, withdrawal, edit | {"parentDocID": None}]
    else:
        # The missing parent's notification cannot invalidate a different final,
        # explicitly corrected ancestry. No guessed cancellation of the later edit.
        alternate = root | {"docID": "S100ALT", "seqNumber": 244}
        documents = [
            alternate,
            child,
            grandchild,
            unrelated,
            withdrawal,
            edit | {"parentDocID": "S100ALT"},
        ]
    withdrawn = case not in {
        "legal_status_only",
        "unrelated_parent_after_edit",
        "explicit_null_after_edit",
    }

    path = work / "withdrawal-market.sqlite"
    for day in sorted({d["doc_date"] for d in documents}):
        rows = [d for d in documents if d["doc_date"] == day]
        store_edinet_documents(
            path,
            date.fromisoformat(day),
            rows,
            response_json=json.dumps(
                {"metadata": {"resultset": {"count": len(rows)}}, "results": rows}
            ),
        )
    # A valid older metric can otherwise be silently reused for the grandchild.
    previous = select_document_candidates(healthy)
    metric_rows = []
    for candidate in previous.candidates.values():
        record = EdinetMetricRecord(
            ticker=candidate.ticker,
            source_doc_id=candidate.doc_id,
            document_type=candidate.doc_type_code,
            source_submit_datetime=candidate.submit_datetime,
            source_period_start=candidate.period_start,
            source_period_end=candidate.period_end,
            ocf_ttm=100,
        )
        metric_rows.append(
            _metric_record_payload(
                record,
                extractor_revision=EDINET_METRIC_REVISION,
                source_document_revision=candidate.source_document_revision,
            )
        )
    assert store_edinet_metrics(path, ASOF, metric_rows) == 2
    raw = archive()
    bodies = {
        (d["docID"], 1): raw for d in documents if d["docID"] in {"S100YRSR", "S100FIX", "S100NEXT"}
    }
    with closing(sqlite3.connect(path)) as connection:
        for (doc_id, source_type), body in bodies.items():
            retain_source_archive(connection, doc_id, source_type, body, stored_on=ASOF)
        connection.commit()
    store, fixed = fixed_archives(bodies)
    before = path.read_bytes(), dict(store.values)
    with closing(sqlite3.connect(path)) as connection:
        history = edinet_document_store.ObservedFilingHistory.read(connection, through=ASOF)
        selection = select_folded_candidates(history.filings, history.quarantined)
        plan = make_metric_extraction_plan(
            selection=selection, baseline=None, extractor_revision=EDINET_METRIC_REVISION
        )
        sql = owner.read_comparison_population(connection, as_of=ASOF, filing_history=history)
        native = owner.read_comparison_population(
            connection, as_of=ASOF, filing_history=history, archives=fixed
        )
    assert sql == native
    if case == "withdrawn_origin":
        # The refreshed origin is already unavailable. Its other original flags
        # are evidence, not an excuse to synthesize a separate operation.
        original = next(row for row in history.filings if row["docID"] == "S100YRSR")
        assert original["legalStatus"] == root["legalStatus"]
    assert selection.candidates["8306"].doc_id == "S100OTHER"
    assert "8306" in read_eligible_edinet_metrics(path, ASOF, filing_history=history)
    ids = {row.source_doc_id: row for row in sql["436A"]}
    for doc_id in ("S100FIX", "S100NEXT"):
        assert ids[doc_id].source_sha256 == hashlib.sha256(raw).hexdigest()
    if withdrawn:
        assert "436A" not in selection.candidates
        assert all(candidate.ticker != "436A" for candidate in plan.archive_candidates)
        assert "436A" not in read_eligible_edinet_metrics(path, ASOF, filing_history=history)
        for doc_id in ("S100FIX", "S100NEXT"):
            assert ids[doc_id].reason == "comparison_document_unavailable"
            assert not ids[doc_id].pairs
    elif case == "explicit_null_after_edit":
        # An explicit later metadata correction removed the known final link.
        # Do not invent a withdrawal timestamp for that now-unresolved ancestry.
        folded = {row["docID"]: row for row in history.filings}
        assert folded["S100FIX"]["parentDocID"] is None
        assert folded["S100FIX"]["withdrawalStatus"] == "0"
        assert folded["S100NEXT"]["withdrawalStatus"] == "0"
    else:
        assert selection.candidates["436A"].doc_id == "S100NEXT"
        assert any(candidate.ticker == "436A" for candidate in plan.archive_candidates)
        assert "436A" in read_eligible_edinet_metrics(path, ASOF, filing_history=history)
        assert ids["S100FIX"].pairs
        assert ids["S100NEXT"].pairs
    if case in {"missing_parent", "unrelated_parent_after_edit", "explicit_null_after_edit"}:
        assert len(history.quarantined) == 1
        assert history.quarantined[0].target_doc_id == "S100YRSR"
    else:
        assert not history.quarantined
    assert (path.read_bytes(), dict(store.values)) == before
