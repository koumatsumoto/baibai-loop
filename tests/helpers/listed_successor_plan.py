"""Synthetic wire observation for discovery; no published company terms."""


def listed_successor_plan(source_ticker="1234"):
    return {
        "source_ticker": source_ticker,
        "participants": [
            {
                "ticker": "1234",
                "legal_name": "株式会社合成甲",
                "successor_shares_per_old_ordinary_share": "1.25",
            },
            {
                "ticker": "2345",
                "legal_name": "株式会社合成乙",
                "successor_shares_per_old_ordinary_share": "1",
            },
        ],
        "source_url": f"https://www2.jpx.co.jp/disc/{source_ticker}0/140120260105123456.pdf",
        "source_sha256": "a" * 64,
        "disclosure_number": "20260105123456",
        "received_at": "2026-01-05T10:00:00+00:00",
        "published_on": "2026-01-05",
        "initial_agreement_on": "2025-12-01",
        "successor_legal_name": "合成持株会社株式会社",
        "planned_effective_date": "2026-07-01",
        "planned_last_trading_date": "2026-06-26",
        "planned_delisting_date": "2026-06-29",
        "planned_listing_date": "2026-07-01",
        "listing_market": "プライム",
        "conditions": ["shareholder_approval", "regulatory_approval"],
    }
