from contextlib import closing
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256

import pytest

from baibai_engine.data_collection.catalog import SourceDefinition
from baibai_engine.data_collection.providers import world_policy_official
from baibai_engine.data_collection.providers.world_policy_documents import (
    NIST_CHIPS,
    PIB_AUTO,
    POLICY_DOCUMENTS,
    USTR,
)
from baibai_engine.data_collection.receipts.native_sources.documents import (
    SourceDocument,
    read_documents,
    store_document,
)
from baibai_engine.data_collection.receipts.native_sources.store import initialize_database
from baibai_engine.data_collection.transport.context import IndicatorsProviderError
from baibai_engine.machine_analysis.observations.world_economy.policy import parse_policy_document

RECEIVED = datetime(2027, 1, 2, 6, 55, tzinfo=UTC)

# Reduced synthetic HTML retains only native region and semantic anchors. Values
# differ deliberately from the real three documents; collection never fills facts
# from the source identity. Actual original receipts are validated separately.
USTR_BODY = """<pre>
July 28, 2026 [FR Doc No: 2026-15181]
OFFICE OF THE UNITED STATES TRADE REPRESENTATIVE
each of 60 investigations
products that are entered for consumption, or withdrawn from warehouse for consumption
on or after 12:01 a.m. eastern time on July 24, 2026
goods loaded onto a vessel at the port of loading and in transit on the final mode
of transit before 12:01 a.m. eastern time on July 24, 2026, and entered for
consumption or withdrawn from warehouse for consumption before 12:01 a.m. eastern
time on July 28, 2026, shall not be subject to such additional duty
9. Cambodia: Determination of Action
determined to impose 8.5 percent tariffs on products of Cambodia, except as provided in Annex I and Annex II, Parts A and F, of this Notice.
10. Canada: Determination of Action
12. China, People's Republic of: Determination of Action
determined to impose 14.5 percent tariffs on products of China, except as provided in Annex I and Annex II, Part A, of this Notice.
13. Colombia: Determination of Action
24. India: Determination of Action
determined to impose 11 percent tariffs on products of India, except as provided in Annex I and Annex II, Part A
25. Indonesia: Determination of Action
determined to impose 9 percent tariffs on products of Indonesia, except as provided in Annex I and Annex II, Parts A and L
26. Iraq: Determination of Action
28. Japan: Determination of Action
determined to impose 13 percent tariffs net of MFN on products of Japan, except as provided in Annex I and Annex II, Part A
MFN tariff is less than 13 percent; Section 301 tariff shall be 13 percent;
MFN tariff is greater than or equal to 13 percent; Section 301 tariff applied shall be zero.
29. Jordan: Determination of Action
60. Vietnam: Determination of Action
determined to impose 12.75 percent tariffs on products of Vietnam, except as provided in Annex I and Annex II, Part A, of this Notice.
III. USTR Responses to Significant Comments
</pre>"""
PIB_BODY = """<div id="thd1">Ministry of Heavy Industries 25 NOV 2026 3:56PM</div>
<div id="condiv">PLI Scheme for Automobile and Auto Component Industry
FY 2026–27 as of 25<sup>th</sup> November 2026:
approved budgetary outlay of ₹7,800 crore and disbursements under the scheme reached ₹200.01 crore;
inception has reached ₹500 crore. 30<sup>th</sup> September 2026,
reported cumulative investments of ₹3,000 crore, targeted investment of ₹2,000 crore,
incremental sales of ₹4,000 crore FY 2019–20.
minimum Domestic Value Addition (DVA) of 50% for eligible products to qualify for incentives.
</div>"""
NIST_BODY = """<h1 class="nist-page__title">Department of Commerce Announces Finalization of CHIPS R&amp;D Award with GlobalFoundries</h1>
<time>December 9, 2026</time>
<p>announced the signing of a final R&amp;D award under the CHIPS and Science Act of up to $250 million to GlobalFoundries at U.S. Photonics Technology Center.</p>"""


def _document(source_id, body):
    spec = POLICY_DOCUMENTS[source_id]
    return SourceDocument(
        source_id=source_id,
        request_key=spec.published_on.isoformat(),
        source_url=spec.url,
        content_type="text/html",
        fetched_at=RECEIVED,
        payload=body.encode(),
        metadata={"edition": spec.edition},
    )


