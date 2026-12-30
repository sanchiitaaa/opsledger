"""Simulated external payment gateway and carrier shipment cancellation."""

from __future__ import annotations

import threading
from collections.abc import Callable

from backend.config import now_ist_iso
from backend.db import Database
from backend.models import GatewayTransaction, Shipment


class GatewayConflictError(RuntimeError):
    """Raised when an idempotency key is reused with mismatched parameters."""


class GatewayTransientError(RuntimeError):
    """Base error for retryable external gateway failures (503 / timeout)."""

    def __init__(self, code: str, message: str, *, is_timeout: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.is_timeout = is_timeout


class GatewayServiceUnavailableError(GatewayTransientError):
    """Simulated HTTP 503 Service Unavailable from the payment gateway."""

    def __init__(self, message: str = "Payment gateway returned 503 Service Unavailable.") -> None:
        super().__init__("GATEWAY_503", message, is_timeout=False)


class GatewayTimeoutError(GatewayTransientError):
    """Simulated timeout with unknown outcome at the payment gateway."""

    def __init__(self, message: str = "Payment gateway request timed out (outcome unknown).") -> None:
        super().__init__("GATEWAY_TIMEOUT", message, is_timeout=True)


class ShipmentNotFoundError(LookupError):
    """Raised when cancelling a shipment for an order without one."""


# Test-only fault hook: (idempotency_key, order_id, attempt_num, commit_tx_fn) -> Exception | None
FaultHook = Callable[[str, str, int, Callable[[], GatewayTransaction]], Exception | None]


class PaymentGateway:
    """SQLite-backed payment ledger simulator with idempotent refund, cancel, and chaos mode."""

    def __init__(self, db: Database) -> None:
        self._db = db
        self._chaos_lock = threading.Lock()
        self._chaos_attempts: dict[str, int] = {}
        self._fault_hook: FaultHook | None = None

    def set_fault_hook(self, hook: FaultHook | None) -> None:
        """Install or clear a test-only fault injection hook."""
        with self._chaos_lock:
            self._fault_hook = hook

    def clear_chaos_state(self) -> None:
        """Clear per-operation chaos attempt counters (called on DB reset)."""
        with self._chaos_lock:
            self._chaos_attempts.clear()

    def _next_attempt(self, idempotency_key: str) -> int:
        with self._chaos_lock:
            attempt = self._chaos_attempts.get(idempotency_key, 0) + 1
            self._chaos_attempts[idempotency_key] = attempt
            return attempt

    def _record_tx(self, idempotency_key: str, order_id: str, amount_paise: int) -> GatewayTransaction:
        now = now_ist_iso()
        with self._db.transaction(immediate=True) as conn:
            existing = conn.execute(
                """
                SELECT idempotency_key, order_id, amount_paise, created_at
                FROM gateway_transactions
                WHERE idempotency_key = ?
                """,
                (idempotency_key,),
            ).fetchone()
            if existing is not None:
                if (
                    existing["order_id"] != order_id
                    or int(existing["amount_paise"]) != amount_paise
                ):
                    raise GatewayConflictError(
                        f"Idempotency key '{idempotency_key}' already exists with different payload."
                    )
                return GatewayTransaction(
                    idempotency_key=existing["idempotency_key"],
                    order_id=existing["order_id"],
                    amount_paise=int(existing["amount_paise"]),
                    created_at=existing["created_at"],
                )

            conn.execute(
                """
                INSERT INTO gateway_transactions (idempotency_key, order_id, amount_paise, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (idempotency_key, order_id, amount_paise, now),
            )
            return GatewayTransaction(
                idempotency_key=idempotency_key,
                order_id=order_id,
                amount_paise=amount_paise,
                created_at=now,
            )

    def get_status(self, idempotency_key: str) -> GatewayTransaction | None:
        """Look up a recorded gateway transaction by idempotency key."""
        with self._db.connection() as conn:
            row = conn.execute(
                """
                SELECT idempotency_key, order_id, amount_paise, created_at
                FROM gateway_transactions
                WHERE idempotency_key = ?
                """,
                (idempotency_key,),
            ).fetchone()
        if row is None:
            return None
        return GatewayTransaction(
            idempotency_key=row["idempotency_key"],
            order_id=row["order_id"],
            amount_paise=int(row["amount_paise"]),
            created_at=row["created_at"],
        )

    def refund(
        self,
        idempotency_key: str,
        order_id: str,
        amount_paise: int,
        *,
        chaos_mode: bool = False,
    ) -> GatewayTransaction:
        """Record a refund in the external ledger idempotently on idempotency_key.

        Per-operation chaos scenarios apply only when ``chaos_mode=True``:
        - ORD1021: raises simulated 503 on attempts 1 and 2, succeeds on attempt 3.
        - ORD1022: raises simulated timeout on every attempt without writing a ledger row.
        """
        if amount_paise < 0:
            raise ValueError("Refund amount must be non-negative.")

        attempt = self._next_attempt(idempotency_key)

        with self._chaos_lock:
            hook = self._fault_hook
        if hook is not None:
            injected = hook(
                idempotency_key,
                order_id,
                attempt,
                lambda: self._record_tx(idempotency_key, order_id, amount_paise),
            )
            if injected is not None:
                raise injected

        if chaos_mode:
            if order_id == "ORD1021" and attempt < 3:
                raise GatewayServiceUnavailableError(
                    f"Simulated 503 for ORD1021 on attempt {attempt}."
                )
            if order_id == "ORD1022":
                raise GatewayTimeoutError(
                    f"Simulated timeout for ORD1022 on attempt {attempt} (no transaction created)."
                )

        return self._record_tx(idempotency_key, order_id, amount_paise)

    def cancel_shipment(self, order_id: str) -> Shipment:
        """Idempotently cancel the shipment for an order."""
        with self._db.transaction(immediate=True) as conn:
            row = conn.execute(
                """
                SELECT id, order_id, carrier, tracking_number, status
                FROM shipments
                WHERE order_id = ?
                ORDER BY id
                LIMIT 1
                """,
                (order_id,),
            ).fetchone()
            if row is None:
                raise ShipmentNotFoundError(f"Shipment for order '{order_id}' not found.")
            if row["status"] != "Cancelled":
                conn.execute(
                    "UPDATE shipments SET status = 'Cancelled' WHERE id = ?",
                    (row["id"],),
                )
            return Shipment(
                id=row["id"],
                order_id=row["order_id"],
                carrier=row["carrier"],
                tracking_number=row["tracking_number"],
                status="Cancelled",
            )
