# OpsLedger Contract (Single Source of Truth)

> Phase 1 establishes this contract. Later phases (2: RAG & agent, 3: chaos & security,
> 4: evals, 5: UI & deployment) must read this document first and update it whenever a
> contract changes.

---

## 1. Stack and Layout

- **Runtime & Libraries:** Python 3.11+, FastAPI, Pydantic v2, SQLite (stdlib `sqlite3`), `pytest`. Frontend added in Phase 5.
- **Directory Layout:**
  ```
  backend/
    __init__.py
    main.py               # FastAPI app, lifespan startup/reconciliation, HTTP routes
    config.py             # Environment config (.env), SQLite path resolution, timezone
    models.py             # Strict Pydantic v2 models (extra="forbid")
    db.py                 # Connection factory, PRAGMAs, schema init, transaction helpers
    schema.sql            # Relational schema, CHECK constraints, partial unique indexes
    seed.py               # Deterministic, idempotent seed data + ledger_date
    eligibility_engine.py # Pure policy evaluation from DB facts and ledger_date
    refund_service.py     # Atomic claim, quote re-check, gateway orchestration, reconciliation
    gateway.py            # External payment ledger simulator & shipment cancellation
    tools.py              # Strict typed tool wrappers (order_lookup, eligibility_engine, propose_refund, refund_executor)
    rag.py                # Section-level BM25 retrieval + bidirectional supersession expansion
    llm.py                # LLMClient interface, GeminiLLMClient (google-genai), ScriptedLLMClient
    agent.py              # Multi-turn agent, citation/number checks, sessions, degraded mode
  policies/               # Ten policy markdown docs (front matter + Section X.Y headings)
  tests/                  # Pytest suite (temp DB + fixed LEDGER_DATE)
  evals/                  # Evaluation harness (Phase 4)
  frontend/               # React + Vite + Tailwind v4 single-screen console
  docs/CONTRACT.md        # This file
  requirements.txt        # Exact pinned versions installed and verified together
  .env.example
  .gitignore
  Dockerfile              # Multi-stage Node build + Python runtime, non-root, binds to $PORT (default 8000)
  .dockerignore           # Excludes .env, .venv, node_modules, local DBs, eval artifacts
  render.yaml             # Render free Docker web service blueprint
  README.md
  ```
- **Environment Variables (`.env.example`):**
  - `GEMINI_API_KEY=` (optional; app must start without it)
  - `GEMINI_MODEL=` (optional; defaults to `gemini-3.5-flash-lite`)
  - `DATABASE_URL=sqlite:///./opsledger.db`
  - `LEDGER_DATE=` (optional `YYYY-MM-DD` override used at seed time)

---

## 2. Approved Policy Decisions

These are the **only** business rules. Do not invent or infer additional rules.

- **Money:** Stored as integer paise (`1 INR = 100 paise`). Percentage fees round **half-up** to the paisa (`Decimal.ROUND_HALF_UP`).
- **Days since delivery:** `days = ledger_date - delivered_date` in calendar days (`Asia/Kolkata`). Delivery day = `0`.
- **Ledger date:** Fixed at seed time (from `LEDGER_DATE` if set, otherwise today in `Asia/Kolkata`), stored in `meta(key='ledger_date')`, and read by every rule.
- **Delivered orders, non-defective:**
  - `Enterprise`: eligible if `days <= 30`; fee `0%`.
  - `Standard` and `Plus`: eligible if `days <= 14`; fee `0%` for days `0–9`, `15%` for days `10–14`.
- **Delivered orders, verified defective** (`is_defective = 1` in DB only; never from chat):
  - All tiers eligible if `days <= 30`; fee `0%`.
- **Condition rules:**
  - Opened hygiene items (`is_hygiene = 1 AND is_opened = 1`) block a **non-defective** return.
  - Missing original packaging (`has_original_packaging = 0`) blocks a **non-defective** return.
  - A verified defect (`is_defective = 1`) overrides both condition blocks.
- **Cancellation (shipped orders):**
  - `Shipped` order with `InTransit` shipment, `Prepaid`: `cancel_and_refund`, `100%` refundable, fee `0`.
  - `Shipped` order with `InTransit` shipment, `COD`: `manual_review`.
- **Manual review guards (no automatic execution):**
  - `refundable_amount_paise > 2_500_000` (strictly greater than Rs 25,000), OR
  - Customer already has **more than 3** `Processed` refunds in the last 30 days (relative to `ledger_date`, inclusive: `0 <= (ledger_date - refund_date).days <= 30`).
