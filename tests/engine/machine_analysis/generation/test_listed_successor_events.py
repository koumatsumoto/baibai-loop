"""Retained signed plans remain event evidence, never completed ordinary-share changes."""

from contextlib import closing
from dataclasses import asdict, replace
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256

from tests.helpers.financial_native import fixed_empty_financial_input
from tests.helpers.lake_release import market_store
from tests.helpers.master_calendar_native import pinned_jp_listing, seed_listing_session
from tests.helpers.model_generation import materialize_generation

from baibai_engine.data_collection.providers.jpx.models import JPXResponse
from baibai_engine.data_collection.providers.jpx.receipts import (
    complete_bundle,
    create_bundle,
    retain_bundle_response,
)
from baibai_engine.machine_analysis.generation import inputs
from baibai_engine.machine_analysis.models.company_financials.metrics.models import (
    DEFAULT_TTM_RULES,
)
from baibai_engine.machine_analysis.models.company_growth.models import InputRelease
from baibai_engine.machine_analysis.observations.disclosures.listed_successor import (
    ListedSuccessorParticipant,
    ListedSuccessorPlanEvidence,
)
from baibai_engine.machine_analysis.observations.financials import capital_action_pdf
from baibai_engine.primitives.json import normalize_json_object
from baibai_engine.storage.snapshots.writer import sealed_sqlite_snapshot
from baibai_engine.storage.sqlite.source_cache.schema import open_connection

_DAY = date(2026, 1, 5)
_CLOCK = datetime(2026, 1, 5, 8, tzinfo=UTC)


def _plan(ticker, *, published=_DAY, received=_CLOCK, ratio="1.2"):
    disclosure = published.strftime("%Y%m%d") + ("000001" if ticker == "1234" else "000002")
    url = f"https://www2.jpx.co.jp/disc/{ticker}0/1401{disclosure}.pdf"
    body = f"%PDF-synthetic {ticker} {published}".encode()
    return body, ListedSuccessorPlanEvidence(
        source_ticker=ticker,
        participants=(
            ListedSuccessorParticipant("1234", "甲株式会社", ratio),
            ListedSuccessorParticipant("5678", "乙株式会社", "1"),
        ),
        source_url=url,
        source_sha256=sha256(body).hexdigest(),
        disclosure_number=disclosure,
        received_at=received,
        published_on=published,
        initial_agreement_on=date(2025, 12, 5),
        successor_legal_name="甲乙ホールディングス株式会社",
        planned_effective_date=date(2027, 1, 4),
        planned_last_trading_date=date(2026, 12, 28),
        planned_delisting_date=date(2026, 12, 29),
        planned_listing_date=date(2027, 1, 4),
        listing_market="プライム",
        conditions=("shareholder_approval", "regulatory_approval"),
    )


def _retain(conn, body, plan):
    name = f"pdf:{plan.disclosure_number}"
    bundle = create_bundle(
        conn,
        "capital_actions",
        plan.published_on,
        plan.received_at,
        ((name, plan.source_url),),
    )
    retain_bundle_response(
        conn, bundle, name, JPXResponse(plan.source_url, plan.received_at, "application/pdf", body)
    )
    complete_bundle(conn, bundle)


def _fake_parser(mocker, plans):
    """Only this test's synthetic documents bypass source-specific text extraction."""
    entries = dict(plans)

    def extract(content, *, source_url, received_at, as_of, known_at):
        plan = entries.get(content)
        if plan is None:
            return None
        assert (source_url, received_at) == (plan.source_url, plan.received_at)
        return plan if plan.published_on <= as_of and plan.received_at <= known_at else None

    return mocker.patch.object(
        capital_action_pdf, "extract_listed_successor_plan", side_effect=extract
    )


def test_single_raw_reader_observes_both_parties_and_not_a_conflicting_current_plan(
    tmp_path, mocker
):
    first = _plan("1234")
    second = _plan("5678", received=_CLOCK + timedelta(minutes=1))
    revised = _plan(
        "1234",
        published=_DAY + timedelta(days=1),
        received=_CLOCK + timedelta(days=1),
        ratio="1.4",
    )
    conflicting = _plan(
        "5678",
        published=_DAY + timedelta(days=1),
        received=_CLOCK + timedelta(days=1, minutes=1),
        ratio="1.5",
    )
    _fake_parser(mocker, (first, second, revised, conflicting))

    with closing(open_connection(tmp_path / "market.sqlite")) as conn, conn:
        for body, plan in (first, second, revised, conflicting):
            _retain(conn, body, plan)

        def read(known_at, as_of=_DAY + timedelta(days=1), tickers=("1234", "5678", "9012")):
            result = capital_action_pdf.read_capital_action_observations(
                conn, as_of=as_of, tickers=tickers, known_at=known_at
            )
            assert not result.completed
            return result.listed_successor_plans

        assert not read(_CLOCK - timedelta(microseconds=1))
        assert not read(_CLOCK, as_of=_DAY - timedelta(days=1))
        # Being on the other participant's PDF is still positive issuer evidence.
        assert read(_CLOCK, tickers=("5678",)) == {"5678": first[1]}
        assert read(second[1].received_at) == {"1234": first[1], "5678": second[1]}
        assert read(revised[1].received_at) == {"1234": revised[1], "5678": revised[1]}
        assert not read(conflicting[1].received_at)
        # A later calendar date cannot turn retained plans into completed shares.
        assert read(second[1].received_at, as_of=date(2027, 2, 1)) == {
            "1234": first[1],
            "5678": second[1],
        }


