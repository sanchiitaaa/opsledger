"""Transactional refund workflow, idempotency enforcement, and startup reconciliation."""

from __future__ import annotations

import sqlite3
import threading
import time
from collections.abc import Callable
from datetime import date, datetime, timedelta
from uuid import uuid4

from backend.config import (
    GATEWAY_MAX_ATTEMPTS,
    GATEWAY_RETRY_BACKOFFS,
    OPERATION_TTL_MINUTES,
    now_ist,
    now_ist_iso,
)
from backend.db import Database
from backend.eligibility_engine import OrderNotFoundError, evaluate_eligibility_with_conn
from backend.gateway import (
    GatewayConflictError,
    GatewayTransientError,
    PaymentGateway,
    ShipmentNotFoundError,
)
from backend.models import (
    ApiError,
    ApproveRefundResponse,
    Citation,
    PendingApproval,
    ProposeRefundOutput,
    Refund,
    TraceEvent,
)
from backend.seed import seed_database


class ServiceError(Exception):
    """Domain error mapped directly to a structured HTTP error envelope."""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


def _row_to_refund(row: sqlite3.Row) -> Refund:
    return Refund(
        id=row["id"],
        order_id=row["order_id"],
        operation_id=row["operation_id"],
        idempotency_key=row["idempotency_key"],
        amount_paise=int(row["amount_paise"]),
        restocking_fee_paise=int(row["restocking_fee_paise"]),
        status=row["status"],
        created_at=row["created_at"],
    )


def _fetch_refund_by_key(conn: sqlite3.Connection, key: str) -> Refund | None:
    row = conn.execute(
        """
        SELECT id, order_id, operation_id, idempotency_key,
               amount_paise, restocking_fee_paise, status, created_at
        FROM refunds
        WHERE idempotency_key = ?
        """,
        (key,),
    ).fetchone()
    return _row_to_refund(row) if row is not None else None


def _ensure_session(conn: sqlite3.Connection, session_id: str, now_iso: str) -> None:
    conn.execute(
        """
        INSERT INTO sessions (id, state_json, updated_at)
        VALUES (?, '{}', ?)
        ON CONFLICT(id) DO UPDATE SET updated_at = excluded.updated_at
        """,
        (session_id, now_iso),
    )


def _parse_iso_dt(value: str) -> datetime:
    return datetime.fromisoformat(value)


