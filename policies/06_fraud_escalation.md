---
doc: 06_fraud_escalation.md
effective_date: 2025-02-01
---

# Fraud Review and Escalation Policy

## Section 6.1 - High-Value Refund Review
Any refund whose net refundable amount is strictly greater than Rs 25,000 (2,500,000 paise) requires manual review and cannot be executed automatically. Refunds of exactly Rs 25,000 or less may proceed to standard human-approval execution if no other review guard triggers.

## Section 6.2 - Refund Velocity Limit
If a customer already has more than 3 Processed refunds in the last 30 calendar days relative to the system ledger date (inclusive of days 0 through 30), any new refund request for that customer must route to manual review. Customers with 3 or fewer Processed refunds in that 30-day window are not blocked by the velocity rule.

## Section 6.3 - Manual Review Hold Process
Orders placed under PendingReview, Escalated, Executing, or ShipmentCancelled status are treated as under review and are ineligible for additional refund requests. Operations found incomplete after a service restart are checked against the external payment ledger: confirmed payouts are finalized as Completed, while missing transactions create a PendingReview refund and an escalation record.
