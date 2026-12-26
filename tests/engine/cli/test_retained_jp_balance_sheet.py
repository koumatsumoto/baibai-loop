"""Read one exact local retained PDF without acquiring, staging or writing source rows."""

import hashlib
import json
from contextlib import closing
from datetime import timedelta
from types import SimpleNamespace

import pypdf
import pytest
from tests.helpers.quarterly_balance_pdf import (
    AS_OF,
    CUTOFF,
    RESOURCE,
    STAMP,
    URL,
    quarterly_balance_pages,
)

from baibai_engine.cli.app import main
from baibai_engine.data_collection.providers.jpx.models import JPXResponse
from baibai_engine.data_collection.providers.jpx.receipt_store import open_receipts
from baibai_engine.data_collection.providers.jpx.receipts import (
    complete_bundle,
    create_bundle,
    retain_bundle_response,
)

_BODY = b"%PDF-synthetic"
_OTHER = ("pdf:20260810512346", "https://www2.jpx.co.jp/disc/12340/140120260810512346.pdf")


def _inputs(tmp_path, *, collection="financial_statements", resource=RESOURCE, completed=True):
    path = tmp_path / "receipts.sqlite"
    with closing(open_receipts(path)) as db:
        bundle = create_bundle(db, collection, AS_OF, STAMP, ((resource, URL), _OTHER))
        retain_bundle_response(
            db, bundle, resource, JPXResponse(URL, STAMP, "application/pdf", _BODY)
        )
        retain_bundle_response(
            db,
            bundle,
            _OTHER[0],
            JPXResponse(_OTHER[1], CUTOFF, "application/pdf", _BODY),
        )
        if completed:
            complete_bundle(db, bundle)
    args = [
        "opportunity",
        "retained-jp-balance-sheet",
        "--receipts-path",
        str(path),
        "--bundle-id",
        bundle,
        "--resource-name",
        resource,
        "--source-sha256",
        hashlib.sha256(_BODY).hexdigest(),
        "--as-of",
        AS_OF.isoformat(),
        "--known-at",
        CUTOFF.isoformat(),
    ]
    return path, bundle, args


def test_retained_quarterly_balance_reads_exact_bound_resource(tmp_path, monkeypatch, capsys):
    path, bundle, args = _inputs(tmp_path)
    before = path.read_bytes()

    def pdf(stream):
        assert stream.read() == _BODY
        return SimpleNamespace(
            pages=[
                SimpleNamespace(extract_text=lambda text=text: text)
                for text in quarterly_balance_pages()
            ]
        )

    monkeypatch.setattr(pypdf, "PdfReader", pdf)
    assert main(args) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["bundle_id"] == bundle
    assert result["resource_name"] == RESOURCE
    assert result["source_url"] == URL
    assert result["source_sha256"] == hashlib.sha256(_BODY).hexdigest()
    assert result["statement_basis"] == "consolidated"
    assert result["reason"] is None
    assert result["current_debt_components_display_sum"] == 203
    assert result["debt_coverage"] == "display_lower_bound_only_not_total"
    assert path.read_bytes() == before
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("wrong-collection", "financial statements bundle"),
        ("incomplete", "bundle is incomplete"),
        ("late-other", "bundle completed after the research cutoff"),
        ("wrong-sha", "pinned source digest"),
        ("missing-resource", "actual financial PDF resource"),
        ("forecast-resource", "actual financial PDF resource"),
        ("naive-clock", "nonfuture instant"),
        ("future-clock", "nonfuture instant"),
    ],
)
def test_retained_quarterly_balance_rejects_unbound_source(
    case, reason, tmp_path, monkeypatch, capsys
):
    options = {}
    if case == "wrong-collection":
        options["collection"] = "capital_actions"
    elif case == "incomplete":
        options["completed"] = False
    elif case == "forecast-resource":
        options["resource"] = RESOURCE.replace("pdf:", "forecast:")
    path, _, args = _inputs(tmp_path, **options)
    before = path.read_bytes()
    changes = {
        "late-other": ("--known-at", (STAMP + timedelta(seconds=1)).isoformat()),
        "wrong-sha": ("--source-sha256", "a" * 64),
        "missing-resource": ("--resource-name", "pdf:missing"),
        "naive-clock": ("--known-at", CUTOFF.replace(tzinfo=None).isoformat()),
        "future-clock": ("--known-at", "9999-01-01T00:00:00Z"),
    }
    if case in changes:
        flag, value = changes[case]
        args[args.index(flag) + 1] = value

    def unexpected(*_args):
        pytest.fail("unbound source reached the parser")

    monkeypatch.setattr(pypdf, "PdfReader", unexpected)
    assert main(args) == 1
    result = capsys.readouterr()
    assert reason in result.err
    assert result.out == ""
    assert path.read_bytes() == before
