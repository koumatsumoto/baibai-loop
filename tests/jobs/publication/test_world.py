import json
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256

import pytest
from tests.helpers.r2_store import VerifiedMemoryR2Store

from baibai_engine.cli.market_assessment import main as assessment_cli
from baibai_engine.data_collection.receipts.native_sources.documents import (
    SourceDocument,
    store_document,
)
from baibai_engine.data_collection.receipts.native_sources.store import initialize_database
from baibai_engine.investment_judgment.market_assessment.world_input import world_assessment_input
from baibai_engine.machine_analysis.observations.world_economy.contracts import (
    WorldCapitalFlow,
    WorldObservation,
    WorldPolicyEvent,
    WorldPolicyFact,
    WorldReceipt,
)
from baibai_engine.opportunities.model import OpportunityAssessment
from baibai_engine.storage.objects.r2 import LakePublishError
from baibai_engine.world_economy.projection import build_world_view, read_world_documents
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
    source_url="https://example.org/world",
    content_type="text/plain",
    fetched_at=KNOWN - timedelta(hours=1),
    payload=b"synthetic observation",
    metadata={},
)


def project(path, *, as_of, known_at, published_at, growth=1.0, complete=True):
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
        market_observation=None,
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
    assert all(item.public_url == DOCUMENT.source_url for item in assessment.evidence)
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
