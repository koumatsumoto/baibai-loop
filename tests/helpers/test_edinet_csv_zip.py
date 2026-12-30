"""The synthetic EDINET single-member ZIP has a reproducible source identity."""

import zipfile
from io import BytesIO

from tests.helpers.edinet_csv_zip import csv_archive


def test_csv_archive_identity_depends_on_content_not_wall_clock():
    text = "要素ID\t値\n結果\t100"
    body = csv_archive(text)

    with zipfile.ZipFile(BytesIO(body)) as archive:
        assert archive.infolist()[0].date_time == (2000, 1, 1, 0, 0, 0)
        assert archive.read("facts.csv") == text.encode("utf-16")

    assert body == csv_archive(text)
    assert body != csv_archive(text + "0")
