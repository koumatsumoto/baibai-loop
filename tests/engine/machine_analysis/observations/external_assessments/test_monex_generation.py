"""A generation may read only the unique originals in its finite latest-price input."""

from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from tests.helpers.external_assessment_html import monex_eps_section, monex_html
from tests.helpers.external_assessment_responses import response
from tests.helpers.model_generation import fixture_plan, generation, publish_generation
from tests.helpers.native_receipt_fixture import seed_native_receipts

from baibai_engine.data_collection.receipts.public_pages.receipt_set import (
    SelectedReceiptReader,
    open_fixed_receipt_reader,
)
from baibai_engine.machine_analysis.generation.contracts import GeneratedModel
from baibai_engine.machine_analysis.generation.query import read_generation
from baibai_engine.machine_analysis.models.external_assessment.analysis import analyze
from baibai_engine.machine_analysis.models.external_assessment.models import (
    MONEX_DAY_PAIR_METHOD_VERSION,
    SINGLE_CUTOFF_METHOD_VERSION,
    ExternalAssessment,
)
from baibai_engine.machine_analysis.observations.external_assessments import monex_generation
from baibai_engine.machine_analysis.observations.external_assessments.history import (
    MonexGenerationWindow,
    latest_monex,
)
from baibai_engine.machine_analysis.observations.external_assessments.monex_receipt import (
    project_monex_eps,
)
from baibai_engine.machine_analysis.observations.external_assessments.normalization import monex
from baibai_engine.machine_analysis.observations.external_assessments.normalization.decode import (
    decode_attempt,
)
from baibai_engine.machine_analysis.observations.external_assessments.reader import (
    read_observation_population,
    read_observations,
)
from baibai_engine.machine_analysis.observations.external_assessments.store import save_observations
from baibai_engine.storage.sqlite.source_cache.read import connect_read_only

NOW = datetime(2026, 5, 7, 15, 0, 0, 384, tzinfo=UTC)


@contextmanager
def _selected(path, mirror):
    with closing(connect_read_only(path)) as conn:
        conn.execute("BEGIN")
        with open_fixed_receipt_reader(conn, mirror=mirror, bucket=None) as reader:
            assert reader is not None
            yield reader


def receipt(ticker, *, at=NOW, extra=None):
    body = monex_html(ticker) + (monex_eps_section() if extra is None else extra)
    return response(
        "monex", ticker, body.encode(), url=monex.public_url(ticker), received_at_utc=at
    )


def test_seal_reads_only_unique_selected_bodies_and_reuses_one_identity_checked_dom(
    tmp_path, capsys
):
    older = NOW - timedelta(days=1)
    current = receipt("7203")
    prior = receipt("6758", at=older)
    duplicate = receipt("1234")
    old_price_page = receipt("4567")
    invalid_html = replace(old_price_page, body=b"<html>unrecognized Monex page</html>")
    others = [
        duplicate,
        receipt("1234"),
        invalid_html,
        receipt("4568"),
        receipt("7203", at=NOW - timedelta(hours=2)),
        receipt("6758", at=older - timedelta(days=30)),
        replace(receipt("7203"), source="kabumap"),
    ]
    latest = {
        x.requested_ticker: decode_attempt((x,))
        for x in [current, prior, duplicate, old_price_page]
    }
    db = tmp_path / "snapshot.sqlite"
    save_observations(db, tuple(latest.values()))
    mirror, _ = seed_native_receipts(db, [current, prior, *others])
    with _selected(db, mirror) as reader:
        conn = reader.connection
        sql = []
        conn.set_trace_callback(sql.append)
        with (
            patch.object(reader, "iter_read", wraps=reader.iter_read) as read,
            patch.object(monex, "document", wraps=monex.document) as documents,
        ):
            result = monex_generation.read_generation_monex_eps(
                conn,
                latest=latest,
                cutoff=NOW,
                as_of=NOW.date() + timedelta(days=1),
                selected_receipts=reader,
            )
        assert read.call_count == 1
        assert set(read.call_args.args[0]) == {
            current.receipt_id,
            prior.receipt_id,
            invalid_html.receipt_id,
        }
        assert documents.call_count == 3
        assert [item.count("received_on=") for item in sql if "INDEXED BY" in item] == [1, 1]
        plans = conn.execute(
            "EXPLAIN QUERY PLAN " + monex_generation._HEADER_DAY_KEYS, (NOW.date().isoformat(),)
        ).fetchall()
        assert any("USING INDEX idx_equity_web_receipt_headers_received_on" in p[3] for p in plans)
    assert capsys.readouterr().err.strip().splitlines()[-1] == (
        "model inputs: phase=monex_fiscal_eps eligible=4 indexed_days=2 unique_body_reads=3 "
        f"decoded_bodies=3 decoded_bytes={len(current.body) + len(prior.body) + len(invalid_html.body)} "
        "ambiguous=1 failed=1 accepted=2 reused_usable=0 unresolved=0 reused_unresolved=0"
    )
    assert {t: r.receipt_id for t, r in result.items()} == {
        "7203": current.receipt_id,
        "6758": prior.receipt_id,
    }
    assert result["7203"].reference_eps.current_fy.eps_jpy_per_share == -3.5
    assert result["6758"].reference_eps.next_fy.eps_jpy_per_share == 0


