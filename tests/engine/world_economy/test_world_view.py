from contextlib import closing
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256

import pytest
from pydantic import ValidationError

from baibai_engine.data_collection.providers import (
    world_industrial_production_document,
    world_macro_document,
    world_oecd_stes_document,
    world_retail_volume_document,
)
from baibai_engine.data_collection.receipts.native_sources.documents import (
    SourceDocument,
    store_document,
)
from baibai_engine.data_collection.receipts.native_sources.store import initialize_database
from baibai_engine.machine_analysis.observations.world_economy.contracts import (
    WorldCapitalFlow,
    WorldObservation,
    WorldPolicyEvent,
    WorldPolicyFact,
    WorldReceipt,
    WorldTicObservation,
    WorldTradeIndex,
    WorldTradeObservation,
    quarter_end,
)
from baibai_engine.machine_analysis.observations.world_economy.profile import (
    WORLD_AREAS,
    WORLD_SOURCE_PROFILE,
)
from baibai_engine.world_economy.projection import (
    build_world_view,
    read_world_documents,
    verify_world_receipt,
)
from baibai_engine.world_economy.view import (
    decode_world_view,
    require_world_publication_ready,
    world_view_bytes,
)

AS_OF = date(2026, 12, 31)
KNOWN = datetime(2026, 12, 31, 14, tzinfo=UTC)
Q2 = date(2026, 4, 1)
Q3 = date(2026, 7, 1)
AREAS = ("JP", "US", "CN", "IN")


def _document(
    source_id="world_oecd_g20_gdp", *, request_key="current", payload=b"synthetic", time=KNOWN
):
    return SourceDocument(
        source_id=source_id,
        request_key=request_key,
        source_url="https://example.org/source",
        content_type="text/plain",
        fetched_at=time,
        payload=payload,
        metadata={},
    )


def _receipt(**kwargs):
    return WorldReceipt.from_document(_document(**kwargs), edition="synthetic test")


def _growth(area_id, quarter=Q3, *, receipt=None, value=1.0, status="observed"):
    return WorldObservation(
        area_id=area_id,
        metric="real_gdp_qoq",
        period_start=quarter,
        period_end=quarter_end(quarter),
        frequency="quarterly",
        unit="percent",
        value=value,
        status=status,
        definition="real seasonally adjusted, nonannualized",
        receipt=receipt or _receipt(),
    )


def _capital(area, category, quarter=Q2, *, receipt=None):
    return WorldCapitalFlow(
        area_id=area,
        period_start=quarter,
        period_end=quarter_end(quarter),
        category=category,
        currency="USD",
        assets=10,
        liabilities=15,
        net_inflow=5,
        reported_net=-5,
        reported_net_basis="assets_minus_liabilities",
        definition="quarterly transactions; actual USD",
        receipt=receipt or _receipt(),
    )


def _ready(*, receipt=None):
    receipt = receipt or _receipt()
    macro = [_growth(area, receipt=receipt) for area in AREAS]
    for area in AREAS:
        macro.extend(
            (
                WorldObservation(
                    area_id=area,
                    metric="headline_cpi_yoy",
                    period_start=date(2026, 11, 1),
                    period_end=date(2026, 11, 30),
                    frequency="monthly",
                    unit="percent",
                    value=2,
                    status="observed",
                    definition="headline year-on-year",
                    receipt=receipt,
                ),
                WorldObservation(
                    area_id=area,
                    metric="policy_rate",
                    period_start=date(2026, 12, 20),
                    period_end=date(2026, 12, 20),
                    frequency="daily",
                    unit="percent",
                    value=1,
                    upper_value=1.25,
                    status="observed",
                    definition="reported policy range",
                    receipt=receipt,
                ),
            )
        )
    capital = [
        _capital(area, category, receipt=receipt)
        for area in AREAS
        for category in ("direct", "portfolio", "other")
    ]
    capital.extend(
        _capital("JP", category, Q3, receipt=receipt)
        for category in ("direct", "portfolio", "other")
    )
    policies = [
        WorldPolicyEvent(
            event_id=f"e{index}",
            area_id=area,
            title="Synthetic policy",
            status="announced",
            published_on=date(2026, 12, 1),
            effective_from=date(2027, 1, 1),
            sector="example",
            scope="published scope",
            facts=(
                WorldPolicyFact(
                    label="statutory rate", value=10, unit="percent", meaning="statutory_rate"
                ),
            ),
            receipt=receipt,
        )
        for index, area in enumerate(("US", "US", "IN"))
    ]
    return macro, capital, policies


