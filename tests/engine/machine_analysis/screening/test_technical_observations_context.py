"""市場並みの値動きでも比較不能でも、独立した財務仮説を消さない。"""

import pytest
from tests.engine.machine_analysis.screening.test_activity_context import no_other_match
from tests.helpers.financial_growth import models, payloads
from tests.helpers.technical_discovery import _metadata

from baibai_engine.machine_analysis.screening.policies.discovery import project_discovery_row


@pytest.mark.parametrize("case", ["market_parity", "stale", "field_absent", "model_absent"])
def test_relative_strength_does_not_gate_financial_research(case):
    stock = no_other_match()
    path = stock[0].payload["price_path"]["observations"]
    comparison = stock[1].payload["price_path_relative"]["comparisons"]["R20"]
    comparison.update(own_return=path["R20"]["value"], relative_return=0.1)
    financials, meta = models(payloads()), _metadata()
    before = project_discovery_row("1234", models=(*stock, *financials), metadata=meta)
    assert before["technical_state"] == "matched"
    if case == "market_parity":
        comparison["relative_return"] = 0.0
    elif case == "stale":
        path["R20"]["window_end_date"] = "2026-11-12"
    elif case == "field_absent":
        del path["R20"]
    else:
        stock = stock[1:]
    after = project_discovery_row("1234", models=(*stock, *financials), metadata=meta)
    assert after["technical_state"] == ("not_matched" if case == "market_parity" else "unavailable")
    assert after["financial_state"] == before["financial_state"] == "research_candidate"
    assert after["price_ready"] is (case != "model_absent")
    assert after["screening_lane"] == before["screening_lane"] == "growth_research"
    assert after["matched_paths"] == before["matched_paths"]