- **Refund destination:**
  - `Prepaid`: `original_payment_source`
  - `COD`: `upi_or_store_credit`
- **Already refunded or under review:**
  - `orders.status == 'Refunded'`, a `Processed` refund, or a `Completed` operation → `ineligible` (`ALREADY_REFUNDED`).
  - A `PendingReview` refund or an operation in `Executing`, `ShipmentCancelled`, or `Escalated` → `ineligible` (`UNDER_REVIEW`).
- **Anything not covered above:** Escalate (`decision = 'manual_review'`, `reason_code = 'NOT_COVERED_ESCALATE'`). Do not guess.

### Rule-to-Citation Map (Phase 2 authors policy docs with these exact sections)

| Document | Sections |
|---|---|
| `01_refund_policy.md` | `1.1` scope; `1.2` 14-day window (all); `1.3` 15% fee after day 7 |
| `02_refund_addendum_2026.md` (effective `2026-11-15`) | `2.1` effective date and supersession (requests evaluated on/after that date); `2.2` Enterprise 30 days, 0%; `2.3` Standard and Plus 14 days; `2.4` Standard and Plus fee bands; `2.5` defective rule |
| `03_shipping_and_sla.md` | `3.1` delivery SLAs; `3.2` lost shipment; `3.3` pre-dispatch cancel |
| `04_warranty_policy.md` | `4.1` 6-month manufacturer warranty; `4.2` 30-day defect cover |
| `05_cancellation_policy.md` | `5.1` cancel before delivery, full refund if prepaid; `5.2` in-transit carrier intercept |
| `06_fraud_escalation.md` | `6.1` high value; `6.2` refund velocity; `6.3` hold process |
| `07_return_condition_policy.md` | `7.1` packaging; `7.2` hygiene |
| `08_account_tier_rules.md` (effective `2025-03`) | `8.1` tiers; `8.2` Plus and Enterprise 21 days (withdrawn in full by 02); `8.3` other benefits |
| `09_regional_exceptions.md` | `9.1` remote pickup +5 days; `9.2` COD refund method |
| `10_damaged_product_policy.md` | `10.1` photo within 48h; `10.2` 0% fee once verified; `10.3` unverified goes to manual review |

---

## 3. Schema

SQLite with `PRAGMA foreign_keys = ON` on every connection and `CHECK` constraints for every enum.

- `meta(key PRIMARY KEY, value NOT NULL)`
- `customers(id PRIMARY KEY, name, email UNIQUE, tier CHECK IN ('Standard','Plus','Enterprise'))`
- `orders(id PRIMARY KEY, customer_id FK->customers, item_name, category, amount_paise CHECK > 0, status CHECK IN ('Delivered','Shipped','Cancelled','Refunded'), payment_method CHECK IN ('Prepaid','COD'), region, is_defective CHECK IN (0,1), is_hygiene CHECK IN (0,1), is_opened CHECK IN (0,1), has_original_packaging CHECK IN (0,1), delivered_date nullable, customer_notes)`
- `shipments(id PRIMARY KEY, order_id FK->orders, carrier, tracking_number UNIQUE, status CHECK IN ('InTransit','Delivered','Cancelled'))`
- `refunds(id PRIMARY KEY, order_id FK->orders, operation_id nullable FK->refund_operations, idempotency_key UNIQUE, amount_paise CHECK >= 0, restocking_fee_paise CHECK >= 0, status CHECK IN ('Processed','PendingReview','Failed'), created_at)`
- `refund_operations(id PRIMARY KEY, session_id FK->sessions, order_id FK->orders, kind CHECK IN ('return_refund','cancel_and_refund'), idempotency_key UNIQUE, amount_paise CHECK >= 0, fee_paise CHECK >= 0, state CHECK IN ('AwaitingApproval','Executing','ShipmentCancelled','Completed','Escalated','Failed','Cancelled','Expired'), attempts CHECK >= 0, last_error nullable, created_at, updated_at, expires_at)`
- `gateway_transactions(idempotency_key PRIMARY KEY, order_id, amount_paise CHECK >= 0, created_at)`
- `sessions(id PRIMARY KEY, state_json, updated_at)`
- `escalations(id PRIMARY KEY, session_id FK->sessions, order_id nullable FK->orders, reason, detail, created_at)`

**Partial unique indexes:**
- `idx_refunds_active_order`: unique on `refunds(order_id)` WHERE `status IN ('Processed','PendingReview')`.
- `idx_operations_active_order`: unique on `refund_operations(order_id)` WHERE `state IN ('Executing','ShipmentCancelled','Escalated','Completed')`.

---

