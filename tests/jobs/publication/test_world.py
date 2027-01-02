import json
import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256

import pytest
from tests.helpers.r2_store import VerifiedMemoryR2Store

from baibai_engine.cli.market_assessment import main as assessment_cli
from baibai_engine.data_collection.providers.world_macro_document import SOURCES, request_url
from baibai_engine.data_collection.receipts.native_sources.confirmations import confirm_snapshot
from baibai_engine.data_collection.receipts.native_sources.documents import (
    SourceDocument,
    store_document,
)
from baibai_engine.data_collection.receipts.native_sources.store import initialize_database
from baibai_engine.investment_judgment.market_assessment.world_input import (
    world_assessment_input,
    world_research_input,
)
from baibai_engine.machine_analysis.observations.world_economy.contracts import (
    WorldCapitalFlow,
    WorldObservation,
    WorldPolicyEvent,
    WorldPolicyFact,
    WorldReceipt,
    WorldTicObservation,
    WorldTradeIndex,
    WorldTradeObservation,
)
from baibai_engine.machine_analysis.observations.world_economy.fx import read_fx_frames
from baibai_engine.opportunities.model import OpportunityAssessment
from baibai_engine.storage.objects.json import MAX_PRIVATE_OBJECT_BYTES
from baibai_engine.storage.objects.r2 import LakePublishError
from baibai_engine.strategy_lab.market_observation import read_market_observation
from baibai_engine.world_economy.projection import build_world_view, read_world_documents
from baibai_engine.world_economy.view import WORLD_VIEW_MAX_BYTES, world_view_bytes
from baibai_jobs.publication.lease import acquire
from baibai_jobs.publication.world import WORLD_VIEW_KEY, publish_current, read_current

AS_OF = date(2026, 12, 31)
KNOWN = datetime(2026, 12, 31, 14, tzinfo=UTC)
AREAS = ("JP", "US", "CN", "IN")
SOURCE = "world_oecd_g20_gdp"

# Synthetic facts only; these values are not a real view or investment conclusion.
DOCUMENT = SourceDocument(
    source_id=SOURCE,
    request_key="current",
    source_url=request_url(SOURCE, date(2026, 10, 1)),
    content_type=SOURCES[SOURCE].content_type,
    fetched_at=KNOWN - timedelta(hours=1),
    payload=b"synthetic observation",
    metadata={
        "edition": SOURCES[SOURCE].edition,
        "completed_through": "2026-09-30",
        "last_period": "2026-09-30",
    },
)


def project(
    path,
    *,
    as_of,
    known_at,
    published_at,
    growth=1.0,
    complete=True,
    trade=(),
    trade_indices=(),
    tic=(),
    fx=(),
    market_observation=None,
):
    [(family, document)] = list(read_world_documents(path, as_of=as_of, known_at=known_at))
    assert family == "macro"
    assert document == DOCUMENT
    receipt = WorldReceipt.from_document(document)
    macro = []
    capital = []
    for area in AREAS:
        for metric, start, end, frequency, value in (
            ("real_gdp_qoq", date(2026, 7, 1), date(2026, 9, 30), "quarterly", growth),
            ("headline_cpi_yoy", date(2026, 11, 1), date(2026, 11, 30), "monthly", 2.0),
            ("policy_rate", AS_OF, AS_OF, "daily", 1.0),
        ):
            macro.append(
                WorldObservation(
                    area_id=area,
                    metric=metric,
                    period_start=start,
                    period_end=end,
                    frequency=frequency,
                    unit="percent",
                    value=value,
                    status="observed",
                    definition="synthetic definition",
                    receipt=receipt,
                )
            )
        for category in ("direct", "portfolio", "other"):
            capital.append(
                WorldCapitalFlow(
                    area_id=area,
                    period_start=date(2026, 4, 1),
                    period_end=date(2026, 6, 30),
                    category=category,
                    currency="USD",
                    assets=10,
                    liabilities=15,
                    net_inflow=5,
                    definition="synthetic transactions",
                    receipt=receipt,
                )
            )
    macro.append(
        WorldObservation(
            area_id="US",
            metric="real_gdp_qoq",
            period_start=date(2026, 4, 1),
            period_end=date(2026, 6, 30),
            frequency="quarterly",
            unit="percent",
            value=None,
            status="missing",
            definition="synthetic missing",
        )
    )
    policies = [
        WorldPolicyEvent(
            event_id=f"synthetic-{i}",
            area_id=area,
            title="Synthetic policy",
            status="announced",
            published_on=date(2026, 12, 1),
            effective_from=date(2027, 1, 1),
            sector="example",
            scope="test scope",
            facts=(
                WorldPolicyFact(label="Paid", value=3, unit="USD", meaning="paid"),
                WorldPolicyFact(
                    label="Paid" if i == 1 else "Target", value=10, unit="USD", meaning="target"
                ),
            ),
            receipt=receipt,
        )
        for i, area in enumerate(("US", "US", "IN"))
    ]
    return build_world_view(
        as_of=as_of,
        known_at=known_at,
        published_at=published_at,
        macro=macro if complete else macro[:1],
        capital=capital,
        policies=policies,
        market_observation=market_observation,
        trade=trade,
        trade_indices=trade_indices,
        tic=tic,
        fx=fx,
    )