def _build(
    macro=(),
    capital=(),
    policies=(),
    *,
    trade=(),
    trade_indices=(),
    tic=(),
    known_at=KNOWN,
    published_at=KNOWN,
    as_of=AS_OF,
):
    return build_world_view(
        as_of=as_of,
        known_at=known_at,
        published_at=published_at,
        macro=macro,
        capital=capital,
        policies=policies,
        market_observation=None,
        trade=trade,
        trade_indices=trade_indices,
        tic=tic,
    )


def _trade(*, receipt=None, **changes):
    # Synthetic observation, not a claim about the source's real statistics.
    values = dict(
        reporter_area_id="JP",
        partner_code="EU",
        partner_label="EU",
        partner_kind="aggregate",
        direction="export",
        commodity_id="passenger_cars",
        commodity_label="Passenger cars",
        period_start=date(2026, 11, 1),
        period_end=date(2026, 11, 30),
        published_on=date(2026, 12, 25),
        edition_status="detailed",
        value_basis="FOB",
        value_million_jpy=123,
        quantity=40,
        quantity_unit="NO",
        value_yoy_percent=5.5,
        quantity_yoy_percent=None,
        definition="Reported principal commodity, nominal million JPY, not company sales.",
        receipt=receipt or _receipt(source_id="world_jp_customs_trade"),
    )
    return WorldTradeObservation.model_validate(values | changes)


def test_optional_trade_does_not_replace_prior_wire_or_interpret_unobserved_as_zero():
    original = _build(*_ready())
    empty = _build(*_ready(), trade=())
    assert world_view_bytes(original) == world_view_bytes(empty)
    assert b'"trade"' not in world_view_bytes(empty)
    assert decode_world_view(world_view_bytes(original)) == original
    row = _trade()
    expanded = _build(*_ready(), trade=[row])
    assert expanded.trade == (row,)
    assert expanded.generation != original.generation
    assert expanded.model_dump(exclude={"trade", "generation"}) == original.model_dump(
        exclude={"trade", "generation"}
    )
    assert decode_world_view(world_view_bytes(expanded)) == expanded
    assert row.receipt in expanded.receipts()
    assert expanded.trade[0].partner_code == "EU"  # Not the euro area.
    assert expanded.trade[0].quantity_yoy_percent is None
    assert _build(trade=[_trade(quantity=0, value_million_jpy=0)]).trade[0].quantity == 0
    with pytest.raises(ValidationError, match="trade scope"):
        _build(trade=[row, row])
    with pytest.raises(ValidationError, match="period cutoff"):
        _build(trade=[row], as_of=date(2026, 12, 24))
    with pytest.raises(ValidationError, match="precedes a retained"):
        _build(trade=[_trade(receipt=_receipt(time=KNOWN + timedelta(hours=1)))])


@pytest.mark.parametrize(
    "changes",
    [
        {"reporter_area_id": "US"},
        {"partner_code": "EA"},
        {"value_million_jpy": None, "value_yoy_percent": 1},
        {"quantity": None, "quantity_yoy_percent": 1},
        {"value_yoy_percent": -101},
        {"partner_code": "EU", "partner_kind": "country"},
        {"value_basis": "CIF"},
        {"quantity_unit": None},
        {"value_million_jpy": -1},
        {"period_end": date(2026, 11, 29)},
        {"published_on": date(2026, 11, 29)},
    ],
)
def test_trade_source_dimensions_are_not_interchangeable(changes):
    with pytest.raises(ValidationError):
        _trade(**changes)