@pytest.mark.parametrize(
    "difference", ["price", "origin", "parser", "url", "clock", "day", "only_rolling"]
)
def test_only_matching_original_is_projected_without_inventing_fiscal_eps(tmp_path, difference):
    body = monex_eps_section()
    if difference == "only_rolling":
        body = body.replace("今期予想コンセンサス", "今期会社予想").replace(
            "来期予想コンセンサス", "何か別の項目"
        )
    native = receipt("7203", extra=body)
    price = decode_attempt((native,))
    if difference == "price":
        price = price.model_copy(update={"pbr": 123456.0})
    if difference == "origin":
        price = price.model_copy(update={"per_consensus_origin": "other"})
    if difference == "parser":
        price = price.model_copy(update={"parser_version": "old-or-new"})
    if difference == "url":
        price = price.model_copy(update={"source_url": monex.public_url("6758")})
    db = tmp_path / "snapshot.sqlite"
    save_observations(db, [decode_attempt((native,))])
    mirror, _ = seed_native_receipts(db, [native])
    with _selected(db, mirror) as reader:
        result = monex_generation.read_generation_monex_eps(
            reader.connection,
            latest={"7203": price},
            cutoff=NOW - timedelta(microseconds=1) if difference == "clock" else NOW,
            as_of=NOW.date() if difference == "day" else price.snapshot_date,
            selected_receipts=reader,
        )
    if difference == "only_rolling":
        eps = result["7203"].reference_eps
        assert eps.current_fy is None
        assert eps.next_fy is None
        assert eps.rolling_one_year.eps_jpy_per_share == 123.4
    else:
        assert result == {}


@pytest.mark.parametrize("fault", ["no_original", "no_table", "ambiguous", "bad_html"])
def test_eligible_price_survives_missing_eps_without_borrowing_either_neighbors_original(
    tmp_path, fault
):
    db = tmp_path / "market.sqlite"
    a = NOW - timedelta(minutes=5)  # before JST midnight
    past = receipt("7203", at=a - timedelta(days=1))
    target = receipt("7203", at=a, extra="" if fault == "no_table" else None)
    future = receipt("7203", at=NOW)
    save_observations(db, [decode_attempt((x,)) for x in (past, target, future)])
    originals = [past, future]
    if fault != "no_original":
        originals.append(
            replace(target, body=b"<html>unrecognized Monex page</html>")
            if fault == "bad_html"
            else target
        )
    if fault == "ambiguous":
        originals.append(receipt("7203", at=a))
    mirror, _ = seed_native_receipts(db, originals)
    day = decode_attempt((target,)).snapshot_date
    window = MonexGenerationWindow(as_of=day, received_through=NOW)
    history = read_observation_population(db, tickers=("7203",), cutoff=NOW, monex_window=window)[
        "7203"
    ]
    anchor = latest_monex(history.model_valuations)
    assert anchor == decode_attempt((target,))
    with _selected(db, mirror) as reader:
        with patch.object(reader, "iter_read", wraps=reader.iter_read) as read:
            eps = monex_generation.read_generation_monex_eps(
                reader.connection,
                latest={"7203": anchor},
                cutoff=NOW,
                as_of=day,
                selected_receipts=reader,
            )
        assert [call.args[0] for call in read.call_args_list if call.args[0]] == (
            [(target.receipt_id,)] if fault in {"bad_html", "no_table"} else []
        )
    model = analyze(history, evaluated_at=NOW, monex_fiscal_eps=eps.get("7203"))
    assert model.method_version == MONEX_DAY_PAIR_METHOD_VERSION
    if fault == "no_table":
        assert model.monex_fiscal_eps == eps["7203"]
        assert eps["7203"].receipt_id == target.receipt_id
        assert eps["7203"].reference_eps is None
        assert model.model_dump(mode="json")["monex_fiscal_eps"]["reference_eps"] is None
    else:
        assert eps == {}
        assert "monex_fiscal_eps" not in model.model_dump()
    assert model.model_valuations[0].inputs.previous == decode_attempt((past,))