@pytest.fixture
def stores(tmp_path):
    private, serving = VerifiedMemoryR2Store(), VerifiedMemoryR2Store()
    path = tmp_path / "canonical.sqlite"
    with closing(initialize_database(path)) as connection, connection:
        store_document(connection, DOCUMENT)
    body = path.read_bytes()
    private.store_object("indicators.sqlite", body)
    lease, _ = acquire(private, "materialize", now=KNOWN)
    private.put_keys.clear()
    return private, serving, lease, body


def publish(stores, scratch, project_view=project, *, clock=KNOWN, before_put=lambda: None):
    private, serving, lease, _ = stores
    return publish_current(
        private,
        serving,
        lease=lease,
        scratch=scratch,
        project=project_view,
        as_of=AS_OF,
        clock=lambda: clock,
        before_put=before_put,
    )


def test_independent_world_publish_and_noop_keep_exact_previous_receipts(stores, tmp_path):
    private, serving, _, body = stores
    first = publish(stores, tmp_path)
    first_view = first.receipt.bind(first.serving.payload)
    assert first.receipt.checked_canonical.changed
    assert first.receipt.checked_canonical.sha256 == sha256(body).hexdigest()
    assert first.receipt.checked_canonical.size == len(body)
    assert serving.put_keys == [WORLD_VIEW_KEY]
    assert private.put_keys == []
    assert private.get_keys.count("indicators.sqlite") == 1
    assert list(tmp_path.glob("world-canonical-*")) == []

    later = KNOWN + timedelta(minutes=1)
    unchanged = publish(stores, tmp_path, clock=later)
    assert unchanged.serving == first.serving
    assert unchanged.receipt.verified_at == later
    assert not unchanged.receipt.checked_canonical.changed
    assert unchanged.receipt.bind(unchanged.serving.payload).published_at == KNOWN
    assert serving.put_keys == [WORLD_VIEW_KEY]
    assert private.get_keys.count("indicators.sqlite") == 2

    changed = publish(
        stores,
        tmp_path,
        lambda path, **kwargs: project(path, **kwargs, growth=2.0),
        clock=later,
    )
    assert changed.receipt.generation != first_view.generation
    assert changed.receipt.checked_canonical.changed
    assert changed.receipt.bind(changed.serving.payload).published_at == later
    assert serving.put_keys == [WORLD_VIEW_KEY, WORLD_VIEW_KEY]
    assert private.put_keys == []
    direct = read_current(serving, clock=lambda: later)
    assert direct.serving == changed.serving
    assert direct.receipt.checked_canonical is None


