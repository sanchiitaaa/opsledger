"""Strict Pydantic-typed tool functions for OpsLedger.

`refund_executor` is strictly internal to the human-approval service and must
never be exposed to the LLM agent.
"""

from __future__ import annotations

from backend.db import Database
from backend.eligibility_engine import OrderNotFoundError, evaluate_eligibility
from backend.models import (
    ApproveRefundResponse,
    EligibilityInput,
    EligibilityResult,
    OrderFacts,
    OrderLookupInput,
    OrderLookupOutput,
    ProposeRefundInput,
    ProposeRefundOutput,
    Refund,
    RefundExecutorInput,
    Shipment,
    UntrustedCustomerData,
)
from backend.refund_service import RefundService, ServiceError


def order_lookup(db: Database, payload: OrderLookupInput) -> OrderLookupOutput:
    """Look up order facts, tier, shipment, and past refunds.

    All customer-written free text is quarantined under `untrusted_customer_data`.
    """
    with db.connection() as conn:
        order_row = conn.execute(
            """
            SELECT
                o.id, o.customer_id, o.item_name, o.category, o.amount_paise,
                o.status, o.payment_method, o.region, o.is_defective, o.is_hygiene,
                o.is_opened, o.has_original_packaging, o.delivered_date,
                o.customer_notes, c.tier AS customer_tier
            FROM orders o
            JOIN customers c ON c.id = o.customer_id
            WHERE o.id = ?
            """,
            (payload.order_id,),
        ).fetchone()
        if order_row is None:
            raise ServiceError(404, "ORDER_NOT_FOUND", f"Order '{payload.order_id}' not found.")

        shipment_row = conn.execute(
            """
            SELECT id, order_id, carrier, tracking_number, status
            FROM shipments
            WHERE order_id = ?
            ORDER BY id
            LIMIT 1
            """,
            (payload.order_id,),
        ).fetchone()

        refund_rows = conn.execute(
            """
            SELECT id, order_id, operation_id, idempotency_key,
                   amount_paise, restocking_fee_paise, status, created_at
            FROM refunds
            WHERE order_id = ?
            ORDER BY created_at
            """,
            (payload.order_id,),
        ).fetchall()

    shipment = (
        Shipment(
            id=shipment_row["id"],
            order_id=shipment_row["order_id"],
            carrier=shipment_row["carrier"],
            tracking_number=shipment_row["tracking_number"],
            status=shipment_row["status"],
        )
        if shipment_row is not None
        else None
    )
    past_refunds = [
        Refund(
            id=row["id"],
            order_id=row["order_id"],
            operation_id=row["operation_id"],
            idempotency_key=row["idempotency_key"],
            amount_paise=int(row["amount_paise"]),
            restocking_fee_paise=int(row["restocking_fee_paise"]),
            status=row["status"],
            created_at=row["created_at"],
        )
        for row in refund_rows
    ]
    return OrderLookupOutput(
        order=OrderFacts(
            id=order_row["id"],
            customer_id=order_row["customer_id"],
            category=order_row["category"],
            amount_paise=int(order_row["amount_paise"]),
            status=order_row["status"],
            payment_method=order_row["payment_method"],
            region=order_row["region"],
            is_defective=bool(order_row["is_defective"]),
            is_hygiene=bool(order_row["is_hygiene"]),
            is_opened=bool(order_row["is_opened"]),
            has_original_packaging=bool(order_row["has_original_packaging"]),
            delivered_date=order_row["delivered_date"],
        ),
        customer_tier=order_row["customer_tier"],
        shipment=shipment,
        past_refunds=past_refunds,
        untrusted_customer_data=UntrustedCustomerData(
            item_name=order_row["item_name"] or "",
            customer_notes=order_row["customer_notes"] or "",
        ),
    )


def eligibility_engine(db: Database, payload: EligibilityInput) -> EligibilityResult:
    """Run deterministic policy eligibility rules from DB facts and ledger_date."""
    try:
        return evaluate_eligibility(db, payload.order_id)
    except OrderNotFoundError as exc:
        raise ServiceError(404, "ORDER_NOT_FOUND", str(exc)) from exc


def propose_refund(service: RefundService, payload: ProposeRefundInput) -> ProposeRefundOutput:
    """Evaluate eligibility and stage an AwaitingApproval operation if eligible."""
    return service.propose_refund(payload.order_id, payload.session_id)


def refund_executor(service: RefundService, payload: RefundExecutorInput) -> ApproveRefundResponse:
    """Execute an approved refund. Callable only from the approval service, never the LLM."""
    return service.execute_approved_refund(
        session_id=payload.session_id,
        action_id=payload.action_id,
        idempotency_key=payload.idempotency_key,
        chaos_mode=payload.chaos_mode,
    )
