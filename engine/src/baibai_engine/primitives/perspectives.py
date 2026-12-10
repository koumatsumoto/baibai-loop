"""分析観点の識別子。L2の実行モデルや旧提案への依存を持たない。"""

from typing import Literal

PerspectiveModel = Literal[
    "company_financials",
    "company_growth",
    "market_context",
    "external_assessment",
    "technical_analysis",
    "industry_trends",
    "social_trends",
]