def test_world_view_over_small_object_limit_stays_readable_and_bound(stores, tmp_path, capsys):
    _, serving, _, _ = stores
    before = publish(stores, tmp_path)

    def large_project(path, **kwargs):
        small = project(path, **kwargs)
        # Synthetic padding changes content size only; no fabricated source records.
        macro = tuple(
            row.model_copy(update={"definition": row.definition + " test padding" * 14000})
            for row in small.macro
        )
        return build_world_view(
            **kwargs,
            macro=macro,
            capital=small.capital,
            policies=small.policies,
            market_observation=small.market_observation,
        )

    large = publish(stores, tmp_path, large_project)
    assert MAX_PRIVATE_OBJECT_BYTES < len(large.serving.payload) <= WORLD_VIEW_MAX_BYTES
    assert large.receipt.generation != before.receipt.generation
    assert serving.put_keys == [WORLD_VIEW_KEY, WORLD_VIEW_KEY]
    assert read_current(serving, clock=lambda: KNOWN).serving == large.serving
    assert publish(stores, tmp_path, large_project).serving == large.serving
    assert serving.put_keys == [WORLD_VIEW_KEY, WORLD_VIEW_KEY]

    view_path, receipt_path = tmp_path / "large-world.json", tmp_path / "large-receipt.json"
    view_path.write_bytes(large.serving.payload)
    receipt_path.write_text(large.receipt.model_dump_json())
    args = [
        "world-input",
        "--view",
        str(view_path),
        "--receipt",
        str(receipt_path),
        "--asof",
        AS_OF.isoformat(),
        "--known-at",
        KNOWN.isoformat(),
    ]
    assert assessment_cli(args) == 0
    assert json.loads(capsys.readouterr().out)["series_ids"] == [SOURCE]

    view_path.write_bytes(b"x" * (WORLD_VIEW_MAX_BYTES + 1))
    assert assessment_cli(args) == 1
    result = capsys.readouterr()
    assert "invalid fixed world evidence size" in result.err
    assert not result.out


