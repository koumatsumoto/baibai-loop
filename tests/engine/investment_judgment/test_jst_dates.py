"""Current observed-price facts retain native-session timing, not invented clocks."""

from datetime import datetime

import pytest
from tests.helpers.calculation_inputs import fixture_inputs

from baibai_engine.investment_judgment.company_research.contracts import ObservedFact


def test_realtime_price_still_requires_a_source_observation_time():
    price = fixture_inputs()["input_snapshot"]["facts"][0]
    price["price_basis"] = "realtime"
    price.pop("observed_at", None)
    with pytest.raises(ValueError, match="requires observed_at"):
        ObservedFact.model_validate(price)


def test_daily_close_keeps_native_date_without_inventing_clock():
    price = fixture_inputs()["input_snapshot"]["facts"][0]
    price.pop("observed_at", None)
    typed = ObservedFact.model_validate(price)
    assert typed.price_basis == "last_close_unadjusted"
    assert typed.observed_at is None
    assert typed.as_of.isoformat() == "2026-10-14"


def test_same_price_instant_preserves_offset_equivalence():
    price = fixture_inputs()["input_snapshot"]["facts"][0]
    price["price_basis"] = "realtime"
    instants = ["2026-10-14T08:30:00+09:00", "2026-10-13T23:30:00Z"]
    assert datetime.fromisoformat(instants[0]) == datetime.fromisoformat(instants[1])
    assert (
        ObservedFact.model_validate({**price, "observed_at": instants[0]}).observed_at
        == ObservedFact.model_validate({**price, "observed_at": instants[1]}).observed_at
    )
