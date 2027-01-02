"""Read one named literal-ticker history from an already sealed local SIP period."""

from datetime import date, datetime
from hashlib import sha256
from pathlib import Path

from baibai_engine.machine_analysis.observations.prices.alpaca_normalization import (
    AlpacaDailyObservation,
)
from baibai_engine.storage.objects.json import MAX_PRIVATE_OBJECT_BYTES
from baibai_jobs.integration.us_history_calendar import HistoryCalendar
from baibai_jobs.integration.us_history_full import _Manifest, _ShardSeal
from baibai_jobs.integration.us_history_plan import plan_us_sip_history
from baibai_jobs.integration.us_history_scope import (
    _FIRST_CAMPAIGN_ROSTER,
    USHistoryRoster,
    history_period_prefix,
)
from baibai_jobs.integration.us_history_seed import (
    SealedHistoryPeriod,
    verify_sealed_history_period,
)
from baibai_jobs.integration.us_history_store import (
    history_shard_key,
    read_fixed_history_shard,
)


def _local_path(root: Path, key: str) -> Path:
    path = (root / key).resolve()
    if not path.is_relative_to(root):
        raise ValueError("local SIP history object escapes its fixed mirror")
    return path


def _fixed_json(path: Path, digest: str) -> bytes:
    with path.open("rb") as stream:
        body = stream.read(MAX_PRIVATE_OBJECT_BYTES + 1)
    if not 0 < len(body) <= MAX_PRIVATE_OBJECT_BYTES or sha256(body).hexdigest() != digest:
        raise ValueError("local SIP history descriptor does not match its fixed original")
    return body


def _bar(row: AlpacaDailyObservation) -> dict[str, object]:
    return {
        "session": row.trade_date,
        "status": "priced" if row.volume > 0 else "zero_volume",
        "open_usd": row.open,
        "high_usd": row.high,
        "low_usd": row.low,
        "close_usd": row.close,
        "volume_shares": row.volume,
        "trade_count": row.trade_count,
        "sources": [
            {
                "receipt_id": source.receipt_id,
                "received_at": source.received_at,
                "body_sha256": source.body_sha256,
                "json_pointer": source.json_pointer,
                "native_timestamp": source.native_timestamp,
            }
            for source in row.sources
        ],
    }


def read_retained_history(
    mirror: Path,
    *,
    year: int,
    through: date | None,
    manifest_sha256: str,
    venue: str,
    ticker: str,
    instrument_id: str,
    start: date,
    end: date,
    cutoff: datetime,
) -> dict[str, object]:
    """Bind only the requested shards, not a past roster, adjustment vintage or trade."""
    prefix = history_period_prefix(year, through=through)
    if not date(year, 1, 1) <= start <= end <= (through or date(year, 12, 31)):
        raise ValueError("requested dates are outside the single sealed SIP history period")
    root = mirror.resolve()
    manifest_bytes = _fixed_json(_local_path(root, prefix + "manifest.json"), manifest_sha256)
    manifest = _Manifest.model_validate_json(manifest_bytes)
    if (manifest.year, manifest.through) != (year, through):
        raise ValueError("sealed SIP history belongs to another period")
    roster_path = _local_path(root, prefix + "roster.json")
    if not roster_path.exists():
        # Only first-campaign periods may have the shared roster; the fixed manifest
        # digest below is required in either case, not a substitute current listing.
        roster_path = _local_path(root, _FIRST_CAMPAIGN_ROSTER)
    roster = USHistoryRoster.model_validate_json(_fixed_json(roster_path, manifest.roster_sha256))
    if not any(
        (mic, symbol, f"us:alpaca:{asset}") == (venue, ticker, instrument_id)
        for mic, symbol, asset in roster.targets
    ):
        raise ValueError("requested identity differs from the frozen collection roster")
    calendar = HistoryCalendar.model_validate_json(
        _fixed_json(_local_path(root, prefix + "calendar.json"), manifest.calendar_sha256)
    )
    if calendar.roster_sha256 != roster.digest:
        raise ValueError("SIP history calendar differs from the frozen collection roster")
    plan = plan_us_sip_history(
        year=year,
        through=through,
        roster=roster,
        calendars=(window.reading() for window in calendar.windows),
        cutoff=cutoff,
        adjustment="split",
    )
    verify_sealed_history_period(
        SealedHistoryPeriod(plan, calendar.digest, manifest_bytes, manifest_sha256)
    )
    days = tuple(
        session.trading_date for session in plan.sessions if start <= session.trading_date <= end
    )
    selected_days = set(days)
    closes = {session.trading_date: session.close_at for session in plan.sessions}
    rows: dict[date, AlpacaDailyObservation] = {}
    shards: list[dict[str, object]] = []
    for index, (batch, seal) in enumerate(zip(plan.batches, manifest.shards, strict=True)):
        if ticker not in batch.query.symbols or selected_days.isdisjoint(batch.session_dates):
            continue
        key = history_shard_key(year, index, through=through)
        saved = read_fixed_history_shard(
            _local_path(root, key),
            key,
            batch=batch,
            plan_sha256=manifest.plan_sha256,
            expected_sha256=seal.sha256,
            expected_size=seal.size,
            recorded_etag=seal.etag,
            cutoff=cutoff,
            through=through,
            end_close_at=closes[batch.query.end] if through is not None else None,
        )
        if _ShardSeal.from_shard(saved) != seal:
            raise ValueError("local SIP history shard does not match its sealed coverage")
        for row in saved.observations:
            if row.returned_symbol == ticker and row.trade_date in selected_days:
                rows[row.trade_date] = row
        shards.append({"key": key, "sha256": seal.sha256, "bytes": seal.size, "pages": seal.pages})
    priced = sum(row.volume > 0 for row in rows.values())
    return {
        "source": {
            "kind": "retained_sip_split_literal_ticker_history",
            "manifest_sha256": manifest_sha256,
            "roster_sha256": manifest.roster_sha256,
            "calendar_sha256": manifest.calendar_sha256,
            "plan_sha256": manifest.plan_sha256,
            "roster_received_at": roster.received_at,
            "shards": shards,
        },
        "selection": {
            "year": year,
            "history_through": through,
            "start": start,
            "end": end,
            "cutoff": cutoff,
            "venue": venue,
            "ticker": ticker,
            "instrument_id": instrument_id,
            "symbol_asof": "-",
            "adjustment": "split",
            "historical_identity_verified": False,
            "adjustment_as_of": None,
        },
        "coverage": {
            "expected": len(days),
            "priced": priced,
            "zero_volume": len(rows) - priced,
            "missing": len(days) - len(rows),
        },
        "observations": [
            _bar(rows[day]) if day in rows else {"session": day, "status": "missing"}
            for day in days
        ],
    }