def test_trade_extension_is_one_existing_view_publication_and_real_assessment_source(
    stores, tmp_path, capsys
):
    private, serving, _, _ = stores
    before = publish(stores, tmp_path)
    assert b'"trade"' not in before.serving.payload
    assert b'"trade_indices"' not in before.serving.payload
    observation = WorldTradeObservation(
        reporter_area_id="JP",
        partner_code="US",
        partner_label="U.S.A.",
        partner_kind="country",
        direction="export",
        commodity_id="passenger_cars",
        commodity_label="Passenger cars",
        period_start=date(2026, 11, 1),
        period_end=date(2026, 11, 30),
        published_on=date(2026, 12, 25),
        edition_status="detailed",
        value_basis="FOB",
        value_million_jpy=100,
        quantity=20,
        quantity_unit="NO",
        value_yoy_percent=1.5,
        quantity_yoy_percent=None,
        definition="synthetic official source",
        receipt=WorldReceipt.from_document(
            SourceDocument(
                source_id="world_jp_customs_trade",
                request_key="2026-11-30",
                source_url="https://example.org/trade",
                content_type="text/xml",
                fetched_at=KNOWN,
                payload=b"synthetic separate trade source",
                metadata={},
            )
        ),
    )

    missing = WorldTradeObservation.model_validate(
        observation.model_dump(mode="python")
        | {
            "commodity_id": "missing",
            "value_million_jpy": None,
            "quantity": None,
            "quantity_unit": None,
            "value_yoy_percent": None,
            "quantity_yoy_percent": None,
        }
    )

    index = WorldTradeIndex(
        reporter_area_id="JP",
        partner_code="WORLD",
        partner_label="World",
        partner_kind="aggregate",
        direction="import",
        period_start=date(2026, 11, 1),
        period_end=date(2026, 11, 30),
        published_on=date(2026, 12, 25),
        base_year=2020,
        observation_status="provisional",
        value_index=155.3,
        quantity_index=97.5,
        price_index=158.4,
        value_yoy_percent=5.9,
        quantity_yoy_percent=-2.0,
        price_yoy_percent=8.1,
        definition="synthetic trade index, not actual money or unit price",
        receipt=observation.receipt,
    )
    missing_index = WorldTradeIndex.model_validate(
        index.model_dump(mode="python")
        | {
            "direction": "export",
            "value_index": None,
            "quantity_index": None,
            "price_index": None,
            "value_yoy_percent": None,
            "quantity_yoy_percent": None,
            "price_yoy_percent": None,
        }
    )

    def with_trade(path, **kwargs):
        return project(
            path, **kwargs, trade=[observation, missing], trade_indices=[index, missing_index]
        )

    expanded = publish(stores, tmp_path, with_trade)
    assert expanded.receipt.bind(expanded.serving.payload).trade == (missing, observation)
    assert expanded.receipt.bind(expanded.serving.payload).trade_indices == (missing_index, index)
    assert expanded.receipt.generation != before.receipt.generation
    item = world_assessment_input(
        expanded.serving.payload, expanded.receipt, as_of=AS_OF, known_at=KNOWN
    )
    assert item.series_ids == ("world_jp_customs_trade", SOURCE)
    view_path = tmp_path / "trade-view.json"
    receipt_path = tmp_path / "trade-receipt.json"
    view_path.write_bytes(expanded.serving.payload)
    receipt_path.write_text(expanded.receipt.model_dump_json())
    args = [
        "world-input",
        "--view",
        str(view_path),
        "--receipt",
        str(receipt_path),
        "--asof",
        AS_OF.isoformat(),
        "--known-at",
        KNOWN.isoformat(),
    ]
    selection = ["--trade", "JP", "US", "export", "passenger_cars", "2026-11-01"]
    assert assessment_cli([*args, *selection]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["input"]["series_ids"] == ["world_jp_customs_trade"]
    [selected] = result["selections"]
    assert selected["kind"] == "trade"
    assert selected["observation"] == observation.model_dump(mode="json")
    assert "日本 米国向け輸出・Passenger cars" in selected["evidence"]["label"]
    assert selected["evidence"]["public_url"] == observation.receipt.source_url
    for invalid in (
        ["--trade", "JP", "US", "export", "missing", "2026-11-01"],
        ["--trade", "JP", "US", "export", "passenger_cars", "2026-12-01"],
        selection * 2,
    ):
        assert assessment_cli([*args, *invalid]) == 1
        failure = capsys.readouterr()
        assert "unavailable" in failure.err or "duplicate" in failure.err
        assert not failure.out
    index_selection = ["--trade-index", "JP", "WORLD", "import", "2026-11-01"]
    assert assessment_cli([*args, *index_selection]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["input"]["series_ids"] == ["world_jp_customs_trade"]
    [selected] = result["selections"]
    assert selected["kind"] == "trade_index"
    assert selected["observation"] == index.model_dump(mode="json")
    assert "日本 世界からの輸入・貿易指数（2020年=100）" in selected["evidence"]["label"]
    assert selected["evidence"]["public_url"] == index.receipt.source_url
    for invalid in (
        ["--trade-index", "JP", "WORLD", "export", "2026-11-01"],
        ["--trade-index", "JP", "WORLD", "import", "2026-12-01"],
        index_selection * 2,
    ):
        assert assessment_cli([*args, *invalid]) == 1
        failure = capsys.readouterr()
        assert "unavailable" in failure.err or "duplicate" in failure.err
        assert not failure.out
    for rows, expected in (
        ([index], ("world_jp_customs_trade", SOURCE)),
        ([missing_index], (SOURCE,)),
    ):
        index_view = project(
            tmp_path / "canonical.sqlite",
            as_of=AS_OF,
            known_at=KNOWN,
            published_at=KNOWN,
            trade_indices=rows,
        )
        index_serving = VerifiedMemoryR2Store()
        index_serving.store_object(WORLD_VIEW_KEY, world_view_bytes(index_view))
        fixed = read_current(index_serving, clock=lambda: KNOWN)
        only = world_assessment_input(
            fixed.serving.payload, fixed.receipt, as_of=AS_OF, known_at=KNOWN
        )
        assert only.series_ids == expected
    assert publish(stores, tmp_path, with_trade).serving == expanded.serving
    assert serving.put_keys == [WORLD_VIEW_KEY, WORLD_VIEW_KEY]
    assert private.put_keys == []


def test_tic_extension_uses_exact_existing_assessment_selector_and_optional_view(
    stores, tmp_path, capsys
):
    private, serving, _, _ = stores
    before = publish(stores, tmp_path)
    assert b'"tic"' not in before.serving.payload
    row = WorldTicObservation(
        reporter_area_id="US",
        series_id="domestic_long_term",
        source_label="Domestic Securities, net U.S. sales",
        source_line=3,
        measure="securities_transaction",
        sector="total",
        basis="foreign_net_us_acquisition",
        period_start=date(2026, 10, 1),
        period_end=date(2026, 10, 31),
        published_on=date(2026, 12, 15),
        value_usd_billion=0,
        definition="Synthetic net actual, zero is a reported value",
        receipt=WorldReceipt.from_document(
            SourceDocument(
                source_id="world_us_tic_monthly",
                request_key="2026-10-31",
                source_url="https://example.org/tic",
                content_type="text/html",
                fetched_at=KNOWN,
                payload=b"synthetic TIC",
                metadata={},
            )
        ),
    )

    def with_tic(path, **kwargs):
        return project(path, **kwargs, tic=[row])

    expanded = publish(stores, tmp_path, with_tic)
    assert expanded.receipt.bind(expanded.serving.payload).tic == (row,)
    item = world_assessment_input(
        expanded.serving.payload, expanded.receipt, as_of=AS_OF, known_at=KNOWN
    )
    assert item.series_ids == tuple(sorted(("world_us_tic_monthly", SOURCE)))
    view_path = tmp_path / "tic-view.json"
    receipt_path = tmp_path / "tic-receipt.json"
    view_path.write_bytes(expanded.serving.payload)
    receipt_path.write_text(expanded.receipt.model_dump_json())
    args = [
        "world-input",
        "--view",
        str(view_path),
        "--receipt",
        str(receipt_path),
        "--asof",
        AS_OF.isoformat(),
        "--known-at",
        KNOWN.isoformat(),
    ]
    selection = ["--tic", "domestic_long_term", "2026-10-01"]
    assert assessment_cli([*args, *selection]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["input"]["series_ids"] == ["world_us_tic_monthly"]
    [selected] = result["selections"]
    assert selected["kind"] == "tic"
    assert selected["observation"] == row.model_dump(mode="json")
    assert selected["evidence"]["public_url"] == row.receipt.source_url
    assert "外国投資家の米国証券純取得" in selected["evidence"]["label"]
    for invalid in (
        ["--tic", "missing", "2026-10-01"],
        ["--tic", "domestic_long_term", "2026-11-01"],
        selection * 2,
    ):
        assert assessment_cli([*args, *invalid]) == 1
        failure = capsys.readouterr()
        assert "unavailable" in failure.err or "duplicate" in failure.err
        assert not failure.out
    assert publish(stores, tmp_path, with_tic).serving == expanded.serving
    assert serving.put_keys == [WORLD_VIEW_KEY, WORLD_VIEW_KEY]
    assert private.put_keys == []


def test_world_invalid_sources_and_guard_leave_last_good_untouched(stores, tmp_path):
    private, serving, _, body = stores
    first = publish(stores, tmp_path)
    with pytest.raises(ValueError, match="insufficient actual"):
        publish(stores, tmp_path, lambda path, **kwargs: project(path, **kwargs, complete=False))

    def deny_revision():
        raise ValueError("stale revision")

    with pytest.raises(ValueError, match="stale revision"):
        publish(
            stores,
            tmp_path,
            lambda path, **kwargs: project(path, **kwargs, growth=2.0),
            before_put=deny_revision,
        )
    private.store_object("indicators.sqlite", body, sha256="a" * 64)
    with pytest.raises(LakePublishError, match="failed integrity"):
        publish(stores, tmp_path)
    assert read_current(serving, clock=lambda: KNOWN).serving == first.serving
    assert serving.put_keys == [WORLD_VIEW_KEY]
    assert list(tmp_path.glob("world-canonical-*")) == []


def test_world_is_optional_existing_assessment_input_with_actual_readback_cutoff(
    stores, tmp_path, capsys
):
    _, serving, _, _ = stores
    publish(stores, tmp_path)
    known_at = KNOWN + timedelta(minutes=3)
    fixed = read_current(serving, clock=lambda: known_at)
    with pytest.raises(ValueError, match="unavailable"):
        world_assessment_input(fixed.serving.payload, fixed.receipt, as_of=AS_OF, known_at=KNOWN)
    with pytest.raises(ValueError, match="differs"):
        world_assessment_input(
            fixed.serving.payload + b"\n", fixed.receipt, as_of=AS_OF, known_at=known_at
        )
    item = world_assessment_input(
        fixed.serving.payload, fixed.receipt, as_of=AS_OF, known_at=known_at
    )
    assert item.layer == "L2"
    assert item.available_at == known_at
    assert item.series_ids == (SOURCE,)
    assert fixed.receipt.view_sha256 in item.reference
    assert fixed.receipt.generation in item.reference
    view, receipt, nonexistent_app = (
        tmp_path / "view.json",
        tmp_path / "receipt.json",
        tmp_path / "app.sqlite",
    )
    view.write_bytes(fixed.serving.payload)
    receipt.write_text(fixed.receipt.model_dump_json())
    assert (
        assessment_cli(
            [
                "--db",
                str(nonexistent_app),
                "world-input",
                "--view",
                str(view),
                "--receipt",
                str(receipt),
                "--asof",
                AS_OF.isoformat(),
                "--known-at",
                known_at.isoformat(),
            ]
        )
        == 0
    )
    assert (
        capsys.readouterr().out
        == json.dumps(item.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n"
    )
    assert not nonexistent_app.exists()


def test_uncertain_write_is_resolved_by_single_exact_readback(stores, tmp_path, monkeypatch):
    from botocore.exceptions import ReadTimeoutError

    from baibai_engine.storage.objects.r2 import R2Error

    _, serving, _, _ = stores
    original = serving.put_file

    def lost_ack(*args, **kwargs):
        original(*args, **kwargs)
        raise R2Error("lost acknowledgement") from ReadTimeoutError(endpoint_url="test")

    monkeypatch.setattr(serving, "put_file", lost_ack)
    checked = publish(stores, tmp_path)
    assert checked.receipt.bind(checked.serving.payload).generation == checked.receipt.generation
    assert serving.put_keys == [WORLD_VIEW_KEY]


def test_world_research_inputs_select_observed_rows_and_single_policy_fact(
    stores, tmp_path, capsys
):
    _, serving, _, _ = stores
    publish(stores, tmp_path)
    known_at = KNOWN + timedelta(minutes=3)
    fixed = read_current(serving, clock=lambda: known_at)
    view = fixed.receipt.bind(fixed.serving.payload)
    view_path, receipt_path, app = (
        tmp_path / "view.json",
        tmp_path / "receipt.json",
        tmp_path / "app.sqlite",
    )
    view_path.write_bytes(fixed.serving.payload)
    receipt_path.write_text(fixed.receipt.model_dump_json())
    args = [
        "--db",
        str(app),
        "world-input",
        "--view",
        str(view_path),
        "--receipt",
        str(receipt_path),
        "--asof",
        AS_OF.isoformat(),
        "--known-at",
        known_at.isoformat(),
    ]
    assert (
        assessment_cli(
            [
                *args,
                "--macro",
                "US",
                "real_gdp_qoq",
                "2026-07-01",
                "--capital",
                "US",
                "portfolio",
                "2026-04-01",
                "--policy",
                "synthetic-0",
                "Paid",
            ]
        )
        == 0
    )
    result = json.loads(capsys.readouterr().out)
    macro, capital, policy = result["selections"]
    assert macro["observation"] == next(
        row.model_dump(mode="json")
        for row in view.macro
        if (row.area_id, row.metric, row.period_start) == ("US", "real_gdp_qoq", date(2026, 7, 1))
    )
    assert capital["observation"] == next(
        row.model_dump(mode="json")
        for row in view.capital
        if (row.area_id, row.category) == ("US", "portfolio")
    )
    event = next(event for event in view.policies if event.event_id == "synthetic-0")
    assert policy["event"] == event.model_dump(mode="json", exclude={"facts"})
    assert policy["fact"] == event.facts[0].model_dump(mode="json")
    assert result["input"] == world_assessment_input(
        fixed.serving.payload, fixed.receipt, as_of=AS_OF, known_at=known_at
    ).model_dump(mode="json")
    # The exact source evidence fits a formal US L3 draft without changing its
    # contract, including a ticker outside the optional JP research contract.
    assessment = OpportunityAssessment.model_validate(
        {
            "market": "US",
            "ticker": "SYN",
            "share_class": "ordinary",
            "currency": "USD",
            "as_of": AS_OF.isoformat(),
            "quote_date": AS_OF.isoformat(),
            "quote_price": "100",
            "horizon_end": "2027-12-31",
            "author": "synthetic",
            "conclusion": "undetermined",
            "rationale": "No issuer exposure inferred.",
            "countercase": "Contract evidence absent.",
            "revisit_when": "Read the issuer source.",
            "evidence": [item["evidence"] for item in result["selections"]],
        }
    )
    assessment.require_new_reviewed_inputs()
    assert [item.model_dump(mode="json") for item in assessment.evidence] == [
        item["evidence"] for item in result["selections"]
    ]
    # The exact query URL stays in the selected original; authored evidence is label-only.
    assert all(item.public_url is None for item in assessment.evidence)
    assert all(item.public_view().public_url is None for item in assessment.evidence)
    assert not app.exists()

    for selection, problem in (
        (["--macro", "US", "real_gdp_qoq", "2026-04-01"], "unavailable"),
        (["--capital", "US", "portfolio", "2026-07-01"], "unavailable"),
        (["--policy", "synthetic-0", "Unknown"], "unavailable"),
        (["--policy", "synthetic-1", "Paid"], "ambiguous"),
        (["--policy", "synthetic-0", "Paid"] * 2, "duplicate"),
    ):
        assert assessment_cli([*args, *selection]) == 1
        failure = capsys.readouterr()
        assert problem in failure.err
        assert not failure.out
    assert (
        assessment_cli(
            [
                *args[:-1],
                KNOWN.isoformat(),
                "--macro",
                "US",
                "real_gdp_qoq",
                "2026-07-01",
            ]
        )
        == 1
    )
    assert "cutoff" in capsys.readouterr().err
    assert not app.exists()


def test_fx_native_reference_keeps_optional_current_view_and_exact_research_key(stores, tmp_path):
    private, serving, _, original = stores
    before = publish(stores, tmp_path)
    assert b'"fx"' not in before.serving.payload
    path = tmp_path / "fx-canonical.sqlite"
    path.write_bytes(original)
    # Synthetic native rows only; no external rate or broker quote.
    with closing(sqlite3.connect(path)) as connection, connection:
        for day, idr in (
            (date(2021, 12, 30), "21000"),
            (date(2023, 12, 29), "22000"),
            (date(2026, 12, 30), "20000"),
            (AS_OF, "N/A"),
        ):
            confirm_snapshot(
                connection,
                source_id="ecb-fx",
                observed_at=day,
                fetched_at=KNOWN - timedelta(hours=1),
                records=[{"Date": day.isoformat(), "JPY": "180", "INR": "100", "IDR": idr}],
            )
        assert read_fx_frames(connection, as_of=AS_OF, known_at=KNOWN - timedelta(hours=2)) == ()
    private.store_object("indicators.sqlite", path.read_bytes())

    def with_fx(path, **kwargs):
        with closing(sqlite3.connect(path)) as connection:
            rows = read_fx_frames(connection, as_of=kwargs["as_of"], known_at=kwargs["known_at"])
        return project(path, **kwargs, fx=rows)

    expanded = publish(stores, tmp_path, with_fx)
    view = expanded.receipt.bind(expanded.serving.payload)
    five_year, three_year, frame = view.fx
    assert five_year.observed_at == date(2021, 12, 30)
    assert three_year.observed_at == date(2023, 12, 29)
    assert frame.observed_at == AS_OF
    assert view.generation != before.receipt.generation
    assert view.macro == before.receipt.bind(before.serving.payload).macro
    assert publish(stores, tmp_path, with_fx).serving == expanded.serving
    assert serving.put_keys == [WORLD_VIEW_KEY, WORLD_VIEW_KEY]
    selected = world_research_input(
        expanded.serving.payload,
        expanded.receipt,
        as_of=AS_OF,
        known_at=KNOWN,
        fx=(("INR", AS_OF.isoformat()), ("INR", "2021-12-30"), ("INR", "2023-12-29")),
    )
    assert selected["input"]["series_ids"] == ["ecb-fx"]
    selection, five_selection, three_selection = selected["selections"]
    assert (
        five_selection["observation"]["adopted_payload_sha256"] == five_year.adopted_payload_sha256
    )
    assert (
        three_selection["observation"]["adopted_payload_sha256"]
        == three_year.adopted_payload_sha256
    )
    assert selection["kind"] == "fx"
    assert selection["observation"]["adopted_payload_sha256"] == frame.adopted_payload_sha256
    assert selection["observation"]["quote"]["jpy_per_currency"] == 1.8
    with pytest.raises(ValueError, match="unavailable"):
        world_research_input(
            expanded.serving.payload,
            expanded.receipt,
            as_of=AS_OF,
            known_at=KNOWN,
            fx=(("IDR", AS_OF.isoformat()),),
        )
    with pytest.raises(ValueError, match="unavailable"):
        world_research_input(
            expanded.serving.payload,
            expanded.receipt,
            as_of=AS_OF,
            known_at=KNOWN,
            fx=(("INR", "2021-12-31"),),
        )


def test_exact_market_observation_selector_binds_same_world_without_changing_default(
    stores, tmp_path, capsys
):
    private, serving, _, _ = stores
    path = tmp_path / "canonical.sqlite"
    observed = date(2026, 12, 30)
    before = publish(stores, tmp_path)
    with closing(initialize_database(path)) as connection, connection:
        confirm_snapshot(
            connection,
            source_id="mof-jgbcm-all",
            observed_at=observed,
            fetched_at=KNOWN,
            records=[{"row": {"10年": "2.765"}}],
        )
    private.store_object("indicators.sqlite", path.read_bytes())

    def with_market(path, **kwargs):
        return project(
            path, **kwargs, market_observation=read_market_observation(path, as_of=kwargs["as_of"])
        )

    fixed = publish(stores, tmp_path, with_market)
    view = fixed.receipt.bind(fixed.serving.payload)
    assert view.market_observation is not None
    default = world_assessment_input(
        fixed.serving.payload, fixed.receipt, as_of=AS_OF, known_at=KNOWN
    )
    assert "jp.10y" not in default.series_ids  # Opt-in selection only.
    assert fixed.serving.payload == world_view_bytes(view)
    view_path = tmp_path / "market-view.json"
    receipt_path = tmp_path / "market-receipt.json"
    view_path.write_bytes(fixed.serving.payload)
    receipt_path.write_text(fixed.receipt.model_dump_json())
    args = [
        "world-input",
        "--view",
        str(view_path),
        "--receipt",
        str(receipt_path),
        "--asof",
        AS_OF.isoformat(),
        "--known-at",
        KNOWN.isoformat(),
    ]
    selector = ["--market", "jp.10y", observed.isoformat()]
    assert assessment_cli([*args, *selector, "--macro", "US", "real_gdp_qoq", "2026-07-01"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert set(data["input"]["series_ids"]) == {"jp.10y", SOURCE}
    assert data["input"]["reference"] == default.reference
    assert data["input"]["available_at"] == default.model_dump(mode="json")["available_at"]
    selection = next(item for item in data["selections"] if item["kind"] == "market")
    actual = selection["observation"]
    assert actual["economic_sha256"] == view.market_observation.economic_sha256
    assert actual["data"]["series_id"] == "jp.10y"
    assert actual["data"]["point"]["value"] == 2.765
    assert actual["source_references"] == [
        {
            "series_id": "jp.10y",
            "registered_source_id": "mof-jgbcm-all",
            "source_url": "https://www.mof.go.jp/jgbs/reference/interest_rate/data/jgbcm_all.csv",
            "reference_basis": "registered_definition",
        }
    ]
    assert "body_sha256" not in actual["data"]["point"]
    for invalid in (
        ["--market", "jp.10y", "2026-12-29"],
        ["--market", "jp.10y", "20261230"],
        ["--market", "jp.consumer_confidence", observed.isoformat()],
        selector * 2,
    ):
        assert assessment_cli([*args, *invalid]) == 1
        result = capsys.readouterr()
        assert not result.out
    with pytest.raises(ValueError, match="unavailable"):
        world_research_input(
            before.serving.payload,
            before.receipt,
            as_of=AS_OF,
            known_at=KNOWN,
            market=(("jp.10y", observed.isoformat()),),
        )
    assert serving.put_keys == [WORLD_VIEW_KEY, WORLD_VIEW_KEY]
