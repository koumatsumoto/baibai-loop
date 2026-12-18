"""Archived refresh documents keep exactly the historical declared scope."""

import sqlite3
from contextlib import closing
from datetime import datetime

from tests.helpers.assessment_v1 import NOW, assessment_id, pair_payload, update_review_hash
from tests.helpers.db_seed import insert_historical_assessment

from baibai_engine.investment_judgment.stock_assessment.store import load_reviewed_assessment
from baibai_engine.storage.sqlite.application.schema import SCHEMA_SQL

LATER = datetime.fromisoformat("2026-10-14T16:16:00+09:00")


def test_exact_read_preserves_historical_omission():
    with closing(sqlite3.connect(":memory:")) as connection, connection:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.executescript(SCHEMA_SQL)
        document, review = pair_payload()
        insert_historical_assessment(
            connection, assessment_id(), document, review, published_at=NOW
        )
        prior = load_reviewed_assessment(connection, assessment_id())
        draft, new_review = pair_payload(review_number=4)
        draft["conclusion"]["assessed_at"] = "2026-10-14T16:10:00+09:00"
        draft["refresh"] = {
            "prior_assessment_ref": {
                "assessment_id": prior.assessment_id,
                "core_sha256": prior.core_sha256,
                "review_id": prior.review.review_id,
            },
            "checked_at": "2026-10-14T16:08:00+09:00",
            "material_information_check": "合成例: 旧資料と今回の材料を確認した。",
            "changed_sections": [],
            "unchanged_assumptions_reason": "合成例: 元の事業・資金の仮定を維持する。",
            "horizon_reason": "同日起点の同じ期間を確認した。",
            "distribution_reason": "同じ期間内分配を確認した。",
            "corporate_action_reason": "同じ起点一株の仮定で比較する。",
        }
        new_review["reviewed_at"] = "2026-10-14T16:15:00+09:00"
        draft["valuation"]["required_annual_return_pct"] = "5"
        update_review_hash(draft, new_review)
        insert_historical_assessment(
            connection,
            assessment_id(3),
            draft,
            new_review,
            published_at=LATER,
            supersedes_id=prior.assessment_id,
        )
        old_rows = connection.execute(
            "SELECT payload, core_sha256 FROM stock_assessment ORDER BY assessment_id"
        ).fetchall()
        exact = load_reviewed_assessment(connection, assessment_id(3))
        assert exact.document.refresh.changed_sections == ()
        assert exact.document.valuation.required_annual_return_pct == 5
        assert load_reviewed_assessment(connection, prior.assessment_id) == prior
        assert (
            connection.execute(
                "SELECT payload, core_sha256 FROM stock_assessment ORDER BY assessment_id"
            ).fetchall()
            == old_rows
        )
