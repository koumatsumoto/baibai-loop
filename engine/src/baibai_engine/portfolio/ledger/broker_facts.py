"""Turn a human-reported broker fact into a validated ledger draft."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Literal

from baibai_engine.portfolio.ledger.events import (
    ExecutionEvent,
    PortfolioLedgerDocument,
    PortfolioLedgerError,
    ReleaseEvent,
    ReservationEvent,
    ReservationSnapshot,
    ledger_event_append_payload,
    replay_events_through,
    reservation_last_valid_day,
    reservation_snapshots,
)
from baibai_engine.primitives.time import JST

type BrokerFactStatus = Literal["open", "filled", "cancelled", "expired"]


class BrokerFactRecordingError(ValueError):
    """Raised when a human report lacks facts needed for a ledger event."""


@dataclass(frozen=True, slots=True)
class BrokerFactRecordingResult:
    document: PortfolioLedgerDocument
    changed: bool
    event_ids: tuple[str, ...]


def record_broker_fact(
    document: PortfolioLedgerDocument,
    *,
    decision_reference: str,
    status: BrokerFactStatus,
    side: Literal["buy", "sell"] = "buy",
    occurred_at: datetime,
    occurred_on: date | None = None,
    ticker: str | None = None,
    quantity: int | None = None,
    price_yen: Decimal | None = None,
    reservation_id: str | None = None,
    order_id: str | None = None,
    execution_id: str | None = None,
    sector: str | None = None,
    common_factors: tuple[str, ...] = (),
    price_guard_yen: Decimal | None = None,
    expires_at: datetime | None = None,
    expiry_label: str | None = None,
    route_label: str | None = None,
    now: datetime | None = None,
) -> BrokerFactRecordingResult:
    """Append only facts explicitly supplied by the human operator.

    The function never reads a broker, guesses an execution, or mutates the
    input document. Deterministic repository identifiers may be generated, but
    broker facts are never inferred. The function returns a fully reconciled
    draft for separate review. A supplied execution_id identifies one reported
    fill across retries, including after its order is fully consumed.
    """

    _validate_decision_reference(decision_reference)
    if execution_id is not None:
        if status != "filled":
            raise BrokerFactRecordingError("execution_id is only valid for a fill")
        _validate_execution_id(execution_id)
    reported_at = _validate_report_time(
        (occurred_on or occurred_at) if status == "expired" else occurred_at, now=now
    )
    if status == "expired" and reservation_id is None:
        raise BrokerFactRecordingError("expired requires reservation_id")

    if ticker is not None and status == "filled":
        existing = find_reported_execution(
            document,
            execution_id=execution_id,
            decision_reference=decision_reference,
            side=side,
            ticker=ticker,
            reservation_id=reservation_id,
            occurred_at=occurred_at,
            occurred_on=occurred_on,
        )
        if existing is not None:
            if not _same_fill_report(
                existing,
                decision_reference=decision_reference,
                occurred_at=occurred_at,
                occurred_on=occurred_on,
                ticker=ticker,
                side=side,
                quantity=quantity,
                price_yen=price_yen,
                reservation_id=reservation_id,
            ):
                raise BrokerFactRecordingError(
                    "conflicting human report for existing fill event; "
                    "another fill needs an execution_id to distinguish it"
                )
            # An unreserved buy owns its classification; a reserved fill inherits the order's.
            if (
                existing.side == "buy"
                and existing.reservation_id is None
                and (
                    (sector is not None and sector != existing.sector)
                    or (common_factors and set(common_factors) != set(existing.common_factors))
                )
            ):
                raise BrokerFactRecordingError(
                    "conflicting human report for existing fill classification"
                )
            return BrokerFactRecordingResult(document=document, changed=False, event_ids=())
        if execution_id is not None:
            _require_distinct_broker_fill(
                document,
                decision_reference=decision_reference,
                occurred_at=occurred_at,
                occurred_on=occurred_on,
                ticker=ticker,
                side=side,
                quantity=quantity,
                price_yen=price_yen,
                reservation_id=reservation_id,
            )
        else:
            _require_distinct_idless_fill(
                document,
                decision_reference=decision_reference,
                side=side,
                ticker=ticker,
                quantity=quantity,
                price_yen=price_yen,
                reservation_id=reservation_id,
                occurred_at=occurred_at,
                occurred_on=occurred_on,
                reported_at=reported_at,
            )
    if status in {"cancelled", "expired"} and reservation_id is not None:
        release_reason: Literal["cancelled", "expired"] = (
            "cancelled" if status == "cancelled" else "expired"
        )
        if _release_already_recorded(
            document,
            reservation_id=reservation_id,
            reason=release_reason,
            decision_reference=decision_reference,
            occurred_at=occurred_at,
            occurred_on=occurred_on,
        ):
            return BrokerFactRecordingResult(document=document, changed=False, event_ids=())

    # A delayed order or fill must not inherit a later position's classification.
    # Its insertion still requires a full replay of subsequent saved facts.
    state = replay_events_through(
        document.events, occurred_at if status in {"open", "filled"} else document.as_of
    )
    # A ticker alone cannot identify which order produced a confirmed fill.
    # The draft builder resolves a reported broker order ID to its reservation.
    reservation = (
        None
        if status == "open" or (status == "filled" and reservation_id is None)
        else _select_reservation(
            reservation_snapshots(state),
            reservation_id=reservation_id,
            ticker=ticker,
            required=status in {"cancelled", "expired"} or reservation_id is not None,
            side=side if status in {"filled"} else None,
        )
    )
    additions: list[dict[str, object]] = []

    if status == "open":
        _require(ticker=ticker, quantity=quantity)
        assert ticker is not None
        if price_guard_yen is None:
            raise BrokerFactRecordingError("open requires price_guard_yen")
        matches = [
            event
            for event in document.events
            if isinstance(event, ReservationEvent)
            and (
                (reservation_id is not None and event.reservation_id == reservation_id)
                or (order_id is not None and event.order_id == order_id)
                or (
                    reservation_id is None
                    and order_id is None
                    and event.decision_reference == decision_reference
                    and event.side == side
                    and event.ticker == ticker
                    and event.occurred_on == occurred_on
                    and (occurred_on is not None or event.occurred_at == occurred_at)
                )
            )
        ]
        if len(matches) > 1:
            raise BrokerFactRecordingError("multiple orders match; provide order_id")
        saved_order = matches[0] if matches else None
        if saved_order is None and reservation_id is None and order_id is None:
            _require_distinct_idless_mixed_precision_order(
                document,
                decision_reference=decision_reference,
                side=side,
                ticker=ticker,
                quantity=quantity,
                price_guard_yen=price_guard_yen,
                occurred_at=occurred_at,
                occurred_on=occurred_on,
                reported_at=reported_at,
            )
        suffix = _event_suffix(
            decision_reference,
            f"sell-{status}" if side == "sell" else status,
            f"{ticker}|{reservation_id}|{order_id}",
            occurred_at,
            occurred_on,
        )
        additions.append(
            {
                "event_id": saved_order.event_id if saved_order else f"human-open-{suffix}",
                "type": "reservation",
                "side": side,
                "occurred_at": occurred_at.isoformat(),
                "reservation_id": reservation_id
                or (saved_order.reservation_id if saved_order else f"reservation-{suffix}"),
                "order_id": order_id
                or (saved_order.order_id if saved_order else f"repository-order-{suffix}"),
                "ticker": ticker,
                **_reported_classification(
                    sector,
                    common_factors,
                    (saved_order.sector, saved_order.common_factors)
                    if saved_order is not None
                    else state.metadata.get(ticker),
                ),
                "decision_reference": decision_reference,
                "quantity": quantity,
                "price_guard_yen": str(price_guard_yen),
                "expires_at": expires_at.isoformat() if expires_at is not None else None,
                "expiry_label": expiry_label,
                "route_label": route_label,
            }
        )
    elif status == "filled":
        _require(ticker=ticker, quantity=quantity)
        assert ticker is not None
        if price_yen is None:
            raise BrokerFactRecordingError("filled requires price_yen")
        if side == "sell" and reservation is None:
            raise BrokerFactRecordingError("sell fill requires an active sell order")
        if reservation is None:
            classification = _reported_classification(
                sector, common_factors, state.metadata.get(ticker)
            )
            resolved_reservation_id = None
        else:
            if ticker != reservation.ticker:
                raise BrokerFactRecordingError("filled ticker does not match reservation")
            if (
                reservation.decision_reference is not None
                and decision_reference != reservation.decision_reference
            ):
                raise BrokerFactRecordingError(
                    "filled decision_reference does not match the active reservation"
                )
            resolved_reservation_id = reservation.reservation_id
            classification = {}
        suffix = (
            _provided_execution_suffix(execution_id)
            if execution_id is not None
            else _fill_suffix(
                decision_reference,
                side,
                ticker,
                occurred_at,
                occurred_on,
                resolved_reservation_id,
            )
        )
        additions.append(
            {
                "event_id": f"human-fill-{suffix}",
                "type": "execution",
                "occurred_at": occurred_at.isoformat(),
                "execution_id": execution_id or f"execution-{suffix}",
                "reservation_id": resolved_reservation_id,
                "ticker": ticker,
                "side": side,
                "quantity": quantity,
                "price_yen": str(price_yen),
                "decision_reference": decision_reference,
                **classification,
            }
        )
    else:
        assert reservation is not None
        additions.append(
            _release_addition(
                reservation,
                decision_reference=decision_reference,
                status=status,
                occurred_at=occurred_at,
                reported_at=reported_at,
                event_identity=f"{reservation.ticker}:{reservation.reservation_id}",
                occurred_on=occurred_on,
            )
        )

    if occurred_on is not None:
        for addition in additions:
            addition["occurred_on"] = occurred_on.isoformat()
    return _patch_document(document, additions=additions, occurred_at=occurred_at)


def record_terminal_broker_facts(
    document: PortfolioLedgerDocument,
    *,
    decision_reference: str,
    status: Literal["cancelled", "expired"],
    occurred_at: datetime,
    reservation_ids: tuple[str, ...],
    now: datetime | None = None,
    occurred_on: date | None = None,
) -> BrokerFactRecordingResult:
    """Append simultaneous terminal broker facts as one reconciled ledger change."""

    _validate_decision_reference(decision_reference)
    reported_at = _validate_report_time(
        (occurred_on or occurred_at) if status == "expired" else occurred_at, now=now
    )
    if len(reservation_ids) < 2:
        raise BrokerFactRecordingError(
            "batch terminal broker fact requires multiple reservation_ids"
        )
    if len(set(reservation_ids)) != len(reservation_ids):
        raise BrokerFactRecordingError("reservation_ids must be unique")

    pending_ids = [
        reservation_id
        for reservation_id in reservation_ids
        if not _release_already_recorded(
            document,
            reservation_id=reservation_id,
            reason=status,
            decision_reference=decision_reference,
            occurred_at=occurred_at,
            occurred_on=occurred_on,
        )
    ]
    if not pending_ids:
        return BrokerFactRecordingResult(document=document, changed=False, event_ids=())

    state = replay_events_through(document.events, document.as_of)
    active = {item.reservation_id: item for item in reservation_snapshots(state)}
    additions: list[dict[str, object]] = []
    for reservation_id in pending_ids:
        reservation = active.get(reservation_id)
        if reservation is None:
            raise BrokerFactRecordingError(f"{status} requires an active reservation")
        additions.append(
            _release_addition(
                reservation,
                decision_reference=decision_reference,
                status=status,
                occurred_at=occurred_at,
                reported_at=reported_at,
                event_identity=f"{reservation.ticker}:{reservation.reservation_id}",
                occurred_on=occurred_on,
            )
        )

    return _patch_document(document, additions=additions, occurred_at=occurred_at)


def _validate_report_time(
    occurrence: date,
    *,
    now: datetime | None,
    instant_field: Literal["occurred_at", "confirmed_at", "approved_at", "as_of"] = "occurred_at",
) -> datetime:
    if isinstance(occurrence, datetime) and occurrence.tzinfo is None:
        raise BrokerFactRecordingError(f"{instant_field} must include a timezone")
    effective_now = now or datetime.now().astimezone()
    if effective_now.tzinfo is None:
        raise BrokerFactRecordingError("now must include a timezone")
    if isinstance(occurrence, datetime):
        if occurrence.astimezone(UTC) > effective_now.astimezone(UTC):
            raise BrokerFactRecordingError(f"{instant_field} must not be in the future")
    elif occurrence > effective_now.astimezone(JST).date():
        raise BrokerFactRecordingError("occurred_on must not be in the future")
    return effective_now


def require_new_reserved_fill_deadlines(
    previous: PortfolioLedgerDocument, replacement: PortfolioLedgerDocument
) -> None:
    """Check new fills against explicitly recorded exclusive order deadlines."""
    retained_ids = {event.event_id for event in previous.events}
    deadlines = {
        event.reservation_id: event.expires_at
        for event in replacement.events
        if isinstance(event, ReservationEvent) and event.expires_at is not None
    }
    for event in replacement.events:
        if (
            not isinstance(event, ExecutionEvent)
            or event.event_id in retained_ids
            or event.reservation_id is None
        ):
            continue
        deadline = deadlines.get(event.reservation_id)
        if deadline is None:
            continue
        # A date-only replay key cannot establish the actual time of a fill.
        too_late = (
            event.occurred_on > reservation_last_valid_day(deadline)
            if event.occurred_on is not None
            else event.occurred_at.astimezone(UTC) >= deadline.astimezone(UTC)
        )
        if too_late:
            raise BrokerFactRecordingError(
                "reported execution conflicts with saved order deadline; "
                f"verify order and occurrence: {event.reservation_id}"
            )


def _release_already_recorded(
    document: PortfolioLedgerDocument,
    *,
    reservation_id: str,
    reason: Literal["cancelled", "expired"],
    decision_reference: str,
    occurred_at: datetime,
    occurred_on: date | None = None,
) -> bool:
    releases = [
        event
        for event in document.events
        if isinstance(event, ReleaseEvent) and event.reservation_id == reservation_id
    ]
    if not releases:
        return False
    if len(releases) != 1 or not _same_release_report(
        releases[0],
        reason=reason,
        decision_reference=decision_reference,
        occurred_at=occurred_at,
        occurred_on=occurred_on,
    ):
        raise BrokerFactRecordingError("conflicting human report for released reservation")
    return True


def _require_date_only_expiry_reached(
    *,
    reservation_id: str,
    expires_at: datetime | None,
    occurred_on: date | None,
    reported_at: datetime,
) -> None:
    # The day can match even before a known actual deadline on that day.
    if (
        occurred_on is not None
        and expires_at is not None
        and reported_at.astimezone(UTC) < expires_at.astimezone(UTC)
    ):
        raise BrokerFactRecordingError(
            f"date-only expired report predates expires_at: {reservation_id}"
        )


def _release_addition(
    reservation: ReservationSnapshot,
    *,
    decision_reference: str,
    status: Literal["cancelled", "expired"],
    occurred_at: datetime,
    reported_at: datetime,
    occurred_on: date | None = None,
    event_identity: str,
) -> dict[str, object]:
    if (
        reservation.decision_reference is not None
        and decision_reference != reservation.decision_reference
    ):
        raise BrokerFactRecordingError(
            f"{status} decision_reference does not match the active reservation"
        )
    if status == "expired":
        _require_date_only_expiry_reached(
            reservation_id=reservation.reservation_id,
            expires_at=reservation.expires_at,
            occurred_on=occurred_on,
            reported_at=reported_at,
        )
    suffix = _event_suffix(decision_reference, status, event_identity, occurred_at, occurred_on)
    prefix = "human-cancel" if status == "cancelled" else "human-expire"
    return {
        "event_id": f"{prefix}-{suffix}",
        "type": "release",
        "occurred_at": occurred_at.isoformat(),
        "reservation_id": reservation.reservation_id,
        "reason": status,
        "decision_reference": decision_reference,
        **({"occurred_on": occurred_on.isoformat()} if occurred_on is not None else {}),
    }


def _patch_document(
    document: PortfolioLedgerDocument,
    *,
    additions: list[dict[str, object]],
    occurred_at: datetime,
) -> BrokerFactRecordingResult:
    existing_by_id = {event.event_id: event for event in document.events}
    pending: list[dict[str, object]] = []
    for addition in additions:
        event_id = str(addition["event_id"])
        existing = existing_by_id.get(event_id)
        if existing is None:
            pending.append(addition)
            continue
        candidate = type(existing).model_validate(addition)
        if candidate.occurred_on is not None and candidate.occurred_on == existing.occurred_on:
            candidate = candidate.model_copy(update={"occurred_at": existing.occurred_at})
        if existing != candidate:
            raise BrokerFactRecordingError(f"conflicting human report for event {event_id}")
    if not pending:
        return BrokerFactRecordingResult(document=document, changed=False, event_ids=())
    raw = ledger_event_append_payload(document, pending, occurred_at=occurred_at)
    try:
        patched = PortfolioLedgerDocument.model_validate(raw)
        require_new_reserved_fill_deadlines(document, patched)
        replay_events_through(patched.events, patched.as_of)
    except (PortfolioLedgerError, ValueError) as error:
        raise BrokerFactRecordingError(
            f"reported broker fact does not reconcile: {error}"
        ) from error
    return BrokerFactRecordingResult(
        document=patched,
        changed=True,
        event_ids=tuple(str(item["event_id"]) for item in pending),
    )


def _select_reservation(
    reservations: tuple[ReservationSnapshot, ...],
    *,
    reservation_id: str | None,
    ticker: str | None,
    required: bool,
    side: Literal["buy", "sell"] | None = None,
) -> ReservationSnapshot | None:
    matches = [
        item
        for item in reservations
        if (reservation_id is None or item.reservation_id == reservation_id)
        and (ticker is None or item.ticker == ticker)
        and (side is None or item.side == side)
    ]
    if len(matches) > 1:
        raise BrokerFactRecordingError("multiple active reservations match; provide reservation_id")
    if not matches:
        if required:
            raise BrokerFactRecordingError("no active reservation matches the human report")
        return None
    return matches[0]


def _reported_classification(
    sector: str | None,
    common_factors: tuple[str, ...],
    known: tuple[str, tuple[str, ...]] | None,
) -> dict[str, object]:
    if known is not None:
        sector = sector if sector is not None else known[0]
        common_factors = common_factors or known[1]
    _require(sector=sector)
    return {"sector": sector, "common_factors": sorted(common_factors)}


def _require(**values: object) -> None:
    missing = [name for name, value in values.items() if value is None]
    if missing:
        raise BrokerFactRecordingError(
            "missing required human report fields: " + ", ".join(missing)
        )


def _event_suffix(
    decision_reference: str,
    status: str,
    ticker: str,
    occurred_at: datetime,
    occurred_on: date | None = None,
) -> str:
    occurrence = f"date:{occurred_on.isoformat()}" if occurred_on else occurred_at.isoformat()
    raw = f"{decision_reference}|{status}|{ticker}|{occurrence}"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def _fill_suffix(
    decision_reference: str,
    side: Literal["buy", "sell"],
    ticker: str,
    occurred_at: datetime,
    occurred_on: date | None,
    reservation_id: str | None,
) -> str:
    if occurred_on is None:
        return _event_suffix(
            decision_reference,
            "sell-filled" if side == "sell" else "filled",
            f"{ticker}:{reservation_id}" if reservation_id is not None else ticker,
            occurred_at,
        )
    raw = f"{decision_reference}|{side}|{ticker}|date:{occurred_on.isoformat()}|{reservation_id}"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def _fill_reservations_may_match(
    side: Literal["buy", "sell"], saved: str | None, reported: str | None
) -> bool:
    """A missing sale reservation does not identify a distinct fill."""
    return saved == reported or (side == "sell" and (saved is None or reported is None))


def _require_distinct_broker_fill(
    document: PortfolioLedgerDocument,
    *,
    decision_reference: str | None,
    occurred_at: datetime | None,
    occurred_on: date | None,
    ticker: str,
    side: Literal["buy", "sell"],
    quantity: int | None,
    price_yen: Decimal | None,
    reservation_id: str | None,
) -> None:
    """A previously ID-less fill makes an unseen broker ID ambiguous if the facts overlap.

    Without a reference, the caller is deciding whether to mint one for a direct buy.
    That new reference is not evidence of a separate unreserved manual fill.
    """
    occurrence = occurred_on or occurred_at
    if occurrence is None:
        return

    for event in document.events:
        if (
            not isinstance(event, ExecutionEvent)
            or event.ticker != ticker
            or event.side != side
            or not _fill_reservations_may_match(side, event.reservation_id, reservation_id)
            or event.quantity != quantity
            or event.price_yen != price_yen
            or event.decision_reference is None
        ):
            continue
        reference = event.decision_reference
        if event.reservation_id == reservation_id:
            if decision_reference is not None:
                if reference != decision_reference:
                    continue
            elif not (
                side == "buy" and reservation_id is None and reference.startswith("manual-fact-")
            ):
                continue
        # One missing sale reservation makes the original reference uncertain too.

        if not event.overlaps_reported_occurrence(occurrence):
            continue
        suffix = _fill_suffix(
            reference, side, ticker, event.occurred_at, event.occurred_on, event.reservation_id
        )
        # A stable broker ID can have the same spelling as the fallback. Match both stored IDs.
        if (event.event_id, event.execution_id) == (f"human-fill-{suffix}", f"execution-{suffix}"):
            raise BrokerFactRecordingError(
                "cannot distinguish new execution_id from a matching fill previously reported "
                "without a broker ID; verify the broker record and retry with the original identity"
            )


def _require_distinct_idless_mixed_precision_order(
    document: PortfolioLedgerDocument,
    *,
    decision_reference: str,
    side: Literal["buy", "sell"],
    ticker: str,
    quantity: int | None,
    price_guard_yen: Decimal,
    occurred_at: datetime,
    occurred_on: date | None,
    reported_at: datetime,
) -> None:
    """Different clock precision alone does not identify another matching order."""
    day = occurred_on or occurred_at.astimezone(JST).date()
    for event in document.events:
        if (
            isinstance(event, ReservationEvent)
            and event.side == side
            and event.ticker == ticker
            and event.decision_reference == decision_reference
            and event.quantity == quantity
            and event.price_guard_yen == price_guard_yen
            and (event.occurred_on is None) != (occurred_on is None)
            and (event.occurred_on or event.occurred_at.astimezone(JST).date()) == day
            and (
                event.occurred_on is not None
                or event.occurred_at.astimezone(UTC) <= reported_at.astimezone(UTC)
            )
        ):
            raise BrokerFactRecordingError(
                "ambiguous date-only and timed order without order_id or reservation_id; "
                "retry with the original reported occurrence or identify a separate order"
            )


def _require_distinct_idless_fill(
    document: PortfolioLedgerDocument,
    *,
    decision_reference: str | None,
    side: Literal["buy", "sell"],
    ticker: str,
    quantity: int | None,
    price_yen: Decimal | None,
    reservation_id: str | None,
    occurred_at: datetime,
    occurred_on: date | None,
    reported_at: datetime,
) -> None:
    """A changed clock precision or unbound sell reference is not evidence of a separate fill."""
    for event in document.events:
        if (
            isinstance(event, ExecutionEvent)
            and event.side == side
            and event.ticker == ticker
            and _fill_reservations_may_match(side, event.reservation_id, reservation_id)
            and event.quantity == quantity
            and event.price_yen == price_yen
            and event.overlaps_reported_occurrence(occurred_on or occurred_at)
            # A date-only report made before a known later fill cannot be
            # that later fill. Its replay key may still follow that record.
            and (
                event.occurred_on is not None
                or event.occurred_at.astimezone(UTC) <= reported_at.astimezone(UTC)
            )
        ):
            if event.reservation_id != reservation_id:
                raise BrokerFactRecordingError(
                    "matching sale with missing reservation identity; "
                    "use the original report or verify a separate broker fill"
                )
            if event.decision_reference != decision_reference:
                if side == "sell" and reservation_id is None:
                    raise BrokerFactRecordingError(
                        "matching unreserved sale with a different decision reference; "
                        "use the original report or verify a separate broker fill"
                    )
                continue
            if (event.occurred_on is None) != (occurred_on is None):
                raise BrokerFactRecordingError(
                    "ambiguous date-only and timed fill without execution_id; "
                    "retry with the original reported occurrence or verify a separate broker fill"
                )


def _validate_execution_id(value: str) -> None:
    if not value.strip() or value != value.strip():
        raise BrokerFactRecordingError("execution_id must be non-empty without surrounding space")


def _provided_execution_suffix(execution_id: str) -> str:
    return hashlib.sha256(f"reported-execution:{execution_id}".encode()).hexdigest()[:16]


def _validate_decision_reference(value: str) -> None:
    if not value.strip():
        raise BrokerFactRecordingError("decision_reference must be non-empty")


def find_reported_execution(
    document: PortfolioLedgerDocument,
    *,
    execution_id: str | None,
    decision_reference: str | None,
    side: Literal["buy", "sell"],
    ticker: str,
    reservation_id: str | None,
    occurred_at: datetime,
    occurred_on: date | None,
) -> ExecutionEvent | None:
    """Find a reported fill without treating a timezone spelling as its identity.

    An explicit execution ID distinguishes separate fills. Without one, a
    matching reference, order, ticker, side and occurrence must be unambiguous;
    callers then compare all supplied economic facts before accepting a retry.
    Generated event IDs remain opaque and existing records are never rewritten.
    """
    matches = [
        event
        for event in document.events
        if isinstance(event, ExecutionEvent)
        and (
            event.execution_id == execution_id
            if execution_id is not None
            else (
                event.decision_reference == decision_reference
                and event.side == side
                and event.ticker == ticker
                and (reservation_id is None or event.reservation_id == reservation_id)
                and event.occurred_on == occurred_on
                and (occurred_on is not None or event.occurred_at == occurred_at)
            )
        )
    ]
    if len(matches) > 1:
        raise BrokerFactRecordingError("multiple fills match; provide execution_id")
    return matches[0] if matches else None


def _same_fill_report(
    event: ExecutionEvent,
    *,
    decision_reference: str,
    occurred_at: datetime,
    occurred_on: date | None,
    ticker: str,
    side: Literal["buy", "sell"],
    quantity: int | None,
    price_yen: Decimal | None,
    reservation_id: str | None,
) -> bool:
    return (
        event.decision_reference == decision_reference
        and (occurred_on is not None or event.occurred_at == occurred_at)
        and event.occurred_on == occurred_on
        and event.ticker == ticker
        and event.side == side
        and event.quantity == quantity
        and event.price_yen == price_yen
        and (reservation_id is None or event.reservation_id == reservation_id)
    )


def _same_release_report(
    event: ReleaseEvent,
    *,
    reason: Literal["cancelled", "expired"],
    decision_reference: str,
    occurred_at: datetime,
    occurred_on: date | None = None,
) -> bool:
    return (
        event.reason == reason
        and event.decision_reference == decision_reference
        and event.occurred_on == occurred_on
        and (occurred_on is not None or event.occurred_at == occurred_at)
    )
