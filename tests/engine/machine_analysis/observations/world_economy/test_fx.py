from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256

import pytest

from baibai_engine.data_collection.receipts.native_sources.confirmations import confirm_snapshot
from baibai_engine.data_collection.receipts.native_sources.store import initialize_database
from baibai_engine.machine_analysis.observations.world_economy.fx import (
    SOURCE_ID,
    read_fx_frames,
)

AS_OF = date(2027, 1, 2)
KNOWN = datetime(2027, 1, 2, 9, tzinfo=UTC)


def _native(connection, day, values, *, received=KNOWN - timedelta(hours=1)):
    # Synthetic native rows. These are not current exchange rates.
    rows = [{"Date": day.isoformat(), **values}] if values is not None else []
    confirm_snapshot(
        connection, source_id=SOURCE_ID, observed_at=day, fetched_at=received, records=rows
    )


def test_reference_frames_keep_one_native_date_and_missing_crosses(tmp_path):
    with closing(initialize_database(tmp_path / "economic.sqlite")) as db:
        _native(db, date(2021, 11, 30), {"JPY": "100", "INR": "100"})
        _native(db, date(2021, 12, 30), {"JPY": "110", "INR": "100"})
        _native(db, date(2021, 12, 31), {"JPY": "120", "INR": "100"})
        _native(db, date(2023, 12, 29), {"JPY": "130", "INR": "100"})
        _native(db, date(2025, 12, 31), {"JPY": "150", "INR": "100", "IDR": "20000"})
        _native(db, date(2026, 9, 30), {"JPY": "160", "INR": "125", "IDR": "16000"})
        _native(db, date(2026, 12, 29), {"JPY": "190", "INR": "100", "IDR": "25000"})
        _native(db, date(2026, 12, 31), {"JPY": "180", "INR": "100", "IDR": "N/A", "USD": "2"})
        _native(db, date(2027, 1, 1), None)
        _native(
            db,
            date(2027, 1, 2),
            {"JPY": "200", "INR": "110"},
            received=KNOWN + timedelta(seconds=1),
        )
        frames = read_fx_frames(db, as_of=AS_OF, known_at=KNOWN)
        assert [row.observed_at for row in frames] == [
            date(2021, 12, 31),
            date(2023, 12, 29),
            date(2025, 12, 31),
            date(2026, 9, 30),
            date(2026, 12, 31),
        ]
        assert (
            next(row for row in frames[0].quotes if row.currency == "INR").jpy_per_currency == 1.2
        )
        assert (
            next(row for row in frames[1].quotes if row.currency == "INR").jpy_per_currency == 1.3
        )
        latest = frames[-1]
        by_currency = {row.currency: row for row in latest.quotes}
        assert latest.jpy_per_eur == 180
        assert by_currency["EUR"].currency_per_eur == 1
        assert by_currency["EUR"].area_ids == ("DE", "EA", "FR", "IE", "IT", "NL")
        assert by_currency["INR"].jpy_per_currency == 1.8
        assert by_currency["USD"].jpy_per_currency == 90
        assert by_currency["IDR"].jpy_per_currency is None  # Never use Dec 29's IDR.
        assert by_currency["TWD"].currency_per_eur is None
        (payload,) = db.execute(
            "SELECT payload FROM economic_source_records WHERE source_id=? AND observed_at=?",
            (SOURCE_ID, "2026-12-31"),
        ).fetchone()
        assert latest.adopted_payload_sha256 == sha256(payload).hexdigest()
        assert latest.checked_at == latest.received_at == KNOWN - timedelta(hours=1)
        assert read_fx_frames(db, as_of=AS_OF, known_at=KNOWN - timedelta(hours=2)) == ()
        db.execute(
            "UPDATE economic_source_record_confirmations SET content_sha256=? WHERE source_id=? AND observed_at=?",
            ("0" * 64, SOURCE_ID, "2026-12-31"),
        )
        with pytest.raises(ValueError, match="confirmation differs"):
            read_fx_frames(db, as_of=AS_OF, known_at=KNOWN)


def test_missing_yen_is_not_replaced_by_earlier_day(tmp_path):
    with closing(initialize_database(tmp_path / "economic.sqlite")) as db:
        _native(db, date(2026, 12, 29), {"JPY": "180", "INR": "100"})
        _native(db, date(2026, 12, 31), {"JPY": "N/A", "INR": "90"})
        [frame] = read_fx_frames(db, as_of=AS_OF, known_at=KNOWN)
        assert frame.observed_at == date(2026, 12, 31)
        assert frame.jpy_per_eur is None
        assert all(row.jpy_per_currency is None for row in frame.quotes)
