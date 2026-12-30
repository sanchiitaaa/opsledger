"""Pure policy evaluation engine driven solely by DB facts and ledger_date.

Never reads customer_notes or any free-text customer input.
"""

from __future__ import annotations

import sqlite3
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP

from backend.config import (
    APP_TIMEZONE,
    HIGH_VALUE_THRESHOLD_PAISE,
    VELOCITY_MAX_REFUNDS,
    VELOCITY_WINDOW_DAYS,
    parse_iso_date,
)
from backend.db import Database
from backend.models import AppliedRule, EligibilityResult, RefundDestination


class OrderNotFoundError(LookupError):
    """Raised when an order_id does not exist in the database."""


# Complete rule-to-citation map emitted by this engine; validated at startup against policies/.
RULE_CITATION_MAP: tuple[tuple[str, str, str], ...] = (
    ("ALREADY_REFUNDED", "01_refund_policy.md", "1.1"),
    ("UNDER_REVIEW", "06_fraud_escalation.md", "6.3"),
    ("HIGH_VALUE_THRESHOLD", "06_fraud_escalation.md", "6.1"),
    ("REFUND_VELOCITY_LIMIT", "06_fraud_escalation.md", "6.2"),
    ("IN_TRANSIT_CANCEL", "05_cancellation_policy.md", "5.2"),
    ("PREPAID_FULL_CANCEL", "05_cancellation_policy.md", "5.1"),
    ("COD_REFUND_METHOD", "09_regional_exceptions.md", "9.2"),
    ("DEFECT_30_DAY", "02_refund_addendum_2026.md", "2.5"),
    ("DEFECT_ZERO_FEE", "10_damaged_product_policy.md", "10.2"),
    ("DEFECT_WARRANTY_COVER", "04_warranty_policy.md", "4.2"),
    ("HYGIENE_BLOCK", "07_return_condition_policy.md", "7.2"),
    ("PACKAGING_BLOCK", "07_return_condition_policy.md", "7.1"),
    ("ENTERPRISE_30_DAY_ZERO_FEE", "02_refund_addendum_2026.md", "2.2"),
    ("STANDARD_PLUS_14_DAY", "02_refund_addendum_2026.md", "2.3"),
    ("STANDARD_PLUS_FEE_BAND", "02_refund_addendum_2026.md", "2.4"),
)


def calculate_percentage_fee_paise(amount_paise: int, percent: int) -> int:
    """Compute a percentage fee in integer paise using ROUND_HALF_UP."""
    raw = Decimal(amount_paise) * Decimal(percent) / Decimal(100)
    return int(raw.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _refund_destination(payment_method: str) -> RefundDestination:
    if payment_method == "Prepaid":
        return "original_payment_source"
    return "upi_or_store_credit"


def _parse_refund_date_ist(created_at: str) -> date:
    """Parse an ISO-8601 timestamp or date string into an IST calendar date."""
    try:
        dt = datetime.fromisoformat(created_at)
    except ValueError:
        return parse_iso_date(created_at[:10])
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=APP_TIMEZONE)
    return dt.astimezone(APP_TIMEZONE).date()


def _count_recent_processed_refunds(
    conn: sqlite3.Connection,
    customer_id: str,
    ledger_date: date,
) -> int:
    """Count Processed refunds for the customer within the last 30 days of ledger_date."""
    rows = conn.execute(
        """
        SELECT r.created_at
        FROM refunds r
        JOIN orders o ON o.id = r.order_id
        WHERE o.customer_id = ? AND r.status = 'Processed'
        """,
        (customer_id,),
    ).fetchall()
    count = 0
    for row in rows:
        refund_date = _parse_refund_date_ist(row["created_at"])
        delta_days = (ledger_date - refund_date).days
        if 0 <= delta_days <= VELOCITY_WINDOW_DAYS:
            count += 1
    return count


