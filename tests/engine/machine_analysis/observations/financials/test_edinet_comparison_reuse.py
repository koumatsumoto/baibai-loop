"""金額の根拠と確定非対象を分け、当日の文書状態・原本の選択を保つ。"""

import copy
import hashlib
from datetime import UTC, datetime, timedelta

import pytest
from tests.helpers.edinet_comparisons import (
    ASOF,
    archive,
    archive_connection,
    correction,
    fixed_archives,
    metadata,
    serialized,
)

from baibai_engine.machine_analysis.models.company_financials.reported_comparisons import (
    reported_filing_comparisons,
)
from baibai_engine.machine_analysis.observations.disclosures import edinet_document_store
from baibai_engine.machine_analysis.observations.financials import edinet_comparison_reader as owner
from baibai_engine.machine_analysis.observations.financials import edinet_comparisons as extraction
from baibai_engine.storage.objects.r2 import LakePublishError


@pytest.fixture
def read(monkeypatch):
    counts = {"extract": 0, "xml": 0}
    original_extract = owner.extract_comparisons
    original_instance = extraction.read_instance

    def counted_extract(**kwargs):
        counts["extract"] += 1
        return original_extract(**kwargs)

    def counted_instance(*args, **kwargs):
        counts["xml"] += 1
        return original_instance(*args, **kwargs)

    monkeypatch.setattr(owner, "extract_comparisons", counted_extract)
    monkeypatch.setattr(extraction, "read_instance", counted_instance)

    def run(documents, bodies, *, seeds=(), route="native", fixed=None, **kwargs):
        counts.update(extract=0, xml=0)
        retained = {(doc, 1): body for doc, body in bodies}
        store, archives = fixed or fixed_archives(retained)
        store.get_keys.clear()
        monkeypatch.setattr(
            edinet_document_store, "read_observed_documents", lambda *a, **k: documents
        )
        with archive_connection(retained, native=route == "native") as connection:
            result = owner.read_comparison_population(
                connection,
                as_of=kwargs.pop("as_of", ASOF),
                archives=archives if route == "native" else None,
                prior_observations=seeds,
                **kwargs,
            )
        return result, dict(counts), store.get_keys

    return run


@pytest.mark.parametrize("route", ["native", "sql"])
@pytest.mark.parametrize("day_change", [0, 1])
@pytest.mark.parametrize("standard", ["IFRS", "Japan GAAP", "US GAAP"])
def test_eligible_seed_preserves_evidence_and_reads_only_the_required_bodies(
    read, route, day_change, standard
):
    replacement = {b">IFRS<": f">{standard}<".encode()}
    bodies = [
        ("S100YRSR", archive(replace=replacement)),
        ("S100YV6Y", archive("S100YV6Y", replace=replacement)),
    ]
    documents = [metadata(), metadata("S100YV6Y")]
    cold, counts, gets = read(documents, bodies, route=route)
    assert counts == {"extract": 2, "xml": 2}
    assert len(gets) == (2 if route == "native" else 0)
    seeds = [item.model_dump(mode="json") for items in cold.values() for item in items]
    warm, counts, gets = read(
        documents,
        bodies,
        route=route,
        seeds=iter(seeds),
        as_of=ASOF + timedelta(days=day_change),
        known_at=datetime(2026, 10, 31, tzinfo=UTC),
    )
    assert counts == {"extract": 0, "xml": 0}
    assert len(gets) == (2 if route == "native" and standard == "IFRS" else 0)
    assert serialized(warm) == serialized(cold)
    if standard == "IFRS":
        assert warm["436A"][0].pairs[0].current.amount == "3525761000"
        assert warm["436A"][0].pairs[0].current.decimals == "-3"
    else:
        assert warm["436A"][0].reason == "comparison_accounting_standard_non_ifrs"
        assert not warm["436A"][0].pairs


