"""Observe a conservative industry distinction from one retained SEC Submissions receipt."""

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from baibai_engine.data_collection.providers.sec_edgar import (
    SecEdgarQuery,
    SecEdgarReceipt,
    _payload_state,
    _read_payload,
)

# SEC's SIC code list and its classification of registrants in final rule 33-10835:
# https://www.sec.gov/search-filings/standard-industrial-classification-sic-code-list
# https://www.sec.gov/files/rules/final/2020/33-10835.pdf
# An unlisted code is unknown, not "not financial". Do not infer the industry from
# the SEC review office or a broad range (e.g. 67xx includes REITs and blank checks).
_FINANCIAL = frozenset(
    [
        "6021",
        "6022",
        "6029",
        "6035",
        "6036",
        "6099",
        "6111",
        "6141",
        "6153",
        "6159",
        "6162",
        "6163",
        "6172",
        "6199",
        "6200",
        "6211",
        "6221",
        "6282",
        "6311",
        "6321",
        "6324",
        "6331",
        "6351",
        "6361",
        "6399",
        "6411",
    ]
)
_NON_FINANCIAL = frozenset(
    [
        "1311",
        "2080",
        "2082",
        "2086",
        "2834",
        "2835",
        "2836",
        "2911",
        "3312",
        "3571",
        "3576",
        "3577",
        "3674",
        "3711",
        "3721",
        "3841",
        "4011",  # Railroads, line-haul operating.
        "4210",  # Trucking and courier services (no air).
        "4213",  # Trucking, no local.
        "4512",  # Scheduled air transportation.
        "4813",
        "4911",
        "5311",
        "5411",
        "5734",
        "5812",
        "5961",
        "7011",
        "7370",
        "7371",
        "7372",
        "7373",
        "7374",
        "8062",
    ]
)


@dataclass(frozen=True, slots=True)
class SecIssuerIndustry:
    issuer_cik: str
    sic: str | None
    category: Literal["financial", "non_financial", "unknown"]
    received_at: datetime
    receipt_id: str
    body_sha256: str


def observe_sec_issuer_industry(
    receipt: SecEdgarReceipt, *, expected_cik: str, cutoff: datetime
) -> SecIssuerIndustry | None:
    """Read only the same issuer's observed SIC; never infer its earlier industry."""
    expected = SecEdgarQuery("submissions", expected_cik)
    if cutoff.utcoffset() is None or receipt.received_at.utcoffset() is None:
        raise ValueError("SEC industry clocks require an offset")
    received_at = receipt.received_at.astimezone(UTC)
    if (
        receipt.request != expected
        or receipt.state != "received"
        or receipt.status_code != 200
        or receipt._transfer_failure is not None
        or received_at > cutoff.astimezone(UTC)
    ):
        return None
    payload = _read_payload(receipt.body)
    if payload is None or _payload_state(expected, payload)[0] != "received":
        return None
    native = payload.get("sic")
    sic = (
        native
        if isinstance(native, str)
        and 1 <= len(native) <= 4
        and native.isascii()
        and native.isdecimal()
        and int(native) > 0
        else None
    )
    category: Literal["financial", "non_financial", "unknown"] = "unknown"
    if sic in _FINANCIAL:
        category = "financial"
    elif sic in _NON_FINANCIAL:
        category = "non_financial"
    return SecIssuerIndustry(
        expected.cik, sic, category, received_at, receipt.receipt_id, receipt.body_sha256
    )