def _trade_index(*, receipt=None, **changes):
    values = dict(
        reporter_area_id="JP",
        partner_code="WORLD",
        partner_label="WORLD",
        partner_kind="aggregate",
        direction="import",
        period_start=date(2026, 11, 1),
        period_end=date(2026, 11, 30),
        published_on=date(2026, 12, 25),
        base_year=2020,
        observation_status="provisional",
        value_index=210.0,
        quantity_index=103.0,
        price_index=204.0,
        value_yoy_percent=25.5,
        quantity_yoy_percent=4.1,
        price_yoy_percent=20.3,
        definition="Synthetic source-defined indexes, 2020=100.",
        receipt=receipt or _receipt(source_id="world_jp_customs_trade"),
    )
    return WorldTradeIndex.model_validate(values | changes)


def test_trade_index_is_separate_optional_actual_value_and_quantity_with_same_receipt():
    trade = _trade()
    before = _build(*_ready(), trade=[trade])
    index = _trade_index(receipt=trade.receipt)
    after = _build(*_ready(), trade=[trade], trade_indices=[index])
    assert b'"trade_indices"' not in world_view_bytes(before)
    assert decode_world_view(world_view_bytes(before)) == before
    assert after.trade == before.trade
    assert after.trade_indices == (index,)
    assert after.generation != before.generation
    assert index.receipt in after.receipts()
    assert decode_world_view(world_view_bytes(after)) == after
    with pytest.raises(ValidationError, match="duplicate coordinates"):
        _build(trade=[trade], trade_indices=[index, index])
    with pytest.raises(ValidationError, match="period cutoff"):
        _build(trade_indices=[index], as_of=date(2026, 12, 24))


@pytest.mark.parametrize(
    "changes",
    [
        {"base_year": 2015},
        {"reporter_area_id": "US"},
        {"partner_code": "EA"},
        {"partner_code": "KR"},
        {"observation_status": "fixed"},
        {"value_index": None},
        {"quantity_index": -1},
        {"price_yoy_percent": -101},
        {"published_on": date(2026, 11, 29)},
    ],
)
def test_trade_index_source_dimensions_and_actual_levels(changes):
    with pytest.raises(ValidationError):
        _trade_index(**changes)


def test_tic_monthly_signed_lines_are_separate_optional_source_bound_facts():
    before = _build(*_ready())
    row = WorldTicObservation(
        reporter_area_id="US",
        series_id="monthly_portfolio_inflows",
        source_label="Mixed total",
        source_line=30,
        measure="mixed_portfolio_inflow",
        sector="total",
        basis="net_dollar_portfolio_inflow",
        period_start=date(2026, 10, 1),
        period_end=date(2026, 10, 31),
        published_on=date(2026, 12, 15),
        value_usd_billion=19.1,
        definition="Synthetic mixed flows, not securities or FDI",
        receipt=_receipt(source_id="world_us_tic_monthly"),
    )
    after = _build(*_ready(), tic=[row])
    assert b'"tic"' not in world_view_bytes(before)
    assert decode_world_view(world_view_bytes(before)) == before
    assert after.capital == before.capital
    assert after.tic == (row,)
    assert after.generation != before.generation
    assert row.receipt in after.receipts()
    assert decode_world_view(world_view_bytes(after)) == after
    assert (
        WorldTicObservation.model_validate(
            row.model_dump() | {"value_usd_billion": -1}
        ).value_usd_billion
        == -1
    )
    for invalid in (
        {"reporter_area_id": "JP"},
        {"basis": "foreign_net_us_acquisition"},
        {"period_end": date(2026, 11, 1)},
        {"published_on": date(2026, 10, 1)},
    ):
        with pytest.raises(ValidationError):
            WorldTicObservation.model_validate(row.model_dump() | invalid)
    with pytest.raises(ValidationError, match="duplicate coordinates"):
        _build(tic=[row, row])
    with pytest.raises(ValidationError, match="period cutoff"):
        _build(tic=[row], as_of=date(2026, 12, 14))


