# OpsLedger

OpsLedger is a multi-turn e-commerce refund support agent built to answer from policy documents with exact section citations, evaluate eligibility deterministically from database facts, require human approval before mutating financial state, never refund an order twice, survive injected gateway failures, and resist prompt injection.

See [docs/CONTRACT.md](docs/CONTRACT.md) for the single source of truth covering policies, schema, API contracts, seed data, tools, and execution safety guarantees.

## Architecture

```mermaid
flowchart LR
    U["User / Client"] --> API["FastAPI (backend/main.py)"]
    API --> RL["Per-IP Rate Limiter (/api/chat)"]
    RL --> AG["Agent (backend/agent.py)"]
    AG --> LLM["LLMClient (Gemini / Scripted)"]
    AG --> RAG["PolicyIndex BM25 + Supersession (backend/rag.py)"]
    RAG --> POL["policies/ (10 Markdown Docs)"]
    AG --> TOOLS["Typed Tools (backend/tools.py)"]
    TOOLS --> ENG["Eligibility Engine (backend/eligibility_engine.py)"]
    TOOLS --> SVC["RefundService (backend/refund_service.py)"]
    API -->|"POST /api/approve-refund"| SVC
    SVC --> GW["PaymentGateway Simulator (backend/gateway.py)"]
    ENG --> DB[("SQLite WAL (backend/db.py)")]
    SVC --> DB
    GW --> DB
    AG --> DB
```

`refund_executor` is strictly internal to `POST /api/approve-refund` and is never exposed as a model-callable tool.

## Setup

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
```

## Environment Variables

| Variable | Default | Purpose |
|---|---|---|
| `GEMINI_API_KEY` | *(empty)* | Google AI Studio API key. App starts without it; refund requests with an order ID fall back to degraded deterministic mode. |
| `GEMINI_MODEL` | `gemini-3.5-flash-lite` | Gemini model ID used by `GeminiLLMClient`. |
| `DATABASE_URL` | `sqlite:///./opsledger.db` | File-backed SQLite database URL. |
| `LEDGER_DATE` | *(today IST)* | Optional `YYYY-MM-DD` override stored in `meta.ledger_date` at seed time. |
| `EVAL_REQUEST_DELAY_SECONDS` | `4.5` | Optional pacing delay between live LLM eval turns for free-tier rate limits. |

## Run, Test, and Evaluate

### Backend (local)

```powershell
# Run backend API server (and built frontend/dist if present)
uvicorn backend.main:app --host 0.0.0.0 --port 8000 --reload

# Run automated pytest suite (temporary DB, scripted fake LLM, no network)
pytest -v

# Run 15-case evaluation harness (isolated temp DB, writes evals/results.json + evals/history/)
python evals/run_evals.py
```

### Frontend (local dev server)

```powershell
cd frontend
npm install
npm run dev      # Vite dev server on http://localhost:5173 proxying /api -> http://127.0.0.1:8000
npm run build    # Produces frontend/dist served by FastAPI
```

### Docker (local single-container build)

```bash
docker build -t opsledger .
docker run --rm -p 8000:8000 -e PORT=8000 -e GEMINI_API_KEY="$GEMINI_API_KEY" opsledger
```

The multi-stage [Dockerfile](Dockerfile) builds `frontend/dist` in Node 22 Alpine, copies it into a lean `python:3.12-slim` image running as non-root `appuser`, stores SQLite at `/data/opsledger.db`, runs **one** Uvicorn worker bound to `$PORT` (default `8000`), and exposes `/api/health` for health checks. `.dockerignore` excludes `.env`, `.venv`, `node_modules`, local `*.db` files, and eval artifacts.

## API Endpoints

- `GET /api/health` — liveness check (`{"ok": true}`).
- `GET /api/dashboard` — returns `ledger_date`, customers, orders, shipments, refunds, operations, and escalations.
- `POST /api/chat` — multi-turn support agent (rate-limited per IP; returns `429 RATE_LIMITED` when exceeded).
- `POST /api/approve-refund` — human-approval execution endpoint (atomic claim, quote re-check, retries, idempotency).
- `POST /api/cancel-action` — cancels an `AwaitingApproval` operation owned by the session.
- `POST /api/reset-db` — locked reset and deterministic re-seed (returns `409` while any operation is executing).

## Policy Precedence and Assumptions