@pytest.mark.parametrize(
    "damage",
    [
        "revision_missing",
        "revision_old",
        "sha_missing",
        "sha_changed",
        "ticker",
        "doc_id",
        "submitted",
        "document_type",
        "unknown_field",
        "missing_default",
        "missing_operand_default",
        "malformed_amount",
        "invalid_decimal",
        "nan",
        "infinity",
        "empty_pairs",
        "missing_metric",
        "unknown_basis",
        "unknown_period",
        "future_period",
        "inconsistent_period",
        "missing_locator",
        "prior_period",
        "missing_pair_without_reason",
        "complete_pair_with_reason",
        "issuer_mismatch",
        "reason",
        "duplicate",
    ],
)
def test_invalid_or_ambiguous_seed_falls_back_to_exact_cold_parse(read, damage):
    bodies = [("S100YRSR", archive())]
    cold, _, _ = read([metadata()], bodies)
    seed = cold["436A"][0].model_dump(mode="json")
    if damage == "revision_missing":
        del seed["extractor_revision"]
    elif damage == "revision_old":
        seed["extractor_revision"] = "old"
    elif damage == "sha_missing":
        seed["source_sha256"] = None
    elif damage == "sha_changed":
        seed["source_sha256"] = "0" * 64
    elif damage == "ticker":
        seed["ticker"] = "1111"
    elif damage == "doc_id":
        seed["source_doc_id"] = "S100OTHER"
    elif damage == "submitted":
        seed["source_submit_datetime"] = "2026-07-26T15:31:00+09:00"
    elif damage == "document_type":
        seed["document_type"] = "160"
    elif damage == "unknown_field":
        seed["unknown"] = "untrusted"
    elif damage == "missing_default":
        del seed["pairs"]
    elif damage == "missing_operand_default":
        del seed["pairs"][0]["current"]["currency"]
    elif damage == "malformed_amount":
        seed["pairs"][0]["current"]["amount"] = {"number": 3525761000}
    elif damage in {"invalid_decimal", "nan", "infinity"}:
        seed["pairs"][0]["current"]["amount"] = {
            "invalid_decimal": "not-a-number",
            "nan": "NaN",
            "infinity": "Infinity",
        }[damage]
    elif damage == "empty_pairs":
        seed["pairs"] = []
    elif damage == "missing_metric":
        seed["pairs"].pop()
    elif damage == "unknown_basis":
        seed["statement_basis"] = None
    elif damage == "unknown_period":
        seed["current_period_end"] = None
    elif damage == "future_period":
        seed["current_period_end"] = "2027-04-30"
    elif damage == "inconsistent_period":
        seed["pairs"][0]["current"]["period_end"] = "2025-04-30"
    elif damage == "missing_locator":
        seed["pairs"][0]["current"]["locators"] = []
    elif damage == "prior_period":
        seed["pairs"][0]["comparative"]["period_end"] = "2023-04-30"
    elif damage == "missing_pair_without_reason":
        seed["pairs"][0]["current"] = None
    elif damage == "complete_pair_with_reason":
        seed["pairs"][0]["reason"] = "comparison_operand_not_observed"
    elif damage == "issuer_mismatch":
        seed["pairs"][0]["comparative"]["issuer_id"] = "different-issuer"
    elif damage == "reason":
        seed["reason"] = "comparison_document_unavailable"
    seeds = [seed, copy.deepcopy(seed)] if damage == "duplicate" else [seed]
    result, counts, gets = read([metadata()], bodies, seeds=seeds)
    assert counts == {"extract": 1, "xml": 1}
    assert len(gets) == 1
    assert serialized(result) == serialized(cold)


@pytest.mark.parametrize("clock", ["as_of", "known_at"])
def test_mixed_saved_filings_reuse_only_currently_eligible_originals(read, clock):
    documents = [metadata(), metadata("S100YV6Y")]
    bodies = [(doc["docID"], archive(doc["docID"])) for doc in documents]
    previous, _, _ = read(documents, bodies)
    early, later = previous["436A"][0], previous["1605"][0]
    assert early.source_submit_datetime < later.source_submit_datetime
    cutoff = (
        later.source_submit_datetime.date() - timedelta(days=1)
        if clock == "as_of"
        else later.source_submit_datetime - timedelta(seconds=1)
    )
    seeds = [filing.model_dump(mode="json") for filing in (early, later)]
    warm, counts, gets = read(documents, bodies, seeds=seeds, **{clock: cutoff})
    assert serialized(warm) == serialized({"436A": (early,)})
    assert counts == {"extract": 0, "xml": 0}
    assert len(gets) == 1


