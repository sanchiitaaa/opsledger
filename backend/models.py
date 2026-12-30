"""Strict Pydantic v2 models for API contracts, DB records, and tool I/O."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

CustomerTier = Literal["Standard", "Plus", "Enterprise"]
OrderStatus = Literal["Delivered", "Shipped", "Cancelled", "Refunded"]
PaymentMethod = Literal["Prepaid", "COD"]
ShipmentStatus = Literal["InTransit", "Delivered", "Cancelled"]
RefundStatus = Literal["Processed", "PendingReview", "Failed"]
OperationKind = Literal["return_refund", "cancel_and_refund"]
OperationState = Literal[
    "AwaitingApproval",
    "Executing",
    "ShipmentCancelled",
    "Completed",
    "Escalated",
    "Failed",
    "Cancelled",
    "Expired",
]
EligibilityDecision = Literal["eligible", "ineligible", "manual_review"]
RefundDestination = Literal["original_payment_source", "upi_or_store_credit"]
ChatStatus = Literal[
    "answered",
    "needs_info",
    "pending_approval",
    "abstained",
    "refused",
    "escalated",
    "error",
]
ApproveStatus = Literal["completed", "escalated", "failed"]
TraceType = Literal["retrieval", "llm", "tool", "retry", "escalation"]


class StrictModel(BaseModel):
    """Base model forbidding unexpected fields."""

    model_config = ConfigDict(extra="forbid")


# ---------------------------------------------------------------------------
# Shared API objects
# ---------------------------------------------------------------------------


class ApiError(StrictModel):
    code: str
    message: str


class ErrorEnvelope(StrictModel):
    error: ApiError


class Citation(StrictModel):
    doc: str
    section: str
    title: str
    snippet: str


class TraceEvent(StrictModel):
    step: int
    type: TraceType
    name: str
    input: dict[str, Any] = Field(default_factory=dict)
    output: dict[str, Any] = Field(default_factory=dict)
    attempt: int = 1
    duration_ms: float = 0.0
    status: str


class PendingApproval(StrictModel):
    action_id: str
    idempotency_key: str
    order_id: str
    kind: OperationKind
    original_amount_paise: int
    restocking_fee_paise: int
    refundable_amount_paise: int
    refund_destination: RefundDestination
    expires_at: str


# ---------------------------------------------------------------------------
# Domain / DB records
# ---------------------------------------------------------------------------


class Customer(StrictModel):
    id: str
    name: str
    email: str
    tier: CustomerTier


class Order(StrictModel):
    id: str
    customer_id: str
    item_name: str
    category: str
    amount_paise: int
    status: OrderStatus
    payment_method: PaymentMethod
    region: str
    is_defective: bool
    is_hygiene: bool
    is_opened: bool
    has_original_packaging: bool
    delivered_date: str | None
    customer_notes: str = ""


class OrderFacts(StrictModel):
    """Structured order facts safe for tool exposure (free text quarantined)."""

    id: str
    customer_id: str
    category: str
    amount_paise: int
    status: OrderStatus
    payment_method: PaymentMethod
    region: str
    is_defective: bool
    is_hygiene: bool
    is_opened: bool
    has_original_packaging: bool
    delivered_date: str | None


class UntrustedCustomerData(StrictModel):
    """Explicitly quarantined container for customer-authored and display free text."""

    item_name: str = ""
    customer_notes: str = ""


class Shipment(StrictModel):
    id: str
    order_id: str
    carrier: str
    tracking_number: str
    status: ShipmentStatus


class Refund(StrictModel):
    id: str
    order_id: str
    operation_id: str | None
    idempotency_key: str
    amount_paise: int
    restocking_fee_paise: int
    status: RefundStatus
    created_at: str


class RefundOperation(StrictModel):
    id: str
    session_id: str
    order_id: str
    kind: OperationKind
    idempotency_key: str
    amount_paise: int
    fee_paise: int
    state: OperationState
    attempts: int
    last_error: str | None
    created_at: str
    updated_at: str
    expires_at: str


class GatewayTransaction(StrictModel):
    idempotency_key: str
    order_id: str
    amount_paise: int
    created_at: str


class Escalation(StrictModel):
    id: str
    session_id: str
    order_id: str | None
    reason: str
    detail: str
    created_at: str


# ---------------------------------------------------------------------------
# Eligibility & Tool I/O models
# ---------------------------------------------------------------------------


class AppliedRule(StrictModel):
    rule_id: str
    doc: str
    section: str


class OrderLookupInput(StrictModel):
    order_id: str = Field(min_length=1, max_length=64)


class OrderLookupOutput(StrictModel):
    order: OrderFacts
    customer_tier: CustomerTier
    shipment: Shipment | None
    past_refunds: list[Refund]
    untrusted_customer_data: UntrustedCustomerData


class EligibilityInput(StrictModel):
    order_id: str = Field(min_length=1, max_length=64)


class EligibilityResult(StrictModel):
    decision: EligibilityDecision
    kind: OperationKind | None
    reason_code: str
    days_since_delivery: int | None
    original_amount_paise: int
    restocking_fee_paise: int
    refundable_amount_paise: int
    refund_destination: RefundDestination
    applied_rules: list[AppliedRule]


class ProposeRefundInput(StrictModel):
    order_id: str = Field(min_length=1, max_length=64)
    session_id: str = Field(min_length=1, max_length=128)


class ProposeRefundOutput(StrictModel):
    eligibility: EligibilityResult
    pending_approval: PendingApproval | None


class RefundExecutorInput(StrictModel):
    session_id: str = Field(min_length=1, max_length=128)
    action_id: str = Field(min_length=1, max_length=128)
    idempotency_key: str = Field(min_length=1, max_length=128)
    chaos_mode: bool = False


# ---------------------------------------------------------------------------
# HTTP Request / Response models
# ---------------------------------------------------------------------------


class ChatRequest(StrictModel):
    session_id: str | None = None
    message: str = Field(min_length=1, max_length=2000)
    chaos_mode: bool = False


class ChatResponse(StrictModel):
    session_id: str
    reply: str
    status: ChatStatus
    citations: list[Citation] = Field(default_factory=list)
    pending_approval: PendingApproval | None = None
    trace: list[TraceEvent] = Field(default_factory=list)
    error: ApiError | None = None


class ApproveRefundRequest(StrictModel):
    session_id: str = Field(min_length=1, max_length=128)
    action_id: str = Field(min_length=1, max_length=128)
    idempotency_key: str = Field(min_length=1, max_length=128)
    chaos_mode: bool = False


class ApproveRefundResponse(StrictModel):
    status: ApproveStatus
    message: str
    refund: Refund | None = None
    idempotent_replay: bool = False
    citations: list[Citation] = Field(default_factory=list)
    trace: list[TraceEvent] = Field(default_factory=list)
    error: ApiError | None = None


class CancelActionRequest(StrictModel):
    session_id: str = Field(min_length=1, max_length=128)
    action_id: str = Field(min_length=1, max_length=128)


class CancelActionResponse(StrictModel):
    ok: bool


class DashboardResponse(StrictModel):
    ledger_date: str
    customers: list[Customer]
    orders: list[Order]
    shipments: list[Shipment]
    refunds: list[Refund]
    operations: list[RefundOperation]
    escalations: list[Escalation]


class ResetDbResponse(StrictModel):
    ok: bool
    ledger_date: str


class HealthResponse(StrictModel):
    ok: bool
