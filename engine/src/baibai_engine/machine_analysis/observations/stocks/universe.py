"""一覧から選ぶ東証3市場の国内普通株。未掲載の企業はモデル生成側で別途扱う。"""

from .models import SecurityMaster

ELIGIBLE_MARKETS = {"PRIME", "STANDARD", "GROWTH", "プライム", "スタンダード", "グロース"}


def is_tse_target(security: SecurityMaster) -> bool:
    return security.is_common_stock and security.market_segment.upper() in ELIGIBLE_MARKETS