@pytest.mark.parametrize("cutoff", ["asof", "known_at", "ticker"])
@pytest.mark.parametrize("standard", ["IFRS", "Japan GAAP"])
def test_fresh_publication_and_subject_cutoffs_do_not_consume_seed_or_body(read, cutoff, standard):
    bodies = [("S100YRSR", archive(replace={b">IFRS<": f">{standard}<".encode()}))]
    cold, _, _ = read([metadata()], bodies)
    stamp = cold["436A"][0].source_submit_datetime

    def forbidden_seed():
        pytest.fail("no eligible document needs optional saved evidence")
        yield {}  # pragma: no cover

    kwargs = (
        {"as_of": stamp.date() - timedelta(days=1)}
        if cutoff == "asof"
        else {"known_at": stamp - timedelta(microseconds=1)}
        if cutoff == "known_at"
        else {"tickers": ("1111",)}
    )
    result, counts, gets = read([metadata()], bodies, seeds=forbidden_seed(), **kwargs)
    assert result == {}
    assert counts == {"extract": 0, "xml": 0}
    assert not gets


@pytest.mark.parametrize("blocked", ["unavailable", "withdrawn", "quarantined", "orphan"])
@pytest.mark.parametrize("standard", ["IFRS", "Japan GAAP"])
def test_current_document_reason_overrides_old_seed_without_skipping_get(read, blocked, standard):
    original = metadata()
    target = correction() if blocked == "orphan" else original
    body = archive(replace={b">IFRS<": f">{standard}<".encode()})
    bodies = [(target["docID"], body)]
    cold, _, _ = read([original, target], bodies)
    seeds = [value.model_dump(mode="json") for value in cold["436A"]]
    if blocked == "unavailable":
        documents = [{**original, "xbrlFlag": "0"}]
        reason = "comparison_document_unavailable"
    elif blocked == "withdrawn":
        documents = [
            original,
            {
                **original,
                "docID": "S100EVENT",
                "parentDocID": original["docID"],
                "withdrawalStatus": "1",
                "opeDateTime": "2026-07-26 15:31",
            },
        ]
        reason = "comparison_document_unavailable"
    elif blocked == "quarantined":
        documents = [original, {**correction("S100LOST"), "docInfoEditStatus": "1"}]
        reason = "comparison_document_events_unresolved"
    else:
        documents = [correction(parent="S100LOST")]
        reason = "comparison_correction_ancestry_unknown"
    result, counts, gets = read(documents, bodies, seeds=seeds)
    assert counts == {"extract": 0, "xml": 0}
    assert len(gets) == 1
    assert result["436A"][0].reason == reason
    assert not result["436A"][0].pairs
    assert result["436A"][0].source_sha256 == hashlib.sha256(body).hexdigest()


@pytest.mark.parametrize("standard", ["IFRS", "Japan GAAP"])
def test_parent_and_family_membership_are_recomputed_from_current_documents(read, standard):
    bodies = [("S100FIX", archive(replace={b">IFRS<": f">{standard}<".encode()}))]
    cold, _, _ = read([metadata(), correction()], bodies)
    seeds = [value.model_dump(mode="json") for value in cold["436A"]]
    documents = [
        {**metadata(), "docID": "S100OTHER"},
        correction(parent="S100OTHER"),
    ]
    result, counts, gets = read(documents, bodies, seeds=seeds)
    assert counts == {"extract": 0, "xml": 0}
    assert len(gets) == 1
    assert [value.source_doc_id for value in result["436A"]] == ["S100OTHER", "S100FIX"]
    assert result["436A"][0].reason == "comparison_archive_not_received"
    assert result["436A"][1].parent_doc_id == "S100OTHER"
    assert result["436A"][1].pairs == cold["436A"][1].pairs