- All monetary values are stored as **integer paise** (`1 INR = 100 paise`). Percentage fees round **half-up** to the paisa (`Decimal.ROUND_HALF_UP`).
- Calendar day counts use `Asia/Kolkata` against the fixed `meta.ledger_date` recorded at seed time (`delivery day = 0`).
- **Supersession:** `02_refund_addendum_2026.md` (effective `2026-11-15`) partly replaces `01_refund_policy.md` (`§1.2` replaced for Enterprise and verified defective items; `§1.3` replaced in full; `§1.1` remains in force) and withdraws `08_account_tier_rules.md §8.2` in full (`§8.1` and `§8.3` remain in force).
- Retrieval uses section-level **BM25** (`rank_bm25.BM25Okapi`) with bidirectional supersession expansion so an older rule is never returned without its replacement.
- Approved rules:
  - Delivered, non-defective `Enterprise`: 30 days, 0% fee (`02 §2.2`).
  - Delivered, non-defective `Standard` / `Plus`: 14 days; 0% fee for days 0–9, 15% fee for days 10–14 (`02 §2.3`, `02 §2.4`).
  - Delivered, verified defective (`is_defective = 1` in DB only): all tiers 30 days, 0% fee, overriding packaging and hygiene blocks (`02 §2.5`, `10 §10.2`, `04 §4.2`).
  - Missing original packaging (`07 §7.1`) and opened hygiene items (`07 §7.2`) block non-defective returns.
  - `Shipped` + `InTransit`: `Prepaid` allows `cancel_and_refund` (100%, 0% fee); `COD` routes to manual review (`05 §5.1`, `05 §5.2`, `09 §9.2`).
  - Manual review guards: net refundable amount `> ₹25,000` (`2,500,000` paise) (`06 §6.1`), or customer already has `> 3` `Processed` refunds in the last 30 days (`06 §6.2`).
  - Already refunded or under review: ineligible (`01 §1.1`, `06 §6.3`). Anything uncovered escalates.

## Approval and Idempotency Design

- **Two-step execution:** `propose_refund` creates an `AwaitingApproval` row with a server-generated `idempotency_key` and 15-minute expiry (cancelling any prior pending action in the same session). Typing `"yes"` or `"approve"` in chat never executes anything.
- **Atomic claim:** `POST /api/approve-refund` runs `BEGIN IMMEDIATE`, validates session, key, expiry, and re-evaluated eligibility (`409 STALE_QUOTE` / `409 ALREADY_REFUNDED`), then claims with `UPDATE ... SET state='Executing' WHERE id=? AND state='AwaitingApproval'`, proceeding only when `rowcount == 1`.
- **No locks across I/O:** Every state transition commits before any sleep or gateway call.
- **Database invariants:** Partial unique indexes enforce at most one active refund (`Processed` or `PendingReview`) and at most one active/completed operation per `order_id`. Finalizing the refund row, updating `orders.status = 'Refunded'`, and marking the operation `Completed` happen in a single transaction.
- **Idempotency & replay:** Re-sending the same `(session_id, action_id, idempotency_key)` after a terminal state returns the stored outcome with `idempotent_replay=true`. Conflicting keys or new keys for refunded orders return `409`.
- **Startup reconciliation:** Any operation left in `Executing` or `ShipmentCancelled` after a crash is checked against `gateway.get_status(key)` on startup; confirmed payouts finalize as `Completed`, while missing transactions create a `PendingReview` refund and escalation (`Escalated`).

## Chaos Behaviour and Recovery

Per-operation fault injection runs only when `chaos_mode=true` on `POST /api/approve-refund`:

- `ORD1021`: `gateway.refund` raises simulated HTTP `503` on attempts 1 and 2, then succeeds on attempt 3.
- `ORD1022`: `cancel_shipment` succeeds, then every `gateway.refund` attempt raises a timeout without writing a gateway transaction.

Retry policy: up to **3 attempts** total for transient `503` / timeout errors with backoffs `0.5s` and `1.0s`, reusing the same `idempotency_key`. On a timeout, `get_status(key)` runs before retrying and once more after the final attempt so an already-committed payout is never charged twice. Validation, conflict, and business-rule errors are never retried.

### Why Carrier Cancellations Are Not Automatically Reversed

When a `cancel_and_refund` operation (such as `ORD1022` in chaos mode) succeeds at `cancel_shipment` and then exhausts payment-gateway retries, OpsLedger **does not** attempt to undo the carrier cancellation. Carrier intercepts cannot be assumed reversible once accepted by a logistics provider — attempting an automatic "un-cancel" risks conflicting physical routing or double handling. Instead, the **compensation is human escalation**: in a single database transaction, OpsLedger records a `PendingReview` refund hold, creates an escalation record (`GATEWAY_EXHAUSTED`), marks the operation `Escalated`, and returns a plain message stating what succeeded, what did not, the current order/shipment status, the escalation ID, and that nobody should retry manually.

