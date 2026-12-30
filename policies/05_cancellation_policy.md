---
doc: 05_cancellation_policy.md
effective_date: 2025-04-15
---

# Cancellation Policy

## Section 5.1 - Cancel Before Delivery (Prepaid)
Orders cancelled before delivery are eligible for a 100% refund with a 0% restocking fee when the payment method is Prepaid. Refunds for cancelled Prepaid orders are returned to the original payment source once cancellation is confirmed and approved by a human reviewer.

## Section 5.2 - In-Transit Carrier Intercept
When an order has status Shipped and its shipment status is InTransit, support attempts a carrier intercept (`cancel_and_refund`). Prepaid in-transit orders are eligible for a full refund (100%, 0% fee) subject to high-value and velocity manual-review guards, with shipment cancellation committed before refund payout. Cash on Delivery (COD) in-transit orders cannot be auto-refunded and must go to manual review.