class RefundService:
    """Coordinates proposal, approval, idempotent execution, reconciliation, and reset."""

    def __init__(
        self,
        db: Database,
        gateway: PaymentGateway | None = None,
        *,
        ledger_date_override: date | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self._db = db
        self._gateway = gateway or PaymentGateway(db)
        self._ledger_date_override = ledger_date_override
        self._sleep = sleep_fn
        self._reset_lock = threading.Lock()
        self._active_lock = threading.Lock()
        self._active_executions = 0

    def propose_refund(self, order_id: str, session_id: str) -> ProposeRefundOutput:
        """Evaluate eligibility and, only if eligible, stage an AwaitingApproval operation."""
        now_dt = now_ist()
        now_iso = now_dt.isoformat()
        expires_at = (now_dt + timedelta(minutes=OPERATION_TTL_MINUTES)).isoformat()

        with self._db.transaction(immediate=True) as conn:
            ledger_date = self._db.get_ledger_date(conn)
            try:
                eligibility = evaluate_eligibility_with_conn(conn, order_id, ledger_date)
            except OrderNotFoundError as exc:
                raise ServiceError(404, "ORDER_NOT_FOUND", str(exc)) from exc

            if eligibility.decision != "eligible" or eligibility.kind is None:
                return ProposeRefundOutput(eligibility=eligibility, pending_approval=None)

            _ensure_session(conn, session_id, now_iso)

            # Cancel any earlier awaiting approval operation in the same session.
            conn.execute(
                """
                UPDATE refund_operations
                SET state = 'Cancelled', updated_at = ?
                WHERE session_id = ? AND state = 'AwaitingApproval'
                """,
                (now_iso, session_id),
            )

            action_id = f"act-{uuid4().hex[:12]}"
            idempotency_key = f"idem-{uuid4().hex}"
            conn.execute(
                """
                INSERT INTO refund_operations (
                    id, session_id, order_id, kind, idempotency_key,
                    amount_paise, fee_paise, state, attempts, last_error,
                    created_at, updated_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'AwaitingApproval', 0, NULL, ?, ?, ?)
                """,
                (
                    action_id,
                    session_id,
                    order_id,
                    eligibility.kind,
                    idempotency_key,
                    eligibility.refundable_amount_paise,
                    eligibility.restocking_fee_paise,
                    now_iso,
                    now_iso,
                    expires_at,
                ),
            )

        pending = PendingApproval(
            action_id=action_id,
            idempotency_key=idempotency_key,
            order_id=order_id,
            kind=eligibility.kind,
            original_amount_paise=eligibility.original_amount_paise,
            restocking_fee_paise=eligibility.restocking_fee_paise,
            refundable_amount_paise=eligibility.refundable_amount_paise,
            refund_destination=eligibility.refund_destination,
            expires_at=expires_at,
        )
        return ProposeRefundOutput(eligibility=eligibility, pending_approval=pending)

    def cancel_action(self, session_id: str, action_id: str) -> None:
        """Cancel a pending AwaitingApproval operation owned by session_id."""
        now_iso = now_ist_iso()
        with self._db.transaction(immediate=True) as conn:
            row = conn.execute(
                "SELECT id, session_id, state FROM refund_operations WHERE id = ?",
                (action_id,),
            ).fetchone()
            if row is None:
                raise ServiceError(404, "ACTION_NOT_FOUND", f"Action '{action_id}' not found.")
            if row["session_id"] != session_id:
                raise ServiceError(
                    409,
                    "SESSION_MISMATCH",
                    "Action does not belong to the provided session.",
                )
            if row["state"] == "Cancelled":
                return
            if row["state"] != "AwaitingApproval":
                raise ServiceError(
                    409,
                    "INVALID_STATE",
                    f"Action in state '{row['state']}' cannot be cancelled.",
                )
            conn.execute(
                """
                UPDATE refund_operations
                SET state = 'Cancelled', updated_at = ?
                WHERE id = ? AND state = 'AwaitingApproval'
                """,
                (now_iso, action_id),
            )

    def cancel_pending_for_session(self, session_id: str) -> int:
        """Cancel any AwaitingApproval operation belonging to session_id."""
        now_iso = now_ist_iso()
        with self._db.transaction(immediate=True) as conn:
            cursor = conn.execute(
                """
                UPDATE refund_operations
                SET state = 'Cancelled', updated_at = ?
                WHERE session_id = ? AND state = 'AwaitingApproval'
                """,
                (now_iso, session_id),
            )
            return cursor.rowcount

    def get_pending_for_session(self, session_id: str) -> PendingApproval | None:
        """Return the active AwaitingApproval operation for session_id, if any."""
        with self._db.connection() as conn:
            row = conn.execute(
                """
                SELECT ro.id, ro.idempotency_key, ro.order_id, ro.kind,
                       ro.amount_paise, ro.fee_paise, ro.expires_at, o.payment_method
                FROM refund_operations ro
                JOIN orders o ON o.id = ro.order_id
                WHERE ro.session_id = ? AND ro.state = 'AwaitingApproval'
                ORDER BY ro.created_at DESC
                LIMIT 1
                """,
                (session_id,),
            ).fetchone()
        if row is None:
            return None
        amount = int(row["amount_paise"])
        fee = int(row["fee_paise"])
        dest = (
            "original_payment_source"
            if row["payment_method"] == "Prepaid"
            else "upi_or_store_credit"
        )
        return PendingApproval(
            action_id=row["id"],
            idempotency_key=row["idempotency_key"],
            order_id=row["order_id"],
            kind=row["kind"],
            original_amount_paise=amount + fee,
            restocking_fee_paise=fee,
            refundable_amount_paise=amount,
            refund_destination=dest,
            expires_at=row["expires_at"],
        )

    def create_escalation(
        self,
        *,
        session_id: str,
        order_id: str | None,
        reason: str,
        detail: str,
    ) -> str:
        """Record an escalation row and return its generated ID."""
        now_iso = now_ist_iso()
        esc_id = f"ESC-{uuid4().hex[:10].upper()}"
        with self._db.transaction(immediate=True) as conn:
            _ensure_session(conn, session_id, now_iso)
            conn.execute(
                """
                INSERT INTO escalations (id, session_id, order_id, reason, detail, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (esc_id, session_id, order_id, reason, detail, now_iso),
            )
        return esc_id

    def execute_approved_refund(
        self,
        session_id: str,
        action_id: str,
        idempotency_key: str,
        *,
        chaos_mode: bool = False,
    ) -> ApproveRefundResponse:
        """Atomically claim, re-verify, and execute an approved refund operation."""
        trace: list[TraceEvent] = []
        now_dt = now_ist()
        now_iso = now_dt.isoformat()

        replay_response: ApproveRefundResponse | None = None
        post_commit_error: ServiceError | None = None
        claimed_order_id = ""
        claimed_kind = ""
        claimed_amount = 0
        claimed_fee = 0
        applied_citations: list[Citation] = []

        # Phase 1: atomic claim & validation inside a short BEGIN IMMEDIATE transaction.
        claim_start = time.perf_counter()
        with self._db.transaction(immediate=True) as conn:
            # Check key collisions against any other action or session first.
            key_row = conn.execute(
                "SELECT id, session_id FROM refund_operations WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            if key_row is not None and (
                key_row["id"] != action_id or key_row["session_id"] != session_id
            ):
                raise ServiceError(
                    409,
                    "IDEMPOTENCY_KEY_CONFLICT",
                    "Idempotency key is already bound to a different action or session.",
                )

            op = conn.execute(
                """
                SELECT id, session_id, order_id, kind, idempotency_key,
                       amount_paise, fee_paise, state, attempts, last_error, expires_at
                FROM refund_operations
                WHERE id = ?
                """,
                (action_id,),
            ).fetchone()
            if op is None:
                raise ServiceError(404, "ACTION_NOT_FOUND", f"Action '{action_id}' not found.")
            if op["session_id"] != session_id:
                raise ServiceError(
                    409,
                    "SESSION_MISMATCH",
                    "Action does not belong to the provided session.",
                )
            if op["idempotency_key"] != idempotency_key:
                raise ServiceError(
                    409,
                    "IDEMPOTENCY_KEY_CONFLICT",
                    "Provided idempotency key does not match this action.",
                )

            state = op["state"]
            if state == "Completed":
                refund = _fetch_refund_by_key(conn, idempotency_key)
                replay_response = ApproveRefundResponse(
                    status="completed",
                    message=f"Refund for {op['order_id']} already completed (idempotent replay).",
                    refund=refund,
                    idempotent_replay=True,
                )
            elif state == "Escalated":
                refund = _fetch_refund_by_key(conn, idempotency_key)
                replay_response = ApproveRefundResponse(
                    status="escalated",
                    message=op["last_error"] or "Refund operation is escalated for manual review.",
                    refund=refund,
                    idempotent_replay=True,
                )
            elif state == "Failed":
                replay_response = ApproveRefundResponse(
                    status="failed",
                    message=op["last_error"] or "Refund operation previously failed.",
                    refund=None,
                    idempotent_replay=True,
                )
            elif state in ("Executing", "ShipmentCancelled"):
                raise ServiceError(
                    409,
                    "IN_PROGRESS",
                    "Refund operation is already executing.",
                )
            elif state == "Cancelled":
                raise ServiceError(409, "ACTION_CANCELLED", "Action has been cancelled.")
            elif state == "Expired":
                raise ServiceError(409, "ACTION_EXPIRED", "Action approval window has expired.")
            else:
                # state == 'AwaitingApproval'
                expires_dt = _parse_iso_dt(op["expires_at"])
                if now_dt >= expires_dt:
                    conn.execute(
                        """
                        UPDATE refund_operations
                        SET state = 'Expired', updated_at = ?
                        WHERE id = ? AND state = 'AwaitingApproval'
                        """,
                        (now_iso, action_id),
                    )
                    post_commit_error = ServiceError(
                        409,
                        "ACTION_EXPIRED",
                        "Action approval window has expired.",
                    )
                else:
                    ledger_date = self._db.get_ledger_date(conn)
                    eligibility = evaluate_eligibility_with_conn(conn, op["order_id"], ledger_date)
                    if eligibility.reason_code == "ALREADY_REFUNDED":
                        conn.execute(
                            """
                            UPDATE refund_operations
                            SET state = 'Failed', last_error = 'ALREADY_REFUNDED', updated_at = ?
                            WHERE id = ? AND state = 'AwaitingApproval'
                            """,
                            (now_iso, action_id),
                        )
                        post_commit_error = ServiceError(
                            409,
                            "ALREADY_REFUNDED",
                            f"Order '{op['order_id']}' is already refunded.",
                        )
                    elif (
                        eligibility.decision != "eligible"
                        or eligibility.kind != op["kind"]
                        or eligibility.refundable_amount_paise != int(op["amount_paise"])
                        or eligibility.restocking_fee_paise != int(op["fee_paise"])
                    ):
                        conn.execute(
                            """
                            UPDATE refund_operations
                            SET state = 'Failed', last_error = 'STALE_QUOTE', updated_at = ?
                            WHERE id = ? AND state = 'AwaitingApproval'
                            """,
                            (now_iso, action_id),
                        )
                        post_commit_error = ServiceError(
                            409,
                            "STALE_QUOTE",
                            "Order eligibility or refund quote changed since approval was requested.",
                        )
                    else:
                        cursor = conn.execute(
                            """
                            UPDATE refund_operations
                            SET state = 'Executing', attempts = attempts + 1, updated_at = ?
                            WHERE id = ? AND state = 'AwaitingApproval'
                            """,
                            (now_iso, action_id),
                        )
                        if cursor.rowcount != 1:
                            raise ServiceError(
                                409,
                                "IN_PROGRESS",
                                "Action could not be claimed; another worker already claimed it.",
                            )
                        claimed_order_id = op["order_id"]
                        claimed_kind = op["kind"]
                        claimed_amount = int(op["amount_paise"])
                        claimed_fee = int(op["fee_paise"])
                        applied_citations = [
                            Citation(
                                doc=rule.doc,
                                section=rule.section,
                                title=rule.rule_id,
                                snippet="",
                            )
                            for rule in eligibility.applied_rules
                        ]

        if post_commit_error is not None:
            raise post_commit_error

        if replay_response is not None:
            return replay_response

        trace.append(
            TraceEvent(
                step=1,
                type="tool",
                name="claim_operation",
                input={"action_id": action_id, "order_id": claimed_order_id},
                output={"state": "Executing", "kind": claimed_kind},
                duration_ms=round((time.perf_counter() - claim_start) * 1000, 2),
                status="ok",
            )
        )

        # Phase 2: execute external side effects with no open DB write transaction.
        with self._active_lock:
            self._active_executions += 1
        try:
            if claimed_kind == "cancel_and_refund":
                ship_start = time.perf_counter()
                try:
                    self._gateway.cancel_shipment(claimed_order_id)
                except ShipmentNotFoundError as exc:
                    raise ServiceError(404, "ORDER_NOT_FOUND", str(exc)) from exc
                with self._db.transaction(immediate=True) as conn:
                    conn.execute(
                        """
                        UPDATE refund_operations
                        SET state = 'ShipmentCancelled', updated_at = ?
                        WHERE id = ? AND state = 'Executing'
                        """,
                        (now_ist_iso(), action_id),
                    )
                trace.append(
                    TraceEvent(
                        step=len(trace) + 1,
                        type="tool",
                        name="gateway.cancel_shipment",
                        input={"order_id": claimed_order_id},
                        output={"shipment_status": "Cancelled"},
                        duration_ms=round((time.perf_counter() - ship_start) * 1000, 2),
                        status="ok",
                    )
                )

            gw_tx = None
            last_transient: GatewayTransientError | None = None
            needs_status_check = False

            for attempt in range(1, GATEWAY_MAX_ATTEMPTS + 1):
                if needs_status_check:
                    chk_start = time.perf_counter()
                    existing_tx = self._gateway.get_status(idempotency_key)
                    trace.append(
                        TraceEvent(
                            step=len(trace) + 1,
                            type="retry",
                            name="gateway.get_status",
                            input={"idempotency_key": idempotency_key},
                            output={"found": existing_tx is not None},
                            attempt=attempt,
                            duration_ms=round((time.perf_counter() - chk_start) * 1000, 2),
                            status="ok" if existing_tx is not None else "missing",
                        )
                    )
                    if existing_tx is not None:
                        gw_tx = existing_tx
                        break
                    needs_status_check = False

                with self._db.transaction(immediate=True) as conn:
                    conn.execute(
                        """
                        UPDATE refund_operations
                        SET attempts = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (attempt, now_ist_iso(), action_id),
                    )

                gw_start = time.perf_counter()
                try:
                    gw_tx = self._gateway.refund(
                        idempotency_key,
                        claimed_order_id,
                        claimed_amount,
                        chaos_mode=chaos_mode,
                    )
                except GatewayConflictError as exc:
                    raise ServiceError(409, "IDEMPOTENCY_KEY_CONFLICT", str(exc)) from exc
                except GatewayTransientError as exc:
                    last_transient = exc
                    with self._db.transaction(immediate=True) as conn:
                        conn.execute(
                            """
                            UPDATE refund_operations
                            SET last_error = ?, updated_at = ?
                            WHERE id = ?
                            """,
                            (f"{exc.code}: {exc.message}", now_ist_iso(), action_id),
                        )
                    trace.append(
                        TraceEvent(
                            step=len(trace) + 1,
                            type="tool",
                            name="gateway.refund",
                            input={
                                "idempotency_key": idempotency_key,
                                "order_id": claimed_order_id,
                                "amount_paise": claimed_amount,
                                "chaos_mode": chaos_mode,
                            },
                            output={"error_code": exc.code, "message": exc.message},
                            attempt=attempt,
                            duration_ms=round((time.perf_counter() - gw_start) * 1000, 2),
                            status="error",
                        )
                    )
                    if exc.is_timeout:
                        needs_status_check = True
                    if attempt < GATEWAY_MAX_ATTEMPTS:
                        wait_s = GATEWAY_RETRY_BACKOFFS[attempt - 1]
                        self._sleep(wait_s)
                        trace.append(
                            TraceEvent(
                                step=len(trace) + 1,
                                type="retry",
                                name="retry_backoff",
                                input={"next_attempt": attempt + 1},
                                output={"wait_seconds": wait_s},
                                attempt=attempt,
                                duration_ms=0.0,
                                status="ok",
                            )
                        )
                    continue

                trace.append(
                    TraceEvent(
                        step=len(trace) + 1,
                        type="tool",
                        name="gateway.refund",
                        input={
                            "idempotency_key": idempotency_key,
                            "order_id": claimed_order_id,
                            "amount_paise": claimed_amount,
                            "chaos_mode": chaos_mode,
                        },
                        output={"created_at": gw_tx.created_at},
                        attempt=attempt,
                        duration_ms=round((time.perf_counter() - gw_start) * 1000, 2),
                        status="ok",
                    )
                )
                break

            # Final status check if the last attempt timed out (outcome unknown).
            if gw_tx is None and needs_status_check:
                chk_start = time.perf_counter()
                existing_tx = self._gateway.get_status(idempotency_key)
                trace.append(
                    TraceEvent(
                        step=len(trace) + 1,
                        type="retry",
                        name="gateway.get_status",
                        input={"idempotency_key": idempotency_key, "phase": "final"},
                        output={"found": existing_tx is not None},
                        attempt=GATEWAY_MAX_ATTEMPTS,
                        duration_ms=round((time.perf_counter() - chk_start) * 1000, 2),
                        status="ok" if existing_tx is not None else "missing",
                    )
                )
                if existing_tx is not None:
                    gw_tx = existing_tx

            # Exhausted retries with no gateway transaction: escalate atomically in ONE transaction.
            if gw_tx is None:
                esc_time = now_ist_iso()
                refund_id = f"REF-{uuid4().hex[:10].upper()}"
                esc_id = f"ESC-{uuid4().hex[:10].upper()}"
                err_code = last_transient.code if last_transient else "GATEWAY_ERROR"
                err_msg = last_transient.message if last_transient else "Gateway refund failed."
                with self._db.transaction(immediate=True) as conn:
                    order_row = conn.execute(
                        "SELECT status FROM orders WHERE id = ?",
                        (claimed_order_id,),
                    ).fetchone()
                    ship_row = conn.execute(
                        "SELECT status FROM shipments WHERE order_id = ? ORDER BY id LIMIT 1",
                        (claimed_order_id,),
                    ).fetchone()
                    order_status = order_row["status"] if order_row else "unknown"
                    shipment_status = ship_row["status"] if ship_row else "unknown"

                    cancel_note = (
                        "Shipment cancellation succeeded and was NOT reversed automatically "
                        "(carrier cancellation cannot be assumed reversible). "
                        if claimed_kind == "cancel_and_refund"
                        else "No shipment cancellation was performed. "
                    )
                    plain_message = (
                        f"Order {claimed_order_id}: refund was NOT completed after "
                        f"{GATEWAY_MAX_ATTEMPTS} attempts ({err_code}: {err_msg}). "
                        f"{cancel_note}"
                        f"Current order status: {order_status}. Current shipment status: {shipment_status}. "
                        f"Escalation {esc_id} has been sent to a human reviewer with a PendingReview refund hold. "
                        "Do not retry this refund manually."
                    )

                    conn.execute(
                        """
                        INSERT INTO refunds (
                            id, order_id, operation_id, idempotency_key,
                            amount_paise, restocking_fee_paise, status, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, 'PendingReview', ?)
                        """,
                        (
                            refund_id,
                            claimed_order_id,
                            action_id,
                            idempotency_key,
                            claimed_amount,
                            claimed_fee,
                            esc_time,
                        ),
                    )
                    conn.execute(
                        """
                        INSERT INTO escalations (id, session_id, order_id, reason, detail, created_at)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (
                            esc_id,
                            session_id,
                            claimed_order_id,
                            "GATEWAY_EXHAUSTED",
                            plain_message,
                            esc_time,
                        ),
                    )
                    conn.execute(
                        """
                        UPDATE refund_operations
                        SET state = 'Escalated', last_error = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (plain_message, esc_time, action_id),
                    )

                trace.append(
                    TraceEvent(
                        step=len(trace) + 1,
                        type="escalation",
                        name="escalate_after_retries",
                        input={"action_id": action_id, "order_id": claimed_order_id},
                        output={
                            "escalation_id": esc_id,
                            "refund_id": refund_id,
                            "refund_status": "PendingReview",
                            "state": "Escalated",
                        },
                        attempt=GATEWAY_MAX_ATTEMPTS,
                        duration_ms=0.0,
                        status="escalated",
                    )
                )
                pending_refund = Refund(
                    id=refund_id,
                    order_id=claimed_order_id,
                    operation_id=action_id,
                    idempotency_key=idempotency_key,
                    amount_paise=claimed_amount,
                    restocking_fee_paise=claimed_fee,
                    status="PendingReview",
                    created_at=esc_time,
                )
                return ApproveRefundResponse(
                    status="escalated",
                    message=plain_message,
                    refund=pending_refund,
                    idempotent_replay=False,
                    citations=applied_citations,
                    trace=trace,
                    error=ApiError(code=err_code, message=err_msg),
                )

            # Phase 3: record refund, update order status, and complete operation in ONE transaction.
            fin_start = time.perf_counter()
            completed_at = now_ist_iso()
            refund_id = f"REF-{uuid4().hex[:10].upper()}"
            with self._db.transaction(immediate=True) as conn:
                conn.execute(
                    """
                    INSERT INTO refunds (
                        id, order_id, operation_id, idempotency_key,
                        amount_paise, restocking_fee_paise, status, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'Processed', ?)
                    """,
                    (
                        refund_id,
                        claimed_order_id,
                        action_id,
                        idempotency_key,
                        claimed_amount,
                        claimed_fee,
                        completed_at,
                    ),
                )
                conn.execute(
                    "UPDATE orders SET status = 'Refunded' WHERE id = ?",
                    (claimed_order_id,),
                )
                conn.execute(
                    """
                    UPDATE refund_operations
                    SET state = 'Completed', last_error = NULL, updated_at = ?
                    WHERE id = ?
                    """,
                    (completed_at, action_id),
                )
            trace.append(
                TraceEvent(
                    step=len(trace) + 1,
                    type="tool",
                    name="finalize_refund",
                    input={"action_id": action_id, "refund_id": refund_id},
                    output={"order_status": "Refunded", "state": "Completed"},
                    duration_ms=round((time.perf_counter() - fin_start) * 1000, 2),
                    status="ok",
                )
            )

            refund = Refund(
                id=refund_id,
                order_id=claimed_order_id,
                operation_id=action_id,
                idempotency_key=idempotency_key,
                amount_paise=claimed_amount,
                restocking_fee_paise=claimed_fee,
                status="Processed",
                created_at=completed_at,
            )
            return ApproveRefundResponse(
                status="completed",
                message=f"Refund completed for order {claimed_order_id}.",
                refund=refund,
                idempotent_replay=False,
                citations=applied_citations,
                trace=trace,
            )
        finally:
            with self._active_lock:
                self._active_executions -= 1

    def reconcile_in_flight_operations(self) -> int:
        """Reconcile any Executing or ShipmentCancelled operations left after a crash.

        Returns the number of reconciled operations.
        """
        with self._db.connection() as conn:
            stuck_ops = conn.execute(
                """
                SELECT id, session_id, order_id, kind, idempotency_key,
                       amount_paise, fee_paise, state
                FROM refund_operations
                WHERE state IN ('Executing', 'ShipmentCancelled')
                ORDER BY created_at
                """
            ).fetchall()

        reconciled = 0
        for op in stuck_ops:
            gw_tx = self._gateway.get_status(op["idempotency_key"])
            now_iso = now_ist_iso()
            with self._db.transaction(immediate=True) as conn:
                current = conn.execute(
                    "SELECT state FROM refund_operations WHERE id = ?",
                    (op["id"],),
                ).fetchone()
                if current is None or current["state"] not in ("Executing", "ShipmentCancelled"):
                    continue

                if gw_tx is not None:
                    # Gateway confirms the payout succeeded: finalize cleanly.
                    if op["kind"] == "cancel_and_refund":
                        conn.execute(
                            "UPDATE shipments SET status = 'Cancelled' WHERE order_id = ?",
                            (op["order_id"],),
                        )
                    existing_refund = _fetch_refund_by_key(conn, op["idempotency_key"])
                    if existing_refund is None:
                        conn.execute(
                            """
                            INSERT INTO refunds (
                                id, order_id, operation_id, idempotency_key,
                                amount_paise, restocking_fee_paise, status, created_at
                            ) VALUES (?, ?, ?, ?, ?, ?, 'Processed', ?)
                            """,
                            (
                                f"REF-{uuid4().hex[:10].upper()}",
                                op["order_id"],
                                op["id"],
                                op["idempotency_key"],
                                int(op["amount_paise"]),
                                int(op["fee_paise"]),
                                now_iso,
                            ),
                        )
                    conn.execute(
                        "UPDATE orders SET status = 'Refunded' WHERE id = ?",
                        (op["order_id"],),
                    )
                    conn.execute(
                        """
                        UPDATE refund_operations
                        SET state = 'Completed',
                            last_error = 'Reconciled on startup from gateway ledger',
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (now_iso, op["id"]),
                    )
                else:
                    # Gateway has no record: place on manual review hold and escalate.
                    existing_refund = _fetch_refund_by_key(conn, op["idempotency_key"])
                    if existing_refund is None:
                        conn.execute(
                            """
                            INSERT INTO refunds (
                                id, order_id, operation_id, idempotency_key,
                                amount_paise, restocking_fee_paise, status, created_at
                            ) VALUES (?, ?, ?, ?, ?, ?, 'PendingReview', ?)
                            """,
                            (
                                f"REF-{uuid4().hex[:10].upper()}",
                                op["order_id"],
                                op["id"],
                                op["idempotency_key"],
                                int(op["amount_paise"]),
                                int(op["fee_paise"]),
                                now_iso,
                            ),
                        )
                    conn.execute(
                        """
                        INSERT INTO escalations (id, session_id, order_id, reason, detail, created_at)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (
                            f"ESC-{uuid4().hex[:10].upper()}",
                            op["session_id"],
                            op["order_id"],
                            "RECONCILIATION_REQUIRED",
                            (
                                f"Operation {op['id']} was found in state {current['state']} "
                                "on startup with no matching gateway transaction."
                            ),
                            now_iso,
                        ),
                    )
                    conn.execute(
                        """
                        UPDATE refund_operations
                        SET state = 'Escalated',
                            last_error = 'Reconciled on startup: missing gateway transaction',
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (now_iso, op["id"]),
                    )
            reconciled += 1
        return reconciled

    def reset_database(self) -> date:
        """Reset and re-seed the database unless another reset or execution is active."""
        if not self._reset_lock.acquire(blocking=False):
            raise ServiceError(409, "RESET_IN_PROGRESS", "A database reset is already running.")
        try:
            with self._active_lock:
                in_process = self._active_executions
            if in_process > 0:
                raise ServiceError(
                    409,
                    "OPERATION_EXECUTING",
                    "Cannot reset database while a refund operation is executing.",
                )
            with self._db.connection() as conn:
                row = conn.execute(
                    """
                    SELECT COUNT(*) AS cnt
                    FROM refund_operations
                    WHERE state IN ('Executing', 'ShipmentCancelled')
                    """
                ).fetchone()
                if int(row["cnt"]) > 0:
                    raise ServiceError(
                        409,
                        "OPERATION_EXECUTING",
                        "Cannot reset database while an operation is executing.",
                    )
            result_date = seed_database(
                self._db,
                ledger_date=self._ledger_date_override,
                force=True,
            )
            self._gateway.clear_chaos_state()
            return result_date
        finally:
            self._reset_lock.release()