@pytest.mark.parametrize("damage", ["missing", "changed"])
@pytest.mark.parametrize("blocked", [False, True])
@pytest.mark.parametrize("standard", ["IFRS", "Japan GAAP"])
def test_only_unchanged_non_ifrs_result_is_independent_of_the_physical_copy(
    read, damage, blocked, standard
):
    body = archive(replace={b">IFRS<": f">{standard}<".encode()})
    bodies = [("S100YRSR", body)]
    cold, _, _ = read([metadata()], bodies)
    store, fixed = fixed_archives({("S100YRSR", 1): body})
    key = f"l1/edinet/archives/v1/objects/{hashlib.sha256(body).hexdigest()}.zip"
    if damage == "missing":
        del store.values[key]
    else:
        store.store_object(key, b"changed original")
    document = {**metadata(), "xbrlFlag": "0"} if blocked else metadata()
    seeds = [cold["436A"][0].model_dump(mode="json")]
    if standard != "IFRS" and not blocked:
        result, counts, gets = read([document], bodies, seeds=seeds, fixed=(store, fixed))
        assert serialized(result) == serialized(cold)
        assert counts == {"extract": 0, "xml": 0}
        assert not gets
        with pytest.raises(LakePublishError, match="missing or changed"):
            fixed.read_xbrl_zip("S100YRSR")
        seeds = []  # cold rebuild also opens the physical copy.
    with pytest.raises(LakePublishError, match="missing or changed"):
        read([document], bodies, seeds=seeds, fixed=(store, fixed))
    assert store.get_keys == [key]


@pytest.mark.parametrize("change", ["amount", "future_period", "non_ifrs"])
def test_changed_fixed_body_is_parsed_even_when_old_success_exists(read, change):
    cold, _, _ = read([metadata()], [("S100YRSR", archive())])
    replacement = {
        "amount": {b"3525761000": b"3525761001"},
        "future_period": {b"2026-04-30": b"2027-04-30"},
        "non_ifrs": {b">IFRS<": b">JP<"},
    }[change]
    bodies = [("S100YRSR", archive(replace=replacement))]
    expected, _, _ = read([metadata()], bodies)
    result, counts, gets = read(
        [metadata()], bodies, seeds=[cold["436A"][0].model_dump(mode="json")]
    )
    assert counts == {"extract": 1, "xml": 1}
    assert len(gets) == 1
    assert serialized(result) == serialized(expected)
    if change == "amount":
        assert result["436A"][0].pairs[0].current.amount == "3525761001"
    else:
        assert result["436A"][0].reason is not None


def test_same_zip_does_not_share_success_across_ticker_or_document_identity(read):
    body = archive()
    cold, _, _ = read([metadata()], [("S100YRSR", body)])
    other = {**metadata(), "docID": "S100OTHER", "secCode": "11110"}
    documents = [metadata(), other]
    bodies = [("S100YRSR", body), ("S100OTHER", body)]
    result, counts, gets = read(documents, bodies, seeds=[cold["436A"][0].model_dump(mode="json")])
    assert counts == {"extract": 1, "xml": 1}
    assert len(gets) == 2
    assert result["436A"] == cold["436A"]
    assert result["1111"][0].reason == "comparison_security_mismatch"


@pytest.mark.parametrize("standard", ["JP", "unknown", "", " "])
def test_unknown_or_empty_accounting_standard_is_retried(read, standard):
    bodies = [("S100YRSR", archive(replace={b">IFRS<": f">{standard}<".encode()}))]
    cold, _, _ = read([metadata()], bodies)
    result, counts, gets = read(
        [metadata()], bodies, seeds=[cold["436A"][0].model_dump(mode="json")]
    )
    assert counts == {"extract": 1, "xml": 1}
    assert len(gets) == 1
    assert result == cold


@pytest.mark.parametrize(
    "damage",
    [
        {"extractor_revision": "edinet-ifrs-statement-comparisons-v2-consolidated-annual"},
        {"source_sha256": None},
        {"source_sha256": "0" * 64},
        {"source_doc_id": "S100OTHER"},
        {"ticker": "1111"},
        {"source_submit_datetime": "2026-07-26T15:31:00+09:00"},
        {"document_type": "160"},
        {"accounting_standard": "IFRS"},
        {"statement_basis": "consolidated"},
        {"current_period_start": "2025-05-01"},
        {"current_period_end": "2026-04-30"},
        {"pairs": [{"metric": "sales", "reason": "comparison_operand_not_observed"}]},
        {"reason": "comparison_accounting_standard_unsupported"},
        {"reason": "comparison_archive_not_received"},
        {"reason": "comparison_dei_unknown"},
        {"reason": "comparison_main_statement_unknown"},
        {"unknown": "untrusted"},
    ],
)
def test_non_ifrs_seed_must_match_a_supported_revision_and_be_determinate(read, damage):
    bodies = [("S100YRSR", archive(replace={b">IFRS<": b">Japan GAAP<"}))]
    cold, _, _ = read([metadata()], bodies)
    seed = {**cold["436A"][0].model_dump(mode="json"), **damage}
    result, counts, gets = read([metadata()], bodies, seeds=[seed])
    assert counts == {"extract": 1, "xml": 1}
    assert len(gets) == 1
    assert serialized(result) == serialized(cold)