@pytest.mark.parametrize(
    ("source_id", "body", "expected"),
    [
        (
            USTR,
            USTR_BODY,
            (
                ("statutory_rate", 11),
                ("statutory_rate", 9),
                ("statutory_rate", 13),
                ("statutory_rate", 12.75),
                ("statutory_rate", 14.5),
                ("statutory_rate", 8.5),
            ),
        ),
        (
            PIB_AUTO,
            PIB_BODY,
            (
                ("approved", 7800),
                ("paid", 200.01),
                ("paid", 500),
                ("actual", 3000),
                ("target", 2000),
                ("actual", 4000),
            ),
        ),
        (NIST_CHIPS, NIST_BODY, (("upper_limit", 250),)),
    ],
)
def test_native_policy_facts_keep_receipt_and_distinct_meaning(source_id, body, expected, tmp_path):
    document = _document(source_id, body)
    with closing(initialize_database(tmp_path / "indicators.sqlite")) as connection:
        with connection:
            assert store_document(connection, document)
        key = document.request_key
        assert not tuple(
            read_documents(
                connection, source_id, request_key=key, cutoff=RECEIVED - timedelta(microseconds=1)
            )
        )
        (retained,) = read_documents(connection, source_id, request_key=key, cutoff=RECEIVED)
    (event,) = parse_policy_document(retained)
    assert event.receipt.body_sha256 == sha256(document.payload).hexdigest()
    assert event.receipt.received_at == RECEIVED
    assert event.receipt.source_url == document.source_url
    assert event.published_on == POLICY_DOCUMENTS[source_id].published_on
    assert tuple((fact.meaning, fact.value) for fact in event.facts) == expected
    if source_id == USTR:
        assert event.status == "effective"
        assert event.effective_from == date(2026, 7, 24)
        assert event.effective_through is None
        assert event.receipt.released_at is None
        assert tuple(fact.label for fact in event.facts) == (
            "インド原産品の追加制度税率（例外あり）",
            "インドネシア原産品の追加制度税率（例外あり）",
            "日本原産品のMFN＋301条合算閾値（例外あり）",
            "ベトナム原産品の追加制度税率（例外あり）",
            "中国原産品の追加制度税率（例外あり）",
            "カンボジア原産品の追加制度税率（例外あり）",
        )
        assert all(fact.unit == "%" for fact in event.facts)
        assert "インド・日本・ベトナム・中国はII A" in event.scope
        assert "インドネシアはII A・L、カンボジアはII A・F" in event.scope
    elif source_id == PIB_AUTO:
        assert event.status == "implementation_reported"
        assert event.receipt.released_at is not None
        assert event.receipt.released_at.astimezone(UTC) == datetime(
            2026, 11, 25, 10, 26, tzinfo=UTC
        )
    else:
        assert event.status == "announced"
        assert event.effective_from is None


@pytest.mark.parametrize(
    ("source_id", "body", "original", "changed"),
    [
        (
            USTR,
            USTR_BODY,
            "transit before 12:01 a.m. eastern time on July 24, 2026",
            "transit before 12:01 a.m. eastern time on July 25, 2026",
        ),
        (
            USTR,
            USTR_BODY,
            "MFN tariff is greater than or equal to 13 percent",
            "MFN tariff is greater than 12.5 percent",
        ),
        (
            USTR,
            USTR_BODY,
            "products of Cambodia, except as provided in Annex I and Annex II, Parts A and F,",
            "products of Cambodia, except as provided in Annex I and Annex II, Part A,",
        ),
        (
            USTR,
            USTR_BODY,
            "products of China, except as provided in Annex I and Annex II, Part A,",
            "products of China, except as provided in Annex I and Annex II, Parts A and L,",
        ),
        (
            USTR,
            USTR_BODY,
            "12.75 percent tariffs on products of Vietnam,",
            "12.75 percent tariffs net of MFN on products of Vietnam,",
        ),
        (PIB_AUTO, PIB_BODY, "inception has reached ₹500 crore", "target is ₹500 crore"),
        (NIST_CHIPS, NIST_BODY, "up to $250 million", "$250 million already paid"),
    ],
)
def test_changed_scope_or_amount_meaning_is_not_silently_projected(
    source_id, body, original, changed
):
    with pytest.raises(ValueError, match=r"curated policy fact|MFN interaction|transit exemption"):
        parse_policy_document(_document(source_id, body.replace(original, changed)))


def test_curated_acquisition_keeps_exact_body_and_rejects_wrong_source(monkeypatch):
    spec = POLICY_DOCUMENTS[NIST_CHIPS]
    source = SourceDefinition(
        source_id=NIST_CHIPS,
        provider="world_policy_official",
        source_url=spec.url,
        provider_series_id=spec.published_on.isoformat(),
        frequency="event",
        acquisition="on_demand",
    )
    calls = []

    def fetch(_session, url, **kwargs):
        calls.append((url, kwargs["allow_redirects"]))
        return NIST_BODY.encode()

    monkeypatch.setattr(world_policy_official, "fetch_bytes", fetch)
    provider = world_policy_official.WorldPolicyOfficialSource()
    receipt = provider.fetch_document(source, session=object(), end=RECEIVED.date())
    assert calls == [(spec.url, False)]
    assert receipt.payload == NIST_BODY.encode()
    assert receipt.request_key == spec.published_on.isoformat()
    with pytest.raises(IndicatorsProviderError, match="beyond requested"):
        provider.fetch_document(source, session=object(), end=date(2026, 12, 8))
    with pytest.raises(IndicatorsProviderError, match="curated policy source"):
        provider.fetch_document(
            replace(source, source_url="https://example.invalid"),
            session=object(),
            end=RECEIVED.date(),
        )
    with pytest.raises(ValueError, match="receipt identity"):
        parse_policy_document(replace(receipt, request_key="2026-12-08"))
    assert calls == [(spec.url, False)]