def test_complete_pilot_uses_separate_quarters_and_exact_wire():
    view = _build(*_ready())
    require_world_publication_ready(view)
    assert len(view.areas) == 28
    assert view.areas == WORLD_AREAS
    assert view.common_quarter == Q3
    assert view.capital_common_quarter == Q2  # One country's later quarter is not a comparison.
    assert decode_world_view(world_view_bytes(view)) == view
    assert view.generation == view.content_sha256()


def test_partial_pilot_is_not_a_published_economy_view():
    macro, capital, policies = _ready()
    with pytest.raises(ValueError, match="insufficient actual"):
        require_world_publication_ready(_build(macro[:1], capital, policies))
    with pytest.raises(ValueError, match="capital transactions"):
        require_world_publication_ready(_build(macro, capital[:3], policies))
    with pytest.raises(ValueError, match="policy events"):
        require_world_publication_ready(_build(macro, capital, policies[:2]))
    empty = _build()
    assert empty.macro == ()
    assert empty.capital_common_quarter is None


def test_source_recheck_not_new_content_but_changed_bytes_are():
    first = _build(*_ready())
    later = KNOWN + timedelta(hours=1)
    same = _build(*_ready(receipt=_receipt(time=later)), known_at=later, published_at=later)
    changed = _build(
        *_ready(receipt=_receipt(time=later, payload=b"revised")),
        known_at=later,
        published_at=later,
    )
    assert same.generation == first.generation
    assert same.receipts()[0].received_at != first.receipts()[0].received_at
    assert changed.generation != first.generation
    with pytest.raises(ValidationError, match="precedes a retained"):
        _build(*_ready(receipt=_receipt(time=later)))
    with pytest.raises(ValidationError, match="generation differs"):
        decode_world_view(world_view_bytes(first).replace(first.generation.encode(), b"0" * 64))


def test_missing_rate_and_signed_capital_have_distinct_semantics():
    with pytest.raises(ValidationError, match="missing is not zero"):
        _growth("JP", value=0, status="missing")
    missing = _growth("JP", value=None, status="missing")
    assert missing.value is None
    with pytest.raises(ValidationError, match="net inflow"):
        WorldCapitalFlow.model_validate({**_capital("JP", "direct").model_dump(), "net_inflow": -5})
    net_only = WorldCapitalFlow.model_validate(
        {**_capital("JP", "direct").model_dump(), "assets": None, "liabilities": None}
    )
    assert net_only.net_inflow == 5
    assert net_only.assets is None
    assert net_only.liabilities is None
    with pytest.raises(ValidationError, match="HTTPS"):
        WorldReceipt.model_validate(
            {**_receipt().model_dump(), "source_url": "https://user:secret@example.org/"}
        )
    with pytest.raises(ValueError, match="overlap"):
        _build([_growth("JP"), _growth("JP")])


def test_latest_missing_policy_keeps_one_prior_actual_measurement_without_filling_gap():
    receipt = _receipt(source_id="world_bis_policy_rate")

    def policy(day, value, status="observed", *, source=receipt):
        return WorldObservation(
            area_id="PH",
            metric="policy_rate",
            period_start=day,
            period_end=day,
            frequency="daily",
            unit="percent",
            value=value,
            status=status,
            definition="test daily report",
            receipt=source,
        )

    older = policy(date(2026, 11, 30), 5.5)
    earlier = policy(date(2026, 12, 17), 5.5)
    prior = policy(date(2026, 12, 18), 5.75)
    latest = policy(date(2026, 12, 20), None, "missing")
    assert _build([older, earlier, prior, latest]).macro == (older, prior, latest)
    assert _build([older, latest]).macro == (older, latest)
    assert _build([older, earlier, prior]).macro == (older, prior)
    assert _build([earlier, latest.model_copy(update={"status": "withdrawn"})]).macro == (
        latest.model_copy(update={"status": "withdrawn"}),
    )
    other = policy(date(2026, 12, 18), 5.75, source=_receipt(payload=b"other"))
    assert _build([older, other, latest]).macro == (older, latest)
    assert _build([latest]).macro == (latest,)