@pytest.mark.parametrize("doc", ["S100YG7Z", "S100YV6Y"])
@pytest.mark.parametrize("standard", ["IFRS", "Japan GAAP"])
@pytest.mark.parametrize(
    "revision",
    [
        "edinet-ifrs-statement-comparisons-v6-annual-single-statement",
        "edinet-ifrs-statement-comparisons-v7-interim-single-statement",
    ],
)
def test_previous_revision_only_reuses_determinate_non_ifrs_without_reading_zip(
    read, standard, doc, revision
):
    body = archive(doc, replace={b">IFRS<": f">{standard}<".encode()})
    documents = [
        {
            **metadata(doc),
            "legalStatus": "1",
            "disclosureStatus": "0",
            "withdrawalStatus": "0",
            "docInfoEditStatus": "0",
        }
    ]
    bodies = [(doc, body)]
    cold, counts, gets = read(documents, bodies)
    assert counts == {"extract": 1, "xml": 1}
    assert len(gets) == 1
    (item,) = next(iter(cold.values()))
    assert item.reason == (None if standard == "IFRS" else extraction.CONFIRMED_NON_IFRS)
    seed = {
        **item.model_dump(mode="json"),
        "extractor_revision": revision,
    }
    warm, counts, gets = read(documents, bodies, seeds=[seed])
    expected_reads = int(standard == "IFRS")
    assert counts == {"extract": expected_reads, "xml": expected_reads}
    assert len(gets) == expected_reads
    assert serialized(warm) == serialized(cold)


def test_new_revenue_line_recovers_v7_partial_pair_from_retained_archive(read):
    doc = "S100Z3FV"
    row = dict(
        metadata(doc),
        legalStatus="1",
        disclosureStatus="0",
        withdrawalStatus="0",
        docInfoEditStatus="0",
    )
    documents, bodies = [row], [(doc, archive(doc))]
    cold, _, _ = read(documents, bodies)
    (filing,) = cold["6030"]
    assert filing.pairs[0].reason is None
    old = filing.model_dump(mode="json")
    old["extractor_revision"] = "edinet-ifrs-statement-comparisons-v7-interim-single-statement"
    old["pairs"][0].update(current=None, comparative=None, reason="comparison_operand_not_observed")
    for seed, parses in ((old, 1), (filing.model_dump(mode="json"), 0)):
        result, counts, _ = read(documents, bodies, seeds=[seed])
        assert serialized(result) == serialized(cold)
        assert counts == {"extract": parses, "xml": parses}


def test_interim_combined_statement_recovers_then_reuses_the_same_zip(read):
    doc = "S100YV6Y"
    original = b"rol_CondensedSemiAnnualConsolidatedStatementOfProfitOrLossIFRS"
    combined = (
        b"rol_CondensedSemiAnnualConsolidatedStatementOfComprehensiveIncomeSingleStatementIFRS"
    )
    bodies = [(doc, archive(doc, replace={original: combined}))]
    documents = [metadata(doc)]
    cold, _, _ = read(documents, bodies)
    (filing,) = cold["1605"]
    assert filing.reason is None
    prior = filing.model_copy(
        update={
            "extractor_revision": "edinet-ifrs-statement-comparisons-v6-annual-single-statement",
            "reason": "comparison_main_statement_unknown",
            "current_period_start": None,
            "current_period_end": None,
            "pairs": (),
        }
    )
    for seed, expected_parses in ((prior, 1), (filing, 0)):
        result, counts, gets = read(documents, bodies, seeds=[seed.model_dump(mode="json")])
        assert serialized(result) == serialized(cold)
        assert counts == {"extract": expected_parses, "xml": expected_parses}
        assert len(gets) == 1