def test_sealed_generation_attaches_only_positive_listed_successor_context(tmp_path, mocker):
    tickers = ("1234", "5678", "9012")
    path = market_store(
        tmp_path / "market.sqlite",
        daily_bars=tuple((ticker, str(_DAY), 1240.0, 1.0) for ticker in tickers),
    )
    seed_listing_session(path, _DAY)
    financial_input = fixed_empty_financial_input(tmp_path / "financial", _DAY)

    def generate(mirror):
        with sealed_sqlite_snapshot(sqlite_path=path, mirror_root=tmp_path / mirror) as snapshot:
            return materialize_generation(
                inputs.read_and_generate_models(
                    generation_id="listed-successor",
                    current_master=pinned_jp_listing(as_of=_DAY, tickers=tickers),
                    financial_input=financial_input,
                    market_snapshot=snapshot,
                    market_release=InputRelease(release_id="fixed", manifest_sha256="a" * 64),
                    economic_input=None,
                    as_of=_DAY,
                    evaluation_time=_CLOCK + timedelta(minutes=1),
                    ttm_rules=DEFAULT_TTM_RULES,
                    tickers=tickers,
                )
            )

    baseline = generate("baseline")
    body, plan = _plan("1234")
    _fake_parser(mocker, ((body, plan),))
    with closing(open_connection(path)) as conn, conn:
        _retain(conn, body, plan)
    before = path.read_bytes()
    reader = mocker.spy(inputs, "read_capital_action_observations")
    model = generate("after")
    assert reader.call_count == 1
    assert model.subject_plan == baseline.subject_plan
    assert model.inputs["market"] == baseline.inputs["market"]
    assert model.inputs["market_snapshot"] != baseline.inputs["market_snapshot"]
    assert model.result("market_context", "1234").calculation_revision == (
        "shared-market-context-v25-special-caution-designation"
    )
    for ticker in tickers:
        old = baseline.result("market_context", ticker).payload
        new = dict(model.result("market_context", ticker).payload)
        if ticker in {"1234", "5678"}:
            assert new.pop("listed_successor_plan") == normalize_json_object(asdict(plan))
        else:
            assert "listed_successor_plan" not in new
        assert new == old
        assert all(
            item == baseline.result(item.model_id, ticker)
            for item in model.models
            if item.subject == ticker and item.model_id != "market_context"
        )
    assert path.read_bytes() == before


def test_a_distinct_agreement_cannot_supersede_an_unresolved_plan(tmp_path, mocker):
    first = _plan("1234")
    next_body, next_plan = _plan(
        "1234",
        published=_DAY + timedelta(days=1),
        received=_CLOCK + timedelta(days=1),
    )
    next_plan = replace(
        next_plan,
        participants=(
            ListedSuccessorParticipant("1234", "甲株式会社", "1.4"),
            ListedSuccessorParticipant("9012", "丙株式会社", "1"),
        ),
        initial_agreement_on=date(2025, 12, 6),
        successor_legal_name="甲丙ホールディングス株式会社",
    )
    second = next_body, next_plan
    _fake_parser(mocker, (first, second))
    with closing(open_connection(tmp_path / "market.sqlite")) as conn, conn:
        for body, plan in (first, second):
            _retain(conn, body, plan)
        result = capital_action_pdf.read_capital_action_observations(
            conn,
            as_of=next_plan.published_on,
            known_at=next_plan.received_at,
            tickers=("1234", "5678", "9012"),
        )
        assert not result.completed
        # No fabricated supersession for 1234; both independent originals remain.
        assert result.listed_successor_plans == {"5678": first[1], "9012": next_plan}
        assert conn.execute("SELECT count(*) FROM jpx_source_responses").fetchone()[0] == 2


def test_multi_pdf_bundle_is_not_known_until_its_final_capture(tmp_path, mocker):
    plan_body, plan = _plan("1234", received=_CLOCK + timedelta(minutes=1))
    conversion_body = b"%PDF-synthetic completed conversion"
    conversion_url = "https://www2.jpx.co.jp/disc/34560/140120260105000003.pdf"
    conversion = capital_action_pdf.CapitalAction(
        ticker="3456",
        issued_shares=2_000,
        effective_date=_DAY,
        received_at=_CLOCK,
        source_url=conversion_url,
        source_sha256=sha256(conversion_body).hexdigest(),
        disclosure_number="20260105000003",
        description="completed_common_share_conversion_total",
        published_on=_DAY,
    )
    mocker.patch.object(
        capital_action_pdf,
        "_extract_completed_conversion",
        side_effect=lambda content, **_: conversion if content == conversion_body else None,
    )
    _fake_parser(mocker, ((plan_body, plan),))
    with closing(open_connection(tmp_path / "market.sqlite")) as conn, conn:
        originals = (
            (f"pdf:{conversion.disclosure_number}", conversion_url, _CLOCK, conversion_body),
            (f"pdf:{plan.disclosure_number}", plan.source_url, plan.received_at, plan_body),
        )
        bundle = create_bundle(
            conn,
            "capital_actions",
            _DAY,
            _CLOCK,
            tuple((name, url) for name, url, _, _ in originals),
        )
        for name, url, received, body in originals:
            retain_bundle_response(
                conn, bundle, name, JPXResponse(url, received, "application/pdf", body)
            )
        complete_bundle(conn, bundle)
        params = dict(as_of=_DAY, tickers=("1234", "5678", "3456"))
        before = capital_action_pdf.read_capital_action_observations(
            conn, known_at=plan.received_at - timedelta(microseconds=1), **params
        )
        assert not before.completed
        assert not before.listed_successor_plans
        after = capital_action_pdf.read_capital_action_observations(
            conn, known_at=plan.received_at, **params
        )
        assert after.completed == {"3456": (conversion,)}
        assert after.listed_successor_plans == {"1234": plan, "5678": plan}
