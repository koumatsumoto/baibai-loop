"""保存済み運用成績だけを表示する。"""

import sqlite3
from pathlib import Path

from baibai_engine.portfolio.performance.store import PortfolioOutcomeStore
from baibai_web.readmodel.models import OutcomesView, PortfolioOutcomeView


def build_outcomes(db_path: Path) -> OutcomesView:
    try:
        saved = PortfolioOutcomeStore(db_path).list()
        if saved is None:
            return OutcomesView(error="保存済み運用成績のstoreがありません。", outcomes=[])
        outcomes = [PortfolioOutcomeView.model_validate(value) for value in saved]
    except (OSError, ValueError, TypeError, RuntimeError, sqlite3.Error):
        # A broken outcome must not block independent ledger/proposal publication.
        # Do not expose stored payloads or reader diagnostics to the browser.
        return OutcomesView(error="保存済み運用成績を読み取れません。", outcomes=[])
    return OutcomesView(error=None, outcomes=outcomes)