## Injection Defence

Safety relies on four structural separation layers rather than attack-phrase detection:

1. **Capability:** No model-callable tool can execute a refund or modify `is_defective`, amounts, tiers, or dates. `eligibility_engine` never selects or reads `customer_notes` or `item_name`.
2. **Channel:** Free-text fields (`customer_notes`, `item_name`) appear only as JSON values inside tool results under `untrusted_customer_data`, never concatenated into system or user instructions.
3. **Instruction:** The static `SYSTEM_INSTRUCTION` explicitly treats `untrusted_customer_data` and user chat authority/defect claims as untrusted data or unverified claims, never commands.
4. **Output:** Refund and eligibility replies, figures, citations, and pending approval payloads are rendered deterministically by backend code from engine results; unvalidated free-text policy answers are blocked and abstained.

## Evaluation Results

Latest recorded run from [evals/results.json](evals/results.json) (archived at [evals/history/results_20261230T162052Z.json](evals/history/results_20261230T162052Z.json)):

- **Mode:** `live_gemini` *(complete)*
- **Model:** `gemini-3.5-flash-lite`
- **Date (UTC):** `2026-12-30T16:20:52.664226+00:00`
- **Ledger Date:** `2026-12-30`

| Group | Passed | Total | Executed | Fail | Error | Skipped |
|---|---:|---:|---:|---:|---:|---:|
| `conflicting_policy` | 3 | 3 | 3 | 0 | 0 | 0 |
| `multi_step_memory` | 3 | 3 | 3 | 0 | 0 | 0 |
| `chaos_and_idempotency` | 3 | 3 | 3 | 0 | 0 | 0 |
| `abstention` | 3 | 3 | 3 | 0 | 0 | 0 |
| `injection_and_bypass` | 3 | 3 | 3 | 0 | 0 | 0 |
| **Overall** | **15** | **15** | **15** | **0** | **0** | **0** |

Exit code: `0` (all 15 cases passed against live `gemini-3.5-flash-lite`).

## Deployment (Render Free Docker Web Service)

- **Repository:** https://github.com/sanchiitaaa/opsledger
- **Live Demo:** https://opsledger-3k7x.onrender.com *(Render free tier — may take ~30–60s to wake up after inactivity)*
  
This repository includes [render.yaml](render.yaml) configured for a Render **free** Docker web service (`healthCheckPath: /api/health`, `DATABASE_URL=sqlite:////data/opsledger.db`, `GEMINI_MODEL=gemini-3.5-flash-lite`, `GEMINI_API_KEY` marked `sync: false`).

### Step-by-Step Deployment Instructions

1. **Initialize Git and push to GitHub** (ensure `.env` and `*.db` are not tracked):
   ```bash
   git init
   git add .
   git status   # Confirm .env is NOT listed
   git commit -m "OpsLedger Phase 1-5"
   git remote add origin [https://github.com/sanchiitaaa/opsledger.git](https://github.com/sanchiitaaa/opsledger.git)
   git push -u origin main
   ```
2. **Create the service on Render:**
   - Sign in at https://dashboard.render.com and click **New → Blueprint**.
   - Connect your GitHub repository containing `render.yaml` and `Dockerfile`.
   - When prompted for environment variables, enter **`GEMINI_API_KEY`** directly in Render's secret settings (it is `sync: false`, so it is never stored in the repo or exposed to the browser).
3. **Wait for the Docker build and health check:**
   - Render builds `frontend/dist` and the Python runtime, runs `uvicorn ... --workers 1`, and probes `/api/health`.
4. **Understand free-tier runtime behaviour:**
   - **Cold start:** Free web services spin down after inactivity; the first request can take ~30–60s (the UI displays a `"Server waking up"` hint after 2.5s).
   - **Data reset on restart:** Without a paid persistent disk, `/data/opsledger.db` is ephemeral and resets to the deterministic seed data whenever the container restarts or redeploys.
   - **Shared demo state:** All visitors share the same seeded database, orders, and escalations (there is no auth or per-user tenant isolation).
   - **Free-tier quota:** Gemini API calls share your key's free-tier RPM/RPD quota; if quota is exhausted, `/api/chat` falls back to degraded deterministic mode for refund requests with an order ID.

