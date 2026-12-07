"""提案本文を変えず、発行前に読み直した提案入力の事実を比較する。"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from hashlib import sha256
from typing import Any

from baibai_engine.investment_judgment.trade_proposal.contracts import ProposalInputs
from baibai_engine.primitives.json import encode_json


def _fact_value(value: object) -> Any:
    if isinstance(value, Decimal):
        # normalize()は現在のDecimal contextで丸め得るため、文字列だけを整える。
        if value == 0:
            return "0"
        number = format(value, "f")
        return number.rstrip("0").rstrip(".") if "." in number else number
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, dict):
        return {key: _fact_value(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_fact_value(item) for item in value]
    return value


def _input_facts(inputs: ProposalInputs) -> dict[str, Any]:
    # 収集時刻と分類の原本日付は保存するが、同じ分類を再読しただけでは再Reviewしない。
    payload = inputs.model_dump(
        mode="python",
        exclude={"checked_at": True, "security_classification": {"__all__": {"snapshot_date"}}},
    )
    for name, key in (
        ("positions", "ticker"),
        ("active_reservations", "reservation_id"),
        ("quotes", "ticker"),
        ("security_classification", "ticker"),
    ):
        payload[name] = sorted(payload[name], key=lambda row: row[key])
    for name in ("positions", "active_reservations"):
        for row in payload[name]:
            row["common_factors"] = sorted(row["common_factors"])
    payload["prior_buy_execution_references"] = sorted(payload["prior_buy_execution_references"])
    return {name: _fact_value(value) for name, value in payload.items()}


def proposal_inputs_fingerprint(
    inputs: ProposalInputs, *, order_tickers: frozenset[str] | None = None
) -> str:
    """再読時刻を除き、具体条件を確かめる銘柄の分類だけを発行時に比較する。"""
    facts = _input_facts(inputs)
    if order_tickers is not None:
        facts["security_classification"] = [
            row for row in facts["security_classification"] if row["ticker"] in order_tickers
        ]
    return sha256(encode_json(facts).encode()).hexdigest()


def changed_input_fields(saved: ProposalInputs, current: ProposalInputs) -> tuple[str, ...]:
    """同じ事実の正規形で、変化した項目を元のfield順に返す。"""
    before, after = _input_facts(saved), _input_facts(current)
    return tuple(name for name in after if encode_json(before[name]) != encode_json(after[name]))