def test_read_only_world_profile_respects_original_request_and_receipt_cutoff(tmp_path):
    path = tmp_path / "economic.sqlite"
    current = _document("world_bis_headline_cpi", time=KNOWN - timedelta(days=2))
    changed = _document(
        "world_bis_headline_cpi", time=KNOWN + timedelta(hours=1), payload=b"late edition"
    )
    policy = _document(
        "world-us-ustr-2026-15181", request_key="2026-07-28", time=KNOWN - timedelta(days=1)
    )
    unrelated = _document("fred-unrelated")
    with closing(initialize_database(path)) as connection, connection:
        for document in (current, changed, policy, unrelated):
            store_document(connection, document)
    before = sha256(path.read_bytes()).hexdigest()
    rows = list(read_world_documents(path, as_of=AS_OF, known_at=KNOWN))
    assert [(family, doc.source_id, doc.payload) for family, doc in rows] == [
        ("macro", current.source_id, current.payload),
        ("policy", policy.source_id, policy.payload),
    ]
    assert all(doc.source_id in {source for _, source in WORLD_SOURCE_PROFILE} for _, doc in rows)
    receipt = WorldReceipt.from_document(current)
    verify_world_receipt(current, sha256(current.payload).hexdigest(), receipt)
    with pytest.raises(ValueError, match="exact retained original"):
        verify_world_receipt(changed, sha256(changed.payload).hexdigest(), receipt)
    assert sha256(path.read_bytes()).hexdigest() == before


def _bounded_document(
    source_id, *, requested, received, payload, returned=None, history_start=None
):
    """Synthetic selection fixture; no observation body is decoded here."""
    if source_id in (
        world_industrial_production_document.SOURCE_ID,
        world_retail_volume_document.SOURCE_ID,
    ):
        query = (
            world_industrial_production_document
            if source_id == world_industrial_production_document.SOURCE_ID
            else world_retail_volume_document
        )
        first, last = world_oecd_stes_document.requested_window(requested)
        url = query.request_url(requested)
        content_type = query.CONTENT_TYPE
        metadata = {
            "edition": query.EDITION,
            "query_start": first.isoformat(),
            "completed_through": last.isoformat(),
        }
    else:
        source = world_macro_document.SOURCES[source_id]
        url = world_macro_document.request_url(source_id, requested, history_start=history_start)
        content_type = source.content_type
        last = world_macro_document.completed_quarter(requested)
        metadata = {
            "edition": source.edition,
            "completed_through": last.isoformat(),
        }
    metadata["last_period"] = (returned or last).isoformat()
    return SourceDocument(
        source_id=source_id,
        request_key="current",
        source_url=url,
        content_type=content_type,
        fetched_at=received,
        payload=payload,
        metadata=metadata,
    )