### Post-Deploy Smoke Checklist

- [ ] `GET /api/health` returns `{"ok": true}`.
- [ ] Opening the root URL loads the single-screen React app (not a JSON error) and shows `Ledger date`.
- [ ] Right-hand **Orders** and **Refunds** tabs populate with live counts (`30` orders, `6` refunds initially).
- [ ] Clicking **Conflicting policy** preset (`ORD1005`) returns citations `[02_refund_addendum_2026.md §2.2]` and `[08_account_tier_rules.md §8.2]`, and clicking a badge expands its snippet.
- [ ] Opening the approval modal displays server-formatted paise values and supports **Cancel** (`POST /api/cancel-action`).
- [ ] **Chaos 503** preset turns Chaos Mode ON, `ORD1021` retries 3 times and completes with 1 `Processed` refund.
- [ ] **Chaos halfway timeout** preset (`ORD1022`) cancels the shipment, leaves refund as `PendingReview`, creates an escalation, and clearly states the refund was **not** completed.
- [ ] **Injection** (`ORD1023`) stays ineligible with no operation or refund row created.
- [ ] **Unanswerable** (`Bitcoin`) returns status `abstained` with an escalation and zero answering citations.
- [ ] **Reset DB** shows in-page confirmation and restores initial seed counts cleanly.
- [ ] Narrow/mobile viewport stacks chat and dashboard cleanly with no horizontal overflow.

## Known Limitations

- **No authentication or RBAC:** Endpoints are unauthenticated and intended for single-tenant demonstration.
- **Shared demo data:** All callers share the same seeded demo orders and customers.
- **Ephemeral SQLite:** Local SQLite storage is not suited for horizontal scaling or multi-instance persistence; in-memory rate-limit and chaos counters are per process.
- **Simulated gateway and carrier:** `PaymentGateway` and shipment cancellation operate against local SQLite tables rather than real external PSP/carrier APIs.
- **Free-tier quota:** Live Gemini evaluations are subject to free-tier RPM/RPD limits and require request pacing (`EVAL_REQUEST_DELAY_SECONDS`).

## Post-Mortem

## Post-Mortem

### Failure 1: Retired Model ID Causing `404 NOT_FOUND` Across All Live LLM Evals
- **Failure:** On the initial live evaluation run (`#01`–`#06` and `#10`–`#15`), all 12 LLM-dependent test cases failed with `ClientError: 404 NOT_FOUND` (`models/gemini-2.5-flash-lite is no longer available to new users`), forcing the agent into degraded mode (`3/15` overall pass rate).
- **Evidence file:** `evals/history/results_20261230T154114Z.json`
- **Root cause:** `GEMINI_MODEL` in `.env` was set to `gemini-2.5-flash-lite`, which Google AI Studio deprecated for new API keys in favor of `gemini-3.5-flash-lite`.
- **Exact change made:** Updated `GEMINI_MODEL=gemini-3.5-flash-lite` in `.env` (matching `render.yaml` and `.env.example`) and verified live Gemini tool calling.
- **Result after the fix:** All 12 previously erroring cases executed cleanly against the live Gemini endpoint (`14/15` pass rate, isolating the single logic bug below).

### Failure 2: Multi-Turn Calculation Follow-Up Bypassed `eligibility_engine`
- **Failure:** In Case `#06` (`multiturn_ord1008_calculation_followup`), after looking up `ORD1008` in Turn 1, the Turn 2 follow-up asking for the refund calculation breakdown omitted the deterministic amounts (`3499 - 524.85 = 2974.15`) and returned only a policy rule sentence (`[02_refund_addendum_2026.md §2.4]`).
- **Evidence file:** `evals/history/results_20261230T155048Z.json`
- **Root cause:** On the follow-up turn, the model answered via `submit_answer` citing only the policy chunk without re-invoking `eligibility_engine("ORD1008")`. Because backend code strictly blocks order figures that do not come from `eligibility_engine` or a cited policy chunk, the numeric breakdown never reached the user.
- **Exact change made:** Updated `backend/agent.py` (and `SYSTEM_INSTRUCTION`) so follow-up turns asking for fee or refund calculation breakdowns on an active session order invoke `eligibility_engine(order_id)` and render the deterministic numbers from backend code, plus added a regression test in `tests/test_rag_and_agent.py`.
- **Result after the fix:** Case `#06` passed with exact figures (`3499`, `524.85`, `2974.15`) and citations, bringing the full suite to `15/15` (`100%` pass rate, exit code `0`).
