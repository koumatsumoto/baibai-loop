from __future__ import annotations

import copy
import json
import unittest
from datetime import date, timedelta

from tests.helpers.screening_sqlite import make_master_records

from baibai_engine.machine_analysis.observations.jquants_decode import JQuantsProviderError
from baibai_engine.machine_analysis.observations.stocks.master_snapshot import (
    validate_master_snapshot,
)


class MasterSnapshotContractTests(unittest.TestCase):
    def test_native_snapshot_preserves_secondary_classes_and_all_provider_fields(self) -> None:
        asof = date(2026, 5, 29)
        records = make_master_records(asof, secondary_class_count=2)
        records[0].update(CoNameEn="Source name", S17="1", ScaleCat="TOPIX Small", Mrgn="2")
        records.append(dict(records[0], Code="90000", CoName="ETF native record", ProdCat="014"))
        validated = validate_master_snapshot(records, asof)
        self.assertEqual(validated.persisted_count, 2503)
        self.assertEqual(json.loads(validated.rows[0][2]), records[0])
        self.assertEqual(json.loads(validated.rows[-1][2]), records[-1])
        self.assertTrue(validated.rows[-2][1].endswith("1"))
        self.assertEqual(
            {code: json.loads(payload) for _, code, payload in validated.rows},
            {row["Code"]: row for row in records},
        )

    def test_invalid_response_is_not_a_complete_requested_snapshot(self) -> None:
        requested = date(2026, 7, 31)
        base = make_master_records(requested)

        missing = copy.deepcopy(base)
        missing[0].pop("S33Nm")
        missing_date = copy.deepcopy(base)
        missing_date[0].pop("Date")
        unknown = copy.deepcopy(base)
        unknown[0]["Date"] = "unknown"
        mixed = copy.deepcopy(base)
        mixed[0]["Date"] = (requested + timedelta(days=1)).isoformat()
        mismatch = make_master_records(requested + timedelta(days=1))
        holiday_next_business_day = make_master_records(requested + timedelta(days=3))
        invalid_code = copy.deepcopy(base)
        invalid_code[0]["Code"] = "bad-code"
        boolean_code = copy.deepcopy(base)
        boolean_code[0]["Code"] = True
        duplicate = copy.deepcopy(base)
        duplicate[1]["Code"] = duplicate[0]["Code"]
        missing_product = copy.deepcopy(base)
        missing_product[0].pop("ProdCat")

        invalid_cases = {
            "empty": [],
            "missing": missing,
            "missing_date": missing_date,
            "unknown_date": unknown,
            "mixed_date": mixed,
            "requested_mismatch": mismatch,
            "holiday_next_business_day": holiday_next_business_day,
            "invalid_code": invalid_code,
            "boolean_code": boolean_code,
            "duplicate_ticker": duplicate,
            "small_population": make_master_records(requested, count=2499),
            "missing_product_category": missing_product,
        }

        for label, records in invalid_cases.items():
            with self.subTest(label=label), self.assertRaises(JQuantsProviderError):
                validate_master_snapshot(records, requested)
