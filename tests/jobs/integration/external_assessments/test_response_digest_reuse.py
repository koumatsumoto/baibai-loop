"""The exact bundle digest is shared while native intake and retained readback remain separate."""

from contextlib import contextmanager
from datetime import timedelta
from uuid import uuid4

import pytest
from tests.helpers.external_assessment_publication import (
    RECEIVED,
    _stage,
    fixed_native_reader,
    pair_responses,
    retain_fixture_originals,
)
from tests.helpers.external_assessment_publication import publication as publication

from baibai_engine.data_collection.receipts.public_pages.receipt_set import receipt_header_identity
from baibai_engine.data_collection.receipts.public_pages.receipts import response_digest
from baibai_engine.machine_analysis.observations.external_assessments.normalization.decode import (
    decode_attempt,
)
from baibai_engine.storage.snapshots.retained_rows import take_proof
from baibai_jobs.acquisition.external_assessments.cohorts import make_plan, new_result
from baibai_jobs.acquisition.external_assessments.staging import CohortStage, read_stages
from baibai_jobs.integration import external_assessments as integration
from baibai_jobs.publication.receipt_set import receipt_intake


@pytest.fixture
def originals(publication):
    store, *_ = publication
    plan = make_plan(
        run_id="digest-reuse",
        tickers=("6758", "7203"),
        sources=("monex", "rakuten", "kabumap", "minkabu"),
        cohort_size=1,
        universe_binding="fixed-test-universe",
        collector_binding="fixed-test-collector",
    )
    bundles, observations = [], []
    for cohort in plan.cohorts:
        entries, responses = [], []
        for source, ticker in cohort.pairs:
            pair = pair_responses(
                source,
                ticker,
                received_at_utc=RECEIVED + timedelta(days=cohort.index),
                value="--" if ticker == "6758" else None,
            )
            observation = decode_attempt(pair)
            responses.extend(pair)
            observations.append(observation)
            entries.append((source, ticker, "observed", pair[0].attempt_id, observation, 200))
        _stage(store, plan, cohort.index, entries, responses)
        bundles.append(tuple(responses))
    stages = read_stages(store, plan)
    expected = {
        stages[index][0].raw_bundle_keys[0]: {
            item.receipt_id: response_digest(item) for item in responses
        }
        for index, responses in enumerate(bundles)
    }
    return plan, stages, bundles, tuple(observations), expected


@contextmanager
def _intake(publication):
    store, _, _, database, mirror, _ = publication
    with fixed_native_reader(store, database, mirror) as reader:
        proof = None if reader.raw is None else take_proof(mirror, reader.release.manifest_sha256)
        with receipt_intake(reader, proof=proof) as intake:
            yield intake
            intake.finish(build_id=f"digest-{uuid4().hex}", producer_git_commit="a" * 40)


@pytest.mark.parametrize("acknowledged", [False, True])
def test_import_shares_each_bundle_digest_without_changing_receipts(
    publication, originals, mocker, acknowledged
):
    store, *_ = publication
    plan, stages, bundles, observations, expected = originals
    if acknowledged:
        retain_fixture_originals(publication, tuple(item for bundle in bundles for item in bundle))
        for key in expected:
            store.delete_object(key)
    digest_calls = mocker.spy(integration, "equity_web_response_digest")
    retained, bundle_receipts = (set(), {}), {}
    digests = {
        identity: digest for values in expected.values() for identity, digest in values.items()
    }
    with _intake(publication) as intake:
        retained_calls = mocker.spy(intake, "retain")
        actual = integration._import_confirmed_originals(
            store,
            plan,
            stages,
            retained=retained,
            acknowledged=expected if acknowledged else None,
            bundle_receipts=bundle_receipts,
            intake=intake,
        )
        assert actual == (0 if acknowledged else len(digests), digests, observations)
        assert retained_calls.call_count == (0 if acknowledged else len(bundles))
    assert retained == ({(2026, 9), (2026, 10)}, digests)
    assert bundle_receipts == expected
    assert sorted(call.args[0].receipt_id for call in digest_calls.call_args_list) == sorted(
        digests
    )


def test_selected_attempt_failure_rolls_back_the_native_transaction(
    publication, originals, monkeypatch
):
    store, _, _, database, mirror, _ = publication
    plan, stages, _, _, _ = originals
    with fixed_native_reader(store, database, mirror) as reader:
        before = receipt_header_identity(reader.connection)

        def fail_inside_intake():
            with receipt_intake(reader, proof=None) as intake:
                original_read = intake.read

                def stop(identities):
                    original_read(identities)
                    raise ValueError("incomplete original")

                monkeypatch.setattr(intake, "read", stop)
                integration._import_confirmed_originals(
                    store, plan, stages, retained=(set(), {}), bundle_receipts={}, intake=intake
                )

        with pytest.raises(ValueError, match="incomplete original"):
            fail_inside_intake()
        assert receipt_header_identity(reader.connection) == before


def test_acknowledged_digest_mismatch_still_stops_before_import(publication, originals):
    store, _, _, database, mirror, _ = publication
    plan, stages, bundles, _, expected = originals
    retain_fixture_originals(publication, tuple(item for bundle in bundles for item in bundle))
    first = next(iter(expected.values()))
    first[next(iter(first))] = "0" * 64
    with fixed_native_reader(store, database, mirror) as reader:
        before = receipt_header_identity(reader.connection)
        proof = take_proof(mirror, reader.release.manifest_sha256)
        retained, bundle_receipts = (set(), {}), {}
        with (
            pytest.raises(ValueError, match="acknowledged external original changed"),
            receipt_intake(reader, proof=proof) as intake,
        ):
            integration._import_confirmed_originals(
                store,
                plan,
                stages,
                retained=retained,
                acknowledged=expected,
                bundle_receipts=bundle_receipts,
                intake=intake,
            )
        assert receipt_header_identity(reader.connection) == before
    assert retained == (set(), {})
    assert bundle_receipts == {}


def test_empty_stage_needs_no_digest(publication, originals, monkeypatch):
    store, *_ = publication
    plan, *_ = originals

    def unexpected(_):
        pytest.fail("an unattempted stage has no original to digest")

    monkeypatch.setattr(integration, "equity_web_response_digest", unexpected)
    retained, bundle_receipts = (set(), {}), {}
    with _intake(publication) as intake:
        assert integration._import_confirmed_originals(
            store,
            plan,
            {0: (CohortStage(new_result(plan, 0)), "unused")},
            retained=retained,
            bundle_receipts=bundle_receipts,
            intake=intake,
        ) == (0, {}, ())
    assert retained == (set(), {})
    assert bundle_receipts == {}
