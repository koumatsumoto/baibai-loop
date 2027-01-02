import json
import stat
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import uuid4

import pytest
from httpx2 import MockTransport
from tests.jobs.integration import test_us_sec_filing_acquisition as sec
from tests.tools.test_us_research_sec_filing import _local_mirror
from tools.experiments import us_research_report as cli

from baibai_engine.data_collection.providers.sec_edgar import (
    SecEdgarQuery,
    SecEdgarReceipt,
    capture_sec_edgar,
)
from baibai_engine.data_collection.providers.sec_edgar_native import (
    SEC_ORIGINAL_OBJECT_PREFIX,
    SecIntakeCurrent,
    SecIssuerReceipts,
    write_sec_intake_current,
)
from baibai_jobs.integration.us_sec_source import _save_sec_original

_CIK = sec._CIK
_CFO = "NetCashProvidedByUsedInOperatingActivities"
_PPE = "PaymentsToAcquirePropertyPlantAndEquipment"
_PRODUCTIVE_ASSETS = "PaymentsToAcquireProductiveAssets"
_SBC = "ShareBasedCompensation"
_RECEIVED = datetime(2026, 10, 2, tzinfo=UTC)
_CUTOFF = _RECEIVED + timedelta(days=1)


def _fact(amount, *, accession=sec._FY, form="10-K", **overrides):
    return {
        "accn": accession,
        "form": form,
        "start": "2024-01-01",
        "end": "2024-12-31",
        "filed": "2026-02-03",
        "val": amount,
        **overrides,
    }


@pytest.fixture
def mirror(monkeypatch, tmp_path):
    store = sec._Store()
    cfo = [
        _fact(0),
        _fact(0),
        _fact(-2),
        _fact(7, accession=sec._OLDER_FY, filed="2025-02-04"),
        _fact(8, accession=sec._ACC_A, form="10-K/A"),
        _fact(4, start="2024-07-01"),
        _fact(99, form="10-Q"),
        _fact(17, start="2019-01-01", end="2019-12-31"),
        _fact(10, start="2025-01-01", end="2025-12-31"),
    ]
    body = {
        "cik": int(_CIK),
        "facts": {
            "us-gaap": {
                _CFO: {"units": {"USD": cfo}},
                _PPE: {"units": {"EUR": [_fact(3)]}},
                _PRODUCTIVE_ASSETS: {"units": {"USD": [_fact(9)]}},
            }
        },
    }
    receipt = capture_sec_edgar(
        SecEdgarQuery("companyfacts", _CIK),
        transport=MockTransport(lambda request: sec._whole(request, body)),
        contact_email="team@baibai.test",
        attempt_id=uuid4(),
        clock=lambda: _RECEIVED,
    )
    assert isinstance(receipt, SecEdgarReceipt)
    ref = _save_sec_original(store, receipt)
    write_sec_intake_current(
        store,
        SecIntakeCurrent(issuers={_CIK: SecIssuerReceipts(companyfacts=ref)}),
        previous=None,
    )
    args = _local_mirror(store, tmp_path / "mirror", monkeypatch)
    return args, receipt


def _args(output, mirror_args, **changes):
    values = {
        "--cik": _CIK,
        "--period-end-from": "2022-01-01",
        "--period-end-through": "2026-10-02",
        "--cutoff": _CUTOFF.isoformat(),
        "--output": str(output),
        **changes,
    }
    return [
        "sec-companyfacts-history",
        *(arg for pair in values.items() for arg in pair),
        *mirror_args,
        *(
            arg
            for tag in (_CFO, _PPE, _PRODUCTIVE_ASSETS, _SBC)
            for arg in ("--concept", f"us-gaap:{tag}")
        ),
    ]


def test_named_retained_editions_keep_periods_sources_and_conflicting_raw_values(
    mirror, tmp_path, capsys
):
    args, receipt = mirror
    output = tmp_path / "history.json"
    assert cli.main(_args(output, args), now=_CUTOFF) == 0
    history = json.loads(output.read_bytes())
    assert history["source"] == {
        "kind": "retained_companyfacts_current_vintage",
        "issuer_cik": _CIK,
        "source_url": receipt.request.url,
        "received_at": _RECEIVED.isoformat(),
        "receipt_id": receipt.receipt_id,
        "body_sha256": sha256(receipt.body).hexdigest(),
        "checkpoint_sha256": args[-1],
    }
    assert stat.S_IMODE(output.stat().st_mode) == 0o600
    cfo, ppe, productive, sbc = history["concepts"]
    assert cfo["qname"] == f"us-gaap:{_CFO}"
    rows = cfo["rows"]
    assert len(rows) == 5
    conflict = next(
        row for row in rows if row["accession"] == sec._FY and row["period_start"] == "2024-01-01"
    )
    prefix = f"/facts/us-gaap/{_CFO}/units/USD/"
    assert conflict == {
        "period_start": "2024-01-01",
        "period_end": "2024-12-31",
        "duration_kind": "regular_fiscal_year_length",
        "accession": sec._FY,
        "form": "10-K",
        "status": "conflicting_rows",
        "candidates": [
            {
                "amount_usd": "0",
                "filed_on": "2026-02-03",
                "fact_paths": [prefix + "0", prefix + "1"],
            },
            {"amount_usd": "-2", "filed_on": "2026-02-03", "fact_paths": [prefix + "2"]},
        ],
    }
    assert [
        (row["form"], row["candidates"][0]["amount_usd"])
        for row in rows
        if row["status"] == "reported" and row["period_start"] == "2024-01-01"
    ] == [("10-K", "7"), ("10-K/A", "8")]
    assert any(row["duration_kind"] == "other_duration" for row in rows)
    assert any(row["period_end"] == "2025-12-31" for row in rows)
    assert ppe["status"] == sbc["status"] == "unmapped_concept_or_unit"
    assert ppe["rows"] == sbc["rows"] == []
    assert productive["rows"][0]["candidates"][0]["amount_usd"] == "9"
    assert tuple(capsys.readouterr()) == ("", "")
    assert cli.main(_args(output, args), now=_CUTOFF) == 2
    assert json.loads(output.read_bytes()) == history


@pytest.mark.parametrize("failure", ["cutoff", "issuer", "checkpoint", "body", "concept"])
def test_history_never_reads_a_substitute_edition(mirror, tmp_path, capsys, failure):
    args, receipt = mirror
    changes = {}
    output = tmp_path / "history.json"
    if failure == "cutoff":
        changes["--cutoff"] = (_RECEIVED - timedelta(microseconds=1)).isoformat()
    elif failure == "issuer":
        changes["--cik"] = "12345678"
    elif failure == "checkpoint":
        args[-1] = "0" * 64
    elif failure == "body":
        original = tmp_path / "mirror" / (SEC_ORIGINAL_OBJECT_PREFIX + receipt.body_sha256)
        original.write_bytes(b"x" * len(receipt.body))
    command = _args(output, args, **changes)
    if failure == "concept":
        command.extend(("--concept", "us-gaap:OperatingLeaseLiabilityCurrent"))
    assert cli.main(command, now=_CUTOFF) == 2
    assert not output.exists()
    assert tuple(capsys.readouterr()) == ("", "FAIL retained SEC CompanyFacts history\n")