def test_single_cutoff_and_day_pair_keep_distinct_payloads_in_runs(tmp_path):
    db, ledger = tmp_path / "market.sqlite", tmp_path / "runs.sqlite"
    r = receipt("7203")
    price = decode_attempt((r,))
    prior = receipt("7203", at=NOW - timedelta(days=1))
    save_observations(db, [decode_attempt((prior,)), price])
    mirror, _ = seed_native_receipts(db, [r])
    with _selected(db, mirror) as reader:
        eps = monex_generation.read_generation_monex_eps(
            reader.connection,
            latest={"7203": price},
            cutoff=NOW,
            as_of=price.snapshot_date,
            selected_receipts=reader,
        )["7203"]
    single = read_observations(db, "7203", NOW)
    daily = read_observation_population(
        db,
        tickers=("7203",),
        cutoff=NOW,
        monex_window=MonexGenerationWindow(as_of=price.snapshot_date, received_through=NOW),
    )["7203"]
    simple = analyze(single, evaluated_at=NOW)
    current = analyze(daily, evaluated_at=NOW, monex_fiscal_eps=eps)
    assert current.monex_fiscal_eps == eps
    comparisons = current.model_valuations[0].comparisons
    assert len(comparisons) == 4
    for metric in comparisons:
        assert metric.latest_value == metric.previous_value == 1234
        assert metric.state == "not_comparable"
        assert metric.delta is None
    models = [
        (SINGLE_CUTOFF_METHOD_VERSION, simple),
        (MONEX_DAY_PAIR_METHOD_VERSION, current),
    ]
    for version, result in models:
        assert result.method_version == version
        model = GeneratedModel(
            model_id="external_assessment",
            subject="7203",
            calculation_revision=version,
            payload=result.model_dump(mode="json"),
        )
        payload = generation().model_copy(
            update={
                "generation_id": version,
                "subject_plan": fixture_plan(stocks=("7203",)),
                "models": (model,),
                "as_of": price.snapshot_date,
                "evaluation_time": NOW,
            }
        )
        assert publish_generation(payload, path=ledger)
    db.rename(tmp_path / "unused.sqlite")
    for version, result in models:
        stored = read_generation(version, path=ledger).result("external_assessment", "7203")
        assert stored.calculation_revision == stored.payload["method_version"] == version
        assert stored.payload == result.model_dump(mode="json")
        assert ExternalAssessment.model_validate(stored.payload) == result
    assert "monex_fiscal_eps" not in models[0][1].model_dump(mode="json")


@pytest.mark.parametrize(
    "case", ["same", "new_receipt", "changed_price", "attempt_mismatch", "ambiguous", "missing"]
)
@pytest.mark.parametrize("has_fiscal_eps", [True, False])
def test_verified_prior_observed_can_only_replace_the_unique_exact_current_operand(
    tmp_path, case, has_fiscal_eps, capsys
):
    prior = receipt("7203", extra=None if has_fiscal_eps else "")
    prior_price = decode_attempt((prior,))
    assert prior_price is not None
    seed = monex_generation.MonexEPSSeed(
        prior_price,
        project_monex_eps(prior, ticker="7203", cutoff=NOW, expected_prices=prior_price),
    )
    current = receipt("7203") if case == "new_receipt" else prior
    price = decode_attempt((current,))
    assert price is not None
    if case == "changed_price":
        price = price.model_copy(update={"pbr": 123456.0})
    if case == "attempt_mismatch":
        seed = monex_generation.MonexEPSSeed(
            seed.prices, seed.receipt.model_copy(update={"attempt_id": receipt("7203").attempt_id})
        )
    unavailable = receipt("6758", extra="")
    unavailable_price = decode_attempt((unavailable,))
    assert unavailable_price is not None
    db = tmp_path / "snapshot.sqlite"
    originals = [unavailable]
    if case != "missing":
        originals.append(current)
    if case == "ambiguous":
        originals.append(receipt("7203"))
    latest = {"7203": price, "6758": unavailable_price}
    save_observations(db, tuple(latest.values()))
    mirror, _ = seed_native_receipts(db, originals)
    with _selected(db, mirror) as fixed:
        reader = SelectedReceiptReader(
            fixed.connection,
            session=fixed.session,
            cache=fixed.cache,
            raw=fixed.raw,
            retained_originals=frozenset(fixed.objects),
        )
        cold = monex_generation.read_generation_monex_eps(
            reader.connection,
            latest=latest,
            cutoff=NOW,
            as_of=price.snapshot_date,
            selected_receipts=reader,
        )
        capsys.readouterr()
        with patch.object(reader, "iter_read", wraps=reader.iter_read) as read:
            warm = monex_generation.read_generation_monex_eps(
                reader.connection,
                latest=latest,
                cutoff=NOW,
                as_of=price.snapshot_date,
                prior_observed={"7203": seed},
                selected_receipts=reader,
            )
        assert warm == cold
        assert warm["6758"].reference_eps is None
        if case == "same":
            if has_fiscal_eps:
                assert warm["7203"].reference_eps.current_fy.eps_jpy_per_share == -3.5
                assert warm["7203"].reference_eps.next_fy.eps_jpy_per_share == 0
            else:
                assert warm["7203"].reference_eps is None
        reads = {receipt_id for call in read.call_args_list for receipt_id in call.args[0]}
        assert unavailable.receipt_id in reads
        assert (current.receipt_id in reads) is (
            case in {"new_receipt", "changed_price", "attempt_mismatch"}
        )
        diagnostics = capsys.readouterr().err
        assert f"reused_usable={int(case == 'same' and has_fiscal_eps)}" in diagnostics
        assert f"reused_unresolved={int(case == 'same' and not has_fiscal_eps)}" in diagnostics