@pytest.mark.parametrize(
    "source_id",
    [
        world_macro_document.GDP_G20,
        world_macro_document.GDP_EXTRA,
        world_macro_document.OECD_HOUSEHOLD_CONSUMPTION,
        world_macro_document.OECD_TRADE_VOLUME,
        world_industrial_production_document.SOURCE_ID,
        world_retail_volume_document.SOURCE_ID,
    ],
)
def test_bounded_current_does_not_drop_returned_period_outside_later_request(tmp_path, source_id):
    path = tmp_path / "economic.sqlite"
    original = _bounded_document(
        source_id,
        requested=date(2026, 10, 1),
        received=KNOWN - timedelta(days=4),
        payload=b"current scope",
    )
    revised = replace(
        original, fetched_at=KNOWN - timedelta(days=3), payload=b"same scope revision"
    )
    older_scope = _bounded_document(
        source_id,
        requested=date(2026, 7, 1),
        received=KNOWN - timedelta(days=2),
        payload=b"later receipt of an earlier scope",
    )
    withdrawn = replace(
        original,
        fetched_at=KNOWN - timedelta(days=1),
        metadata={**original.metadata, "last_period": "2026-06-30"},
        payload=b"same scope legitimately omits latest observation",
    )
    future = _bounded_document(
        source_id,
        requested=date(2027, 1, 1),
        received=KNOWN + timedelta(days=1),
        payload=b"more recent scope outside the first receipt cutoff",
    )
    with closing(initialize_database(path)) as connection, connection:
        for document in (original, revised, older_scope, withdrawn, future):
            assert store_document(connection, document)
    before = sha256(path.read_bytes()).hexdigest()
    assert (
        list(
            read_world_documents(
                path, as_of=AS_OF, known_at=original.fetched_at - timedelta(seconds=1)
            )
        )
        == []
    )
    for cutoff, expected in (
        (original.fetched_at, original),
        (revised.fetched_at, revised),
        (older_scope.fetched_at, revised),
        (KNOWN, withdrawn),
        (future.fetched_at, future),
    ):
        [(_, selected)] = read_world_documents(path, as_of=AS_OF, known_at=cutoff)
        assert selected == expected
    assert sha256(path.read_bytes()).hexdigest() == before
    # Scope metadata must match the exact bounded source URL. Do not fall back
    # to a previous receipt if that identity is invalid.
    forged = replace(
        older_scope, source_url=original.source_url, fetched_at=KNOWN, payload=b"invalid scope"
    )
    with closing(initialize_database(path)) as connection, connection:
        assert store_document(connection, forged)
    with pytest.raises(ValueError, match=r"identity differs|receipt differs"):
        list(read_world_documents(path, as_of=AS_OF, known_at=KNOWN))


def test_new_deeper_trade_history_can_omit_unreturned_request_end(tmp_path):
    # The retained P6/P7 edition requested 2024Q1-2026Q4 but returned through Q3.
    # The later 2017Q1-2026Q3 edition expanded depth without losing a returned
    # period. These opaque fixture bytes represent the two exact request scopes.
    path = tmp_path / "economic.sqlite"
    source_id = world_macro_document.OECD_TRADE_VOLUME
    shorter = _bounded_document(
        source_id,
        requested=date(2027, 1, 1),
        received=datetime.fromisoformat("2027-01-02T10:49:25.041045Z"),
        history_start=date(2024, 1, 1),
        returned=date(2026, 9, 30),
        payload=b"short history, latest requested quarter not returned",
    )
    deeper = _bounded_document(
        source_id,
        requested=date(2026, 10, 1),
        received=datetime.fromisoformat("2027-01-02T11:36:00.057499Z"),
        history_start=date(2017, 1, 1),
        returned=date(2026, 9, 30),
        payload=b"deeper history",
    )
    with closing(initialize_database(path)) as connection, connection:
        for document in (shorter, deeper):
            assert store_document(connection, document)
    for expected in (shorter, deeper):
        [(_, selected)] = read_world_documents(
            path, as_of=date(2027, 1, 2), known_at=expected.fetched_at
        )
        assert selected == expected


def test_world_profile_does_not_expand_existing_machine_inputs():
    from baibai_engine.data_collection.acquisition.policy import (
        acquisition_group_sources,
        acquisition_groups,
    )
    from baibai_engine.data_collection.catalog import load_sources
    from baibai_engine.machine_analysis.observations.economic_indicators.definitions import (
        load_definitions,
    )

    world = {source_id for _, source_id in WORLD_SOURCE_PROFILE}
    assert not world.intersection(series.source_id for series in load_definitions().series)
    assert not world.intersection(
        source.source_id
        for group in acquisition_groups()
        for source in acquisition_group_sources(group)
    )
    assert all(
        source.acquisition == "on_demand"
        for source in load_sources().values()
        if source.source_id in world
    )