def test_new_correction_and_changed_fixed_body_are_reparsed_without_mutating_old_seed(read):
    body = archive(replace={b">IFRS<": b">Japan GAAP<"})
    cold, _, _ = read([metadata()], [("S100YRSR", body)])
    seeds = [cold["436A"][0].model_dump(mode="json")]
    saved = copy.deepcopy(seeds)
    documents = [metadata(), correction()]
    bodies = [("S100YRSR", body), ("S100FIX", archive())]
    expected, _, _ = read(documents, bodies)
    result, counts, gets = read(documents, bodies, seeds=seeds)
    assert counts == {"extract": 1, "xml": 1}
    assert len(gets) == 1
    assert serialized(result) == serialized(expected)
    assert result["436A"][0] == cold["436A"][0]
    assert result["436A"][1].reason is None
    assert result["436A"][1].parent_doc_id == "S100YRSR"
    # Even the same docID must be reparsed if the fixed body's hash changes.
    replacement = [("S100YRSR", archive())]
    expected, _, _ = read([metadata()], replacement)
    result, counts, gets = read([metadata()], replacement, seeds=seeds)
    assert counts == {"extract": 1, "xml": 1}
    assert len(gets) == 1
    assert serialized(result) == serialized(expected)
    assert seeds == saved


def test_non_ifrs_membership_preserves_only_its_actual_fixed_document_family(read):
    body = archive(replace={b">IFRS<": b">US GAAP<"})
    cold, _, _ = read([metadata()], [("S100YRSR", body)])
    seed = cold["436A"][0].model_dump(mode="json")
    family = [metadata(), correction()]
    expected, _, _ = read(family, [("S100YRSR", body)])
    result, _, gets = read(family, [("S100YRSR", body)], seeds=[seed])
    assert not gets
    assert serialized(result) == serialized(expected)
    assert result["436A"][1].reason == "comparison_archive_not_received"
    # Same id and even the same bytes on the unrelated CSV route are not a type=1 receipt.
    result, counts, gets = read(
        family, [], seeds=[seed], fixed=fixed_archives({("S100YRSR", 5): body})
    )
    assert result == {}
    assert counts == {"extract": 0, "xml": 0}
    assert not gets


def test_numeric_seed_does_not_suppress_transport_failure_and_next_retry(read, monkeypatch):
    body = archive()
    bodies = [("S100YRSR", body)]
    cold, _, _ = read([metadata()], bodies)
    seeds = [cold["436A"][0].model_dump(mode="json")]
    store, fixed = fixed_archives({("S100YRSR", 1): body})
    original = store.get_bytes

    def unavailable(key):
        original(key)
        raise RuntimeError("temporary transport failure")

    monkeypatch.setattr(store, "get_bytes", unavailable)
    with pytest.raises(RuntimeError, match="temporary transport failure"):
        read([metadata()], bodies, seeds=seeds, fixed=(store, fixed))
    assert len(store.get_keys) == 1
    monkeypatch.setattr(store, "get_bytes", original)
    result, counts, gets = read([metadata()], bodies, seeds=seeds, fixed=(store, fixed))
    assert counts == {"extract": 0, "xml": 0}
    assert len(gets) == 1
    assert serialized(result) == serialized(cold)


@pytest.mark.parametrize("partial", ["nil", "missing", "conflict"])
def test_legitimate_partial_operands_remain_reusable_with_exact_output(read, partial):
    fact = (
        b'<jpigp_cor:NetSalesIFRS contextRef="CurrentYearDuration_NonConsolidatedMember" '
        b'decimals="-3" unitRef="JPY">3525761000</jpigp_cor:NetSalesIFRS>'
    )
    replacement = {
        "nil": fact.replace(b'unitRef="JPY">3525761000', b'unitRef="JPY" xsi:nil="true">'),
        "missing": b"",
        "conflict": fact + fact.replace(b"3525761000", b"3525761001"),
    }[partial]
    bodies = [("S100YRSR", archive(replace={fact: replacement}))]
    cold, counts, _ = read([metadata()], bodies)
    assert counts == {"extract": 1, "xml": 1}
    before = cold["436A"][0]
    assert before.reason is None
    assert before.pairs[0].reason is not None
    result, counts, gets = read([metadata()], bodies, seeds=[before.model_dump(mode="json")])
    assert counts == {"extract": 0, "xml": 0}
    assert len(gets) == 1
    assert serialized(result) == serialized(cold)
    assert reported_filing_comparisons(
        result["436A"], ticker="436A", as_of=ASOF
    ) == reported_filing_comparisons((before,), ticker="436A", as_of=ASOF)