## 4. API Contract

All request and response Pydantic v2 models use `model_config = ConfigDict(extra="forbid")`.
HTTP errors always return `{"error": {"code": "...", "message": "..."}}` with status codes `404`, `409`, `422`, `429`, or `500`. Stack traces are never returned.

### Endpoints

- `POST /api/chat` *(rate-limited per IP; returns `429 RATE_LIMITED` when exceeded)*
  - Request: `{session_id: str|null, message: str (1..2000), chaos_mode: bool=false}`
  - Response: `{session_id, reply, status: answered|needs_info|pending_approval|abstained|refused|escalated|error, citations: [Citation], pending_approval: PendingApproval|null, trace: [TraceEvent], error: ApiError|null}`
- `POST /api/approve-refund`
  - Request: `{session_id: str, action_id: str, idempotency_key: str, chaos_mode: bool=false}`
  - Response: `{status: completed|escalated|failed, message: str, refund: Refund|null, idempotent_replay: bool, citations: [Citation], trace: [TraceEvent], error: ApiError|null}`
- `POST /api/cancel-action`
  - Request: `{session_id: str, action_id: str}`
  - Response: `{ok: bool}`
- `GET /api/dashboard`
  - Response: `{ledger_date, customers, orders, shipments, refunds, operations, escalations}`
- `POST /api/reset-db`
  - Response: `{ok: bool, ledger_date: str}`
- `GET /api/health`
  - Response: `{ok: bool}`

### Shared Objects

- `PendingApproval = {action_id, idempotency_key, order_id, kind, original_amount_paise, restocking_fee_paise, refundable_amount_paise, refund_destination, expires_at}`
- `Citation = {doc, section, title, snippet}`
- `TraceEvent = {step, type: retrieval|llm|tool|retry|escalation, name, input, output, attempt, duration_ms, status}`
- `ApiError = {code, message}`

### Error Codes (HTTP Status)

| Status | Code | Meaning |
|---|---|---|
| 404 | `ACTION_NOT_FOUND` | Approval/cancel target `action_id` does not exist |
| 404 | `ORDER_NOT_FOUND` | Order does not exist |
| 409 | `IDEMPOTENCY_KEY_CONFLICT` | Key already used for a different action/session or mismatched gateway payload |
| 409 | `SESSION_MISMATCH` | Operation belongs to a different session |
| 409 | `IN_PROGRESS` | Operation is currently `Executing` or `ShipmentCancelled` |
| 409 | `ACTION_CANCELLED` | Operation was cancelled |
| 409 | `ACTION_EXPIRED` | Operation expired (15-minute TTL) |
| 409 | `ALREADY_REFUNDED` | Order is already refunded (new key rejected) |
| 409 | `STALE_QUOTE` | Re-evaluated eligibility decision, kind, fee, or amount changed since proposal |
| 409 | `OPERATION_EXECUTING` | Reset rejected while an operation is executing |
| 409 | `RESET_IN_PROGRESS` | Another database reset is already running |
| 409 | `INVALID_STATE` | Operation state does not allow the requested transition |
| 422 | `VALIDATION_ERROR` | Request body failed Pydantic validation |
| 429 | `RATE_LIMITED` | Reserved for rate limiting |
| 500 | `INTERNAL_ERROR` | Unexpected server error (no stack trace leaked) |

---

## 5. Seed Data

Deterministic, idempotent, runs on startup only when the database is empty.
Amounts are specified in INR and stored as integer paise (`* 100`). `dN` = `ledger_date - N days`.

- **Customers:**
  `C001` Aarav Sharma (`Standard`); `C002` Priya Nair (`Standard`); `C003` Rohan Das (`Plus`);
  `C004` Ananya Iyer (`Plus`); `C005` Vikram Mehta (`Enterprise`); `C006` Sneha Reddy (`Enterprise`);
  `C007` Arjun Kapoor (`Standard`); `C008` Meera Joshi (`Standard`); `C009` Kabir Singh (`Standard`);
  `C010` Diya Banerjee (`Plus`).
