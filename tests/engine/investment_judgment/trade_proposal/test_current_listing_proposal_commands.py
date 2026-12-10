"""The real proposal CLI uses only the pinned local JP section (synthetic)."""

from __future__ import annotations

from decimal import Decimal

import pytest
from tests.helpers.proposal import (
    PREPARED,
    PROPOSAL_ID,
    backend_case,
    write_jp_proposal_listing,
)


@pytest.mark.parametrize("market_status", ["missing_prices", "invalid_listing_row"])
def test_jp_proposal_context_lists_labels_and_prices_independently(
    tmp_path, capsys, caplog, market_status
):
    from baibai_engine.investment_judgment.trade_proposal.inputs import build_proposal_context

    case = backend_case(tmp_path)
    if market_status == "missing_prices":
        case.market.unlink()
    else:
        # Structurally valid CurrentListingMarket JSON, with an unusable company row.
        write_jp_proposal_listing(case.listing_path, product_category=" ")
    context = build_proposal_context(
        proposal_id=PROPOSAL_ID,
        operation_id=case.operation.operation_id,
        db_path=case.app,
        listing_reader=case.listing_reader,
        sqlite_path=case.market,
        now=PREPARED,
    )
    if market_status == "missing_prices":
        (classification,) = context.inputs.security_classification
        assert (classification.ticker, classification.market_segment) == ("1234", "Prime")
        assert context.inputs.quotes == ()
        assert context.next_order_session is None
        assert context.calculations["1234"]["current_quote_projection"] is None
        assert "maximum_common_grid_price_yen" not in context.calculations["1234"]
        assert not case.market.exists()
    else:
        assert context.inputs.security_classification == ()
        assert context.inputs.quotes[0].price_yen == Decimal(1100)
        assert context.calculations["1234"]["maximum_common_grid_price_yen"] is None
        assert "classification unconfirmed" in caplog.text
        assert "current-listings.json" not in caplog.text + capsys.readouterr().err
