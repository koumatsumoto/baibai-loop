"""The filing's reported share count has an instant distinct from the report end."""

from dataclasses import replace
from datetime import date, timedelta
from hashlib import sha256
from json import dumps, loads

import pytest
from tests.engine.machine_analysis.observations.financials.test_sec_fiscal_observations import (
    _ALPHABET,
    _CUTOFF,
    _quarter,
    _subjects,
)

from baibai_engine.machine_analysis.observations.financials.sec_companyfacts import (
    SecPublicFilingObservation,
    SecReportedCommonShares,
    observe_sec_reported_common_shares,
    sec_filing_index_url,
)
from baibai_engine.machine_analysis.observations.financials.sec_fiscal_observations import (
    observe_sec_issuer_financials,
)

TAG = "EntityCommonStockSharesOutstanding"
MEASURED = date(2026, 8, 21)
COUNT = 139_862_589


def _row(source, **updates):
    return {
        "accn": source.filing.accession,
        "form": source.filing.form,
        "end": MEASURED.isoformat(),
        "val": COUNT,
        **updates,
    }


def _source(*, rows=None, unit="shares"):
    source = _quarter(_ALPHABET)
    data = loads(source.capture.body)
    data["facts"]["dei"] = {TAG: {"units": {unit: [_row(source, **r) for r in (rows or [{}])]}}}
    body = dumps(data).encode()
    return replace(
        source,
        capture=replace(source.capture, body=body, body_sha256=sha256(body).hexdigest()),
        publicly_observed_by=SecPublicFilingObservation(
            _ALPHABET,
            source.filing.accession,
            _CUTOFF,
            "public:index",
            sec_filing_index_url(_ALPHABET, source.filing.accession),
            source.report_end,
        ),
    )


def _read(source, *, cutoff=_CUTOFF):
    return observe_sec_reported_common_shares(
        source.capture,
        source.filing,
        expected_cik=_ALPHABET,
        report_end=source.report_end,
        cutoff=cutoff,
        publicly_observed_by=source.publicly_observed_by,
    )


def test_cover_instant_is_not_report_end_and_does_not_allocate_stock_classes():
    source = _source(rows=[{}, {}, {"accn": f"{_ALPHABET}-26-000088", "form": "8-K"}])
    observation = _read(source)
    assert isinstance(observation, SecReportedCommonShares)
    assert observation.shares == COUNT
    assert observation.measurement_date == MEASURED > source.report_end
    assert observation.filing == source.filing
    assert observation.companyfacts_body_sha256 == source.capture.body_sha256
    assert observation.companyfacts_receipt_id == source.capture.receipt_id
    assert observation.publicly_observed_by == source.publicly_observed_by
    assert observation.fact_paths == tuple(f"/facts/dei/{TAG}/units/shares/{i}" for i in (0, 1))
    (issuer,) = observe_sec_issuer_financials(
        _subjects(_ALPHABET, "GOOG", "GOOGL"), {_ALPHABET: source}, cutoff=_CUTOFF
    )
    assert issuer.symbols == ("GOOG", "GOOGL")
    assert issuer.reported_common_shares == observation
    assert issuer.periodic_period_end == source.report_end


@pytest.mark.parametrize(
    "rows",
    [
        [{}, {"val": COUNT + 1}],
        [{}, {"end": "2026-08-22"}],
        [{"start": "2026-01-01"}],
        [{"end": "2026-08-28"}],
        [{"val": 0}],
        [{"val": 1.5}],
        [{"val": str(COUNT)}],
        [{"form": "10-Q/A"}],
    ],
)
def test_ambiguous_or_invalid_cover_observation_does_not_remove_periodic_facts(rows):
    source = _source(rows=rows)
    assert _read(source) is None
    (issuer,) = observe_sec_issuer_financials((), {_ALPHABET: source}, cutoff=_CUTOFF)
    assert issuer.reported_common_shares is None
    assert isinstance(issuer.periodic, tuple)
    assert issuer.periodic_accession == source.filing.accession


def test_missing_scope_wrong_unit_and_receipt_clock_are_not_guessed():
    source = _source()
    assert _read(_source(unit="USD")) is None
    assert _read(_source(rows=[{"accn": f"{_ALPHABET}-26-000088"}])) is None
    assert _read(replace(source, publicly_observed_by=None)) is None
    assert _read(source, cutoff=_CUTOFF - timedelta(microseconds=1)) is None
    assert _read(replace(source, capture=replace(source.capture, body_sha256="0" * 64))) is None