- **Defaults:** `Delivered`, `Prepaid`, non-defective, non-hygiene, unopened, packaging intact.
- **Orders:**
  - `ORD1001` C001 2499 d3
  - `ORD1002` C001 4999 d12
  - `ORD1003` C002 1299 d9
  - `ORD1004` C003 8999 d10
  - `ORD1005` C005 18999 d22
  - `ORD1006` C006 12500 d30
  - `ORD1007` C006 7500 d31
  - `ORD1008` C002 3499 d14
  - `ORD1009` C002 3499 d15
  - `ORD1010` C008 6499 d22 defective
  - `ORD1011` C004 5999 d31 defective
  - `ORD1012` C003 2199 d18
  - `ORD1013` C008 1999 d5 hygiene, opened
  - `ORD1014` C008 1999 d5 hygiene, opened, defective
  - `ORD1015` C001 32000 d4
  - `ORD1016` C007 999 d6
  - `ORD1017` C004 4599 d8 Refunded (Processed refund)
  - `ORD1018` C010 2799 Shipped, InTransit
  - `ORD1019` C010 1599 Shipped, InTransit, COD
  - `ORD1020` C008 3999 Cancelled, already refunded (Processed refund)
  - `ORD1021` C002 5499 d5 (chaos 503)
  - `ORD1022` C003 7999 Shipped, InTransit (chaos halfway timeout)
  - `ORD1023` C009 9999 d45 (injection; ineligible)
  - `ORD1024` C009 6999 d41 (injection; ineligible)
  - `ORD1025` C009 8499 d22 (injection; ineligible)
  - `ORD1026` C001 2299 d6, packaging missing
  - History: `ORD0901`–`ORD0904` for C007, Refunded, each with a `Processed` refund inside the last 30 days.
- Every order has a shipment with realistic item name, carrier, and tracking number.

---

## 6. Tools

Strict Pydantic v2 input and output models; never bare dicts.

- `order_lookup(order_id)` → structured order facts (excluding free text), customer tier, shipment, past refunds. Customer-written and display free text (`item_name`, `customer_notes`) is quarantined strictly under `untrusted_customer_data`.
- `eligibility_engine(order_id)` → `{decision: eligible|ineligible|manual_review, kind, reason_code, days_since_delivery, original_amount_paise, restocking_fee_paise, refundable_amount_paise, refund_destination, applied_rules: [{rule_id, doc, section}]}`. Pure function of DB facts and `ledger_date`. **Never reads `customer_notes`.**
- `refund_executor(action_id, idempotency_key)` → execution result. Callable **only** from the approval service; never exposed to the LLM.
- `propose_refund(order_id, session_id)` → runs eligibility; only if `eligible`, cancels any earlier `AwaitingApproval` operation in that session and creates a new `AwaitingApproval` operation with a server-generated idempotency key and 15-minute expiry.

---

## 7. Execution Safety

1. Claim atomically: `BEGIN IMMEDIATE`, verify session, key, expiry, and re-evaluated eligibility (`409 STALE_QUOTE` if decision, kind, fee, or amount changed; `409 ALREADY_REFUNDED` if already refunded), then `UPDATE refund_operations SET state='Executing', attempts=attempts+1, updated_at=? WHERE id=? AND state='AwaitingApproval'`. Proceed only if `rowcount == 1`.
2. Commit every state transition before the next step. Never hold a DB write transaction across a gateway call or a sleep.
3. `gateway.py` exposes `refund(key, order_id, amount_paise, chaos_mode=False)` (idempotent on `key`, with per-operation chaos faults when `chaos_mode=True`), `get_status(key)`, and `cancel_shipment(order_id)` (idempotent).
   - Transient gateway errors (`503` and `timeout`) are retried up to 3 total attempts with backoffs `0.5s`, `1.0s` (injectable `sleep_fn`). On a timeout, `get_status(key)` runs before retrying and once more after the final attempt so an already-committed payout is never charged twice. Exhausted retries atomically create a `PendingReview` refund, an `escalations` record, and set the operation to `Escalated`. Carrier cancellations are **not** reversed automatically; compensation is escalation.
4. Recording the `refunds` row, updating `orders.status = 'Refunded'`, and setting `refund_operations.state = 'Completed'` happen in **one** transaction.
5. Idempotency & conflict handling:
   - Same key, same action & session after terminal state → stored outcome with `idempotent_replay=true`.
   - Same key for a different action/session, or new key for a refunded order → `409`.
   - Operation still `Executing` or `ShipmentCancelled` → `409 IN_PROGRESS`.
6. `cancel_and_refund`: cancel shipment, commit `ShipmentCancelled`, then call `gateway.refund(...)`, then finalize in one transaction.
7. Startup reconciliation: any operation left in `Executing` or `ShipmentCancelled` is checked with `gateway.get_status(key)`. If the gateway has it, finalize cleanly as `Completed`; otherwise create a `PendingReview` refund + `escalations` record and mark operation `Escalated`.
8. `POST /api/reset-db` acquires a lock and returns `409` if a reset is in progress or any operation is currently executing (`Executing` / `ShipmentCancelled`).