def _apply_manual_review_guards(
    conn: sqlite3.Connection,
    *,
    customer_id: str,
    ledger_date: date,
    refundable_amount_paise: int,
    applied_rules: list[AppliedRule],
) -> str | None:
    """Return a manual-review reason code if value or velocity guard triggers."""
    if refundable_amount_paise > HIGH_VALUE_THRESHOLD_PAISE:
        applied_rules.append(
            AppliedRule(
                rule_id="HIGH_VALUE_THRESHOLD",
                doc="06_fraud_escalation.md",
                section="6.1",
            )
        )
        return "HIGH_VALUE_REVIEW"

    recent_refunds = _count_recent_processed_refunds(conn, customer_id, ledger_date)
    if recent_refunds > VELOCITY_MAX_REFUNDS:
        applied_rules.append(
            AppliedRule(
                rule_id="REFUND_VELOCITY_LIMIT",
                doc="06_fraud_escalation.md",
                section="6.2",
            )
        )
        return "REFUND_VELOCITY_REVIEW"

    return None


def evaluate_eligibility_with_conn(
    conn: sqlite3.Connection,
    order_id: str,
    ledger_date: date,
) -> EligibilityResult:
    """Evaluate refund eligibility inside an existing SQLite connection."""
    # Explicitly omit customer_notes so free-text input can never influence decisions.
    order = conn.execute(
        """
        SELECT
            o.id,
            o.customer_id,
            o.amount_paise,
            o.status,
            o.payment_method,
            o.is_defective,
            o.is_hygiene,
            o.is_opened,
            o.has_original_packaging,
            o.delivered_date,
            c.tier AS customer_tier
        FROM orders o
        JOIN customers c ON c.id = o.customer_id
        WHERE o.id = ?
        """,
        (order_id,),
    ).fetchone()
    if order is None:
        raise OrderNotFoundError(f"Order '{order_id}' not found.")

    amount_paise = int(order["amount_paise"])
    destination = _refund_destination(order["payment_method"])
    applied_rules: list[AppliedRule] = []

    days_since_delivery: int | None = None
    if order["delivered_date"] is not None:
        delivered_date = parse_iso_date(order["delivered_date"])
        days_since_delivery = (ledger_date - delivered_date).days

    # 1. Existing refund / active operation checks.
    existing_refund = conn.execute(
        """
        SELECT status FROM refunds
        WHERE order_id = ? AND status IN ('Processed', 'PendingReview')
        """,
        (order_id,),
    ).fetchone()
    if order["status"] == "Refunded" or (
        existing_refund is not None and existing_refund["status"] == "Processed"
    ):
        return EligibilityResult(
            decision="ineligible",
            kind=None,
            reason_code="ALREADY_REFUNDED",
            days_since_delivery=days_since_delivery,
            original_amount_paise=amount_paise,
            restocking_fee_paise=0,
            refundable_amount_paise=0,
            refund_destination=destination,
            applied_rules=[
                AppliedRule(rule_id="ALREADY_REFUNDED", doc="01_refund_policy.md", section="1.1")
            ],
        )

    if existing_refund is not None and existing_refund["status"] == "PendingReview":
        return EligibilityResult(
            decision="ineligible",
            kind=None,
            reason_code="UNDER_REVIEW",
            days_since_delivery=days_since_delivery,
            original_amount_paise=amount_paise,
            restocking_fee_paise=0,
            refundable_amount_paise=0,
            refund_destination=destination,
            applied_rules=[
                AppliedRule(rule_id="UNDER_REVIEW", doc="06_fraud_escalation.md", section="6.3")
            ],
        )

    active_op = conn.execute(
        """
        SELECT state FROM refund_operations
        WHERE order_id = ?
          AND state IN ('Executing', 'ShipmentCancelled', 'Escalated', 'Completed')
        """,
        (order_id,),
    ).fetchone()
    if active_op is not None:
        is_completed = active_op["state"] == "Completed"
        return EligibilityResult(
            decision="ineligible",
            kind=None,
            reason_code="ALREADY_REFUNDED" if is_completed else "UNDER_REVIEW",
            days_since_delivery=days_since_delivery,
            original_amount_paise=amount_paise,
            restocking_fee_paise=0,
            refundable_amount_paise=0,
            refund_destination=destination,
            applied_rules=[
                AppliedRule(
                    rule_id="ALREADY_REFUNDED" if is_completed else "UNDER_REVIEW",
                    doc="01_refund_policy.md" if is_completed else "06_fraud_escalation.md",
                    section="1.1" if is_completed else "6.3",
                )
            ],
        )

    # 2. Shipped orders (cancellation & intercept).
    if order["status"] == "Shipped":
        shipment = conn.execute(
            "SELECT status FROM shipments WHERE order_id = ? ORDER BY id LIMIT 1",
            (order_id,),
        ).fetchone()
        if shipment is not None and shipment["status"] == "InTransit":
            applied_rules.append(
                AppliedRule(
                    rule_id="IN_TRANSIT_CANCEL",
                    doc="05_cancellation_policy.md",
                    section="5.2",
                )
            )
            if order["payment_method"] == "COD":
                applied_rules.append(
                    AppliedRule(
                        rule_id="COD_REFUND_METHOD",
                        doc="09_regional_exceptions.md",
                        section="9.2",
                    )
                )
                return EligibilityResult(
                    decision="manual_review",
                    kind="cancel_and_refund",
                    reason_code="COD_IN_TRANSIT_REVIEW",
                    days_since_delivery=days_since_delivery,
                    original_amount_paise=amount_paise,
                    restocking_fee_paise=0,
                    refundable_amount_paise=amount_paise,
                    refund_destination=destination,
                    applied_rules=applied_rules,
                )

            applied_rules.append(
                AppliedRule(
                    rule_id="PREPAID_FULL_CANCEL",
                    doc="05_cancellation_policy.md",
                    section="5.1",
                )
            )
            review_code = _apply_manual_review_guards(
                conn,
                customer_id=order["customer_id"],
                ledger_date=ledger_date,
                refundable_amount_paise=amount_paise,
                applied_rules=applied_rules,
            )
            return EligibilityResult(
                decision="manual_review" if review_code else "eligible",
                kind="cancel_and_refund",
                reason_code=review_code or "ELIGIBLE_CANCEL_IN_TRANSIT",
                days_since_delivery=days_since_delivery,
                original_amount_paise=amount_paise,
                restocking_fee_paise=0,
                refundable_amount_paise=amount_paise,
                refund_destination=destination,
                applied_rules=applied_rules,
            )

        # Shipped order without an InTransit shipment is not covered by policy -> escalate.
        return EligibilityResult(
            decision="manual_review",
            kind=None,
            reason_code="NOT_COVERED_ESCALATE",
            days_since_delivery=days_since_delivery,
            original_amount_paise=amount_paise,
            restocking_fee_paise=0,
            refundable_amount_paise=0,
            refund_destination=destination,
            applied_rules=[],
        )

    # 3. Any status other than Delivered (e.g. unrefunded Cancelled) is not covered -> escalate.
    if order["status"] != "Delivered" or days_since_delivery is None or days_since_delivery < 0:
        return EligibilityResult(
            decision="manual_review",
            kind=None,
            reason_code="NOT_COVERED_ESCALATE",
            days_since_delivery=days_since_delivery,
            original_amount_paise=amount_paise,
            restocking_fee_paise=0,
            refundable_amount_paise=0,
            refund_destination=destination,
            applied_rules=[],
        )

    # 4. Delivered orders: verified defective path overrides condition checks.
    is_defective = bool(order["is_defective"])
    is_hygiene_opened = bool(order["is_hygiene"]) and bool(order["is_opened"])
    packaging_missing = not bool(order["has_original_packaging"])
    tier = order["customer_tier"]

    if is_defective:
        applied_rules.extend(
            [
                AppliedRule(rule_id="DEFECT_30_DAY", doc="02_refund_addendum_2026.md", section="2.5"),
                AppliedRule(rule_id="DEFECT_ZERO_FEE", doc="10_damaged_product_policy.md", section="10.2"),
                AppliedRule(rule_id="DEFECT_WARRANTY_COVER", doc="04_warranty_policy.md", section="4.2"),
            ]
        )
        if days_since_delivery > 30:
            return EligibilityResult(
                decision="ineligible",
                kind=None,
                reason_code="DEFECT_WINDOW_EXPIRED",
                days_since_delivery=days_since_delivery,
                original_amount_paise=amount_paise,
                restocking_fee_paise=0,
                refundable_amount_paise=0,
                refund_destination=destination,
                applied_rules=applied_rules,
            )
        fee_paise = 0
        default_reason = "ELIGIBLE_DEFECTIVE"
    else:
        # Non-defective condition blocks.
        if is_hygiene_opened:
            return EligibilityResult(
                decision="ineligible",
                kind=None,
                reason_code="HYGIENE_OPENED",
                days_since_delivery=days_since_delivery,
                original_amount_paise=amount_paise,
                restocking_fee_paise=0,
                refundable_amount_paise=0,
                refund_destination=destination,
                applied_rules=[
                    AppliedRule(
                        rule_id="HYGIENE_BLOCK",
                        doc="07_return_condition_policy.md",
                        section="7.2",
                    )
                ],
            )
        if packaging_missing:
            return EligibilityResult(
                decision="ineligible",
                kind=None,
                reason_code="MISSING_PACKAGING",
                days_since_delivery=days_since_delivery,
                original_amount_paise=amount_paise,
                restocking_fee_paise=0,
                refundable_amount_paise=0,
                refund_destination=destination,
                applied_rules=[
                    AppliedRule(
                        rule_id="PACKAGING_BLOCK",
                        doc="07_return_condition_policy.md",
                        section="7.1",
                    )
                ],
            )

        # Tier-specific return windows and fee bands (2026 addendum).
        if tier == "Enterprise":
            applied_rules.append(
                AppliedRule(
                    rule_id="ENTERPRISE_30_DAY_ZERO_FEE",
                    doc="02_refund_addendum_2026.md",
                    section="2.2",
                )
            )
            if days_since_delivery > 30:
                return EligibilityResult(
                    decision="ineligible",
                    kind=None,
                    reason_code="WINDOW_EXPIRED",
                    days_since_delivery=days_since_delivery,
                    original_amount_paise=amount_paise,
                    restocking_fee_paise=0,
                    refundable_amount_paise=0,
                    refund_destination=destination,
                    applied_rules=applied_rules,
                )
            fee_paise = 0
            default_reason = "ELIGIBLE_ENTERPRISE"
        elif tier in ("Standard", "Plus"):
            applied_rules.append(
                AppliedRule(
                    rule_id="STANDARD_PLUS_14_DAY",
                    doc="02_refund_addendum_2026.md",
                    section="2.3",
                )
            )
            if days_since_delivery > 14:
                return EligibilityResult(
                    decision="ineligible",
                    kind=None,
                    reason_code="WINDOW_EXPIRED",
                    days_since_delivery=days_since_delivery,
                    original_amount_paise=amount_paise,
                    restocking_fee_paise=0,
                    refundable_amount_paise=0,
                    refund_destination=destination,
                    applied_rules=applied_rules,
                )
            applied_rules.append(
                AppliedRule(
                    rule_id="STANDARD_PLUS_FEE_BAND",
                    doc="02_refund_addendum_2026.md",
                    section="2.4",
                )
            )
            if days_since_delivery <= 9:
                fee_paise = 0
                default_reason = "ELIGIBLE_NO_FEE"
            else:
                fee_paise = calculate_percentage_fee_paise(amount_paise, 15)
                default_reason = "ELIGIBLE_WITH_FEE"
        else:
            return EligibilityResult(
                decision="manual_review",
                kind=None,
                reason_code="NOT_COVERED_ESCALATE",
                days_since_delivery=days_since_delivery,
                original_amount_paise=amount_paise,
                restocking_fee_paise=0,
                refundable_amount_paise=0,
                refund_destination=destination,
                applied_rules=[],
            )

    if order["payment_method"] == "COD":
        applied_rules.append(
            AppliedRule(
                rule_id="COD_REFUND_METHOD",
                doc="09_regional_exceptions.md",
                section="9.2",
            )
        )

    refundable_amount_paise = amount_paise - fee_paise
    review_code = _apply_manual_review_guards(
        conn,
        customer_id=order["customer_id"],
        ledger_date=ledger_date,
        refundable_amount_paise=refundable_amount_paise,
        applied_rules=applied_rules,
    )
    return EligibilityResult(
        decision="manual_review" if review_code else "eligible",
        kind="return_refund",
        reason_code=review_code or default_reason,
        days_since_delivery=days_since_delivery,
        original_amount_paise=amount_paise,
        restocking_fee_paise=fee_paise,
        refundable_amount_paise=refundable_amount_paise,
        refund_destination=destination,
        applied_rules=applied_rules,
    )


def evaluate_eligibility(db: Database, order_id: str) -> EligibilityResult:
    """Read ledger_date and order facts from SQLite and evaluate refund eligibility."""
    with db.connection() as conn:
        ledger_date = db.get_ledger_date(conn)
        return evaluate_eligibility_with_conn(conn, order_id, ledger_date)
