"""正確な保存pairと当初評価を読み、破損版を旧版で隠さない。"""

import sqlite3
from contextlib import closing
from datetime import timedelta

import pytest
from tests.helpers.assessment_v1 import NOW, assessment_id, pair_payload, review_id
from tests.helpers.db_seed import insert_historical_assessment, seed_historical_assessment

from baibai_engine.investment_judgment.stock_assessment.document import AssessmentRef
from baibai_engine.investment_judgment.stock_assessment.store import (
    latest_assessment_id,
    load_reviewed_assessment,
    require_assessment_ref,
)
from baibai_engine.storage.sqlite.application.read import connect_read_only


def _seed_reviewed(app):
    document, review = pair_payload()
    identity = assessment_id()
    seed_historical_assessment(
        app, {"assessment_id": identity, "document": document, "review": review}, NOW
    )
    with closing(connect_read_only(app)) as connection:
        return load_reviewed_assessment(connection, identity)


@pytest.mark.parametrize("part", ["assessment_id", "core_sha256", "review_id"])
def test_owner_resolves_an_exact_id_hash_review_pair(tmp_path, part):
    app = tmp_path / "app"
    pair = _seed_reviewed(app)
    reference = AssessmentRef(
        assessment_id=pair.assessment_id,
        core_sha256=pair.core_sha256,
        review_id=pair.review.review_id,
    )
    reference = reference.model_copy(
        update={
            part: {
                "assessment_id": assessment_id(90),
                "core_sha256": "0" * 64,
                "review_id": review_id(90),
            }[part]
        }
    )
    before = app.read_bytes()
    error = {
        "assessment_id": "unknown assessment",
        "core_sha256": "Assessment reference differs",
        "review_id": "Assessment reference differs",
    }[part]
    with closing(connect_read_only(app)) as connection, pytest.raises(ValueError, match=error):
        require_assessment_ref(connection, reference)
    assert app.read_bytes() == before


def test_invalid_latest_publication_is_not_hidden_by_a_valid_old_pair(tmp_path):
    app = tmp_path / "app"
    pair = _seed_reviewed(app)
    document, review = pair_payload(review_number=90)
    newer_id = assessment_id(90)
    with closing(sqlite3.connect(app)) as connection, connection:
        insert_historical_assessment(
            connection,
            newer_id,
            document,
            review,
            published_at=NOW + timedelta(minutes=1),
            supersedes_id=pair.assessment_id,
        )
        connection.execute("DROP TRIGGER stock_assessment_immutable")
        connection.execute(
            "UPDATE stock_assessment SET payload='{}' WHERE assessment_id=?",
            (newer_id,),
        )
    before = app.read_bytes()
    with closing(connect_read_only(app)) as connection:
        selected = latest_assessment_id(connection, "1234")
        assert selected == newer_id
        with pytest.raises(ValueError, match="要再評価"):
            load_reviewed_assessment(connection, selected)
        old = load_reviewed_assessment(connection, pair.assessment_id)
    assert old == pair
    assert app.read_bytes() == before
