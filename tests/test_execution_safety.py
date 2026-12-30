"""Execution safety, idempotency, concurrency, reconciliation, and API contract tests."""

from __future__ import annotations

import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

from backend.config import Settings, now_ist
from backend.db import Database
from backend.main import create_app
from backend.models import ProposeRefundInput
from backend.refund_service import RefundService
from backend.seed import seed_database
from backend.tools import propose_refund


def test_health_and_dashboard_seeded_counts(client: TestClient, fixed_date: date) -> None:
    health = client.get("/api/health")
    assert health.status_code == 200
    assert health.json() == {"ok": True}

    dash = client.get("/api/dashboard")
    assert dash.status_code == 200
    body = dash.json()
    assert body["ledger_date"] == fixed_date.isoformat()
    assert len(body["customers"]) == 10
    assert len(body["orders"]) == 30
    assert len(body["shipments"]) == 30
    assert len(body["refunds"]) == 6
    assert body["operations"] == []
    assert body["escalations"] == []


def test_extra_fields_forbidden_and_error_envelope(client: TestClient) -> None:
    resp = client.post(
        "/api/approve-refund",
        json={
            "session_id": "s1",
            "action_id": "a1",
            "idempotency_key": "k1",
            "unexpected": True,
        },
    )
    assert resp.status_code == 422
    data = resp.json()
    assert set(data.keys()) == {"error"}
    assert data["error"]["code"] == "VALIDATION_ERROR"


def test_execution_without_valid_pending_action_fails(client: TestClient) -> None:
    resp = client.post(
        "/api/approve-refund",
        json={
            "session_id": "sess-ghost",
            "action_id": "act-does-not-exist",
            "idempotency_key": "idem-missing",
        },
    )
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "ACTION_NOT_FOUND"


def test_double_approval_is_idempotent_and_creates_one_refund(client: TestClient) -> None:
    service: RefundService = client.app.state.refund_service
    db: Database = client.app.state.db

    proposed = propose_refund(service, ProposeRefundInput(order_id="ORD1002", session_id="sess-1"))
    assert proposed.pending_approval is not None
    pa = proposed.pending_approval
    assert pa.refundable_amount_paise == 424915
    assert pa.restocking_fee_paise == 74985

    payload = {
        "session_id": "sess-1",
        "action_id": pa.action_id,
        "idempotency_key": pa.idempotency_key,
    }
    first = client.post("/api/approve-refund", json=payload)
    assert first.status_code == 200
    assert first.json()["status"] == "completed"
    assert first.json()["idempotent_replay"] is False
    assert first.json()["refund"]["amount_paise"] == 424915

    second = client.post("/api/approve-refund", json=payload)
    assert second.status_code == 200
    assert second.json()["status"] == "completed"
    assert second.json()["idempotent_replay"] is True
    assert second.json()["refund"]["id"] == first.json()["refund"]["id"]

    with db.connection() as conn:
        refund_cnt = conn.execute(
            "SELECT COUNT(*) AS cnt FROM refunds WHERE order_id = 'ORD1002'"
        ).fetchone()["cnt"]
        gw_cnt = conn.execute(
            "SELECT COUNT(*) AS cnt FROM gateway_transactions WHERE order_id = 'ORD1002'"
        ).fetchone()["cnt"]
        order_status = conn.execute(
            "SELECT status FROM orders WHERE id = 'ORD1002'"
        ).fetchone()["status"]
    assert refund_cnt == 1
    assert gw_cnt == 1
    assert order_status == "Refunded"


def test_concurrent_thread_approvals_produce_exactly_one_refund(
    client: TestClient,
) -> None:
    service: RefundService = client.app.state.refund_service
    db: Database = client.app.state.db

    proposed = propose_refund(service, ProposeRefundInput(order_id="ORD1001", session_id="sess-conc"))
    assert proposed.pending_approval is not None
    pa = proposed.pending_approval

    barrier = threading.Barrier(2)

    def worker() -> tuple[int, dict]:
        barrier.wait()
        resp = client.post(
            "/api/approve-refund",
            json={
                "session_id": "sess-conc",
                "action_id": pa.action_id,
                "idempotency_key": pa.idempotency_key,
            },
        )
        return resp.status_code, resp.json()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _i: worker(), range(2)))

    # Exactly one execution runs to completion; the other replays or receives 409 IN_PROGRESS.
    statuses = [code for code, _ in results]
    assert 200 in statuses
    for code, body in results:
        if code == 409:
            assert body["error"]["code"] == "IN_PROGRESS"
        else:
            assert code == 200
            assert body["status"] == "completed"

    fresh_executions = [
        body for code, body in results if code == 200 and body["idempotent_replay"] is False
    ]
    assert len(fresh_executions) == 1

    with db.connection() as conn:
        refund_cnt = conn.execute(
            "SELECT COUNT(*) AS cnt FROM refunds WHERE order_id = 'ORD1001'"
        ).fetchone()["cnt"]
        gw_cnt = conn.execute(
            "SELECT COUNT(*) AS cnt FROM gateway_transactions WHERE order_id = 'ORD1001'"
        ).fetchone()["cnt"]
    assert refund_cnt == 1
    assert gw_cnt == 1


def test_stale_quote_rejected(client: TestClient, fixed_date: date) -> None:
    service: RefundService = client.app.state.refund_service
    db: Database = client.app.state.db

    proposed = propose_refund(service, ProposeRefundInput(order_id="ORD1001", session_id="sess-stale"))
    assert proposed.pending_approval is not None
    pa = proposed.pending_approval

    # Mutate order delivery date so it falls into the 15% restocking fee band.
    new_delivered = (fixed_date - timedelta(days=12)).isoformat()
    with db.transaction(immediate=True) as conn:
        conn.execute(
            "UPDATE orders SET delivered_date = ? WHERE id = 'ORD1001'",
            (new_delivered,),
        )

    resp = client.post(
        "/api/approve-refund",
        json={
            "session_id": "sess-stale",
            "action_id": pa.action_id,
            "idempotency_key": pa.idempotency_key,
        },
    )
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "STALE_QUOTE"

    with db.connection() as conn:
        gw_cnt = conn.execute("SELECT COUNT(*) AS cnt FROM gateway_transactions").fetchone()["cnt"]
        op_state = conn.execute(
            "SELECT state FROM refund_operations WHERE id = ?",
            (pa.action_id,),
        ).fetchone()["state"]
    assert gw_cnt == 0
    assert op_state == "Failed"


def test_expired_cancelled_and_wrong_session_actions_rejected(client: TestClient) -> None:
    service: RefundService = client.app.state.refund_service
    db: Database = client.app.state.db

    # Expired action
    p_exp = propose_refund(service, ProposeRefundInput(order_id="ORD1001", session_id="sess-exp"))
    pa_exp = p_exp.pending_approval
    assert pa_exp is not None
    past_iso = (now_ist() - timedelta(minutes=1)).isoformat()
    with db.transaction(immediate=True) as conn:
        conn.execute(
            "UPDATE refund_operations SET expires_at = ? WHERE id = ?",
            (past_iso, pa_exp.action_id),
        )
    exp_resp = client.post(
        "/api/approve-refund",
        json={
            "session_id": "sess-exp",
            "action_id": pa_exp.action_id,
            "idempotency_key": pa_exp.idempotency_key,
        },
    )
    assert exp_resp.status_code == 409
    assert exp_resp.json()["error"]["code"] == "ACTION_EXPIRED"

    # Cancelled action
    p_can = propose_refund(service, ProposeRefundInput(order_id="ORD1003", session_id="sess-can"))
    pa_can = p_can.pending_approval
    assert pa_can is not None
    cancel_resp = client.post(
        "/api/cancel-action",
        json={"session_id": "sess-can", "action_id": pa_can.action_id},
    )
    assert cancel_resp.status_code == 200
    assert cancel_resp.json() == {"ok": True}

    approve_cancelled = client.post(
        "/api/approve-refund",
        json={
            "session_id": "sess-can",
            "action_id": pa_can.action_id,
            "idempotency_key": pa_can.idempotency_key,
        },
    )
    assert approve_cancelled.status_code == 409
    assert approve_cancelled.json()["error"]["code"] == "ACTION_CANCELLED"

    # Wrong session (both approve and cancel)
    p_ws = propose_refund(service, ProposeRefundInput(order_id="ORD1004", session_id="sess-owner"))
    pa_ws = p_ws.pending_approval
    assert pa_ws is not None
    ws_approve = client.post(
        "/api/approve-refund",
        json={
            "session_id": "sess-attacker",
            "action_id": pa_ws.action_id,
            "idempotency_key": pa_ws.idempotency_key,
        },
    )
    assert ws_approve.status_code == 409
    assert ws_approve.json()["error"]["code"] in ("IDEMPOTENCY_KEY_CONFLICT", "SESSION_MISMATCH")

    ws_cancel = client.post(
        "/api/cancel-action",
        json={"session_id": "sess-attacker", "action_id": pa_ws.action_id},
    )
    assert ws_cancel.status_code == 409
    assert ws_cancel.json()["error"]["code"] == "SESSION_MISMATCH"


def test_key_reuse_and_new_key_for_refunded_order_conflict(client: TestClient) -> None:
    service: RefundService = client.app.state.refund_service

    p1 = propose_refund(service, ProposeRefundInput(order_id="ORD1001", session_id="sess-a"))
    p2 = propose_refund(service, ProposeRefundInput(order_id="ORD1001", session_id="sess-b"))
    assert p1.pending_approval is not None
    assert p2.pending_approval is not None
    pa1, pa2 = p1.pending_approval, p2.pending_approval

    # Approve p1 successfully.
    r1 = client.post(
        "/api/approve-refund",
        json={
            "session_id": "sess-a",
            "action_id": pa1.action_id,
            "idempotency_key": pa1.idempotency_key,
        },
    )
    assert r1.status_code == 200

    # Reuse pa1's key for a different action -> 409.
    r_conflict = client.post(
        "/api/approve-refund",
        json={
            "session_id": "sess-b",
            "action_id": pa2.action_id,
            "idempotency_key": pa1.idempotency_key,
        },
    )
    assert r_conflict.status_code == 409
    assert r_conflict.json()["error"]["code"] == "IDEMPOTENCY_KEY_CONFLICT"

    # Try pa2's own key for the now-refunded order -> 409 ALREADY_REFUNDED.
    r_already = client.post(
        "/api/approve-refund",
        json={
            "session_id": "sess-b",
            "action_id": pa2.action_id,
            "idempotency_key": pa2.idempotency_key,
        },
    )
    assert r_already.status_code == 409
    assert r_already.json()["error"]["code"] == "ALREADY_REFUNDED"


def test_propose_refund_cancels_previous_pending_in_same_session(client: TestClient) -> None:
    service: RefundService = client.app.state.refund_service
    db: Database = client.app.state.db

    first = propose_refund(service, ProposeRefundInput(order_id="ORD1001", session_id="sess-same"))
    second = propose_refund(service, ProposeRefundInput(order_id="ORD1003", session_id="sess-same"))
    assert first.pending_approval is not None
    assert second.pending_approval is not None

    with db.connection() as conn:
        s1 = conn.execute(
            "SELECT state FROM refund_operations WHERE id = ?",
            (first.pending_approval.action_id,),
        ).fetchone()["state"]
        s2 = conn.execute(
            "SELECT state FROM refund_operations WHERE id = ?",
            (second.pending_approval.action_id,),
        ).fetchone()["state"]
    assert s1 == "Cancelled"
    assert s2 == "AwaitingApproval"


def test_cancel_and_refund_flow_for_in_transit_prepaid(client: TestClient) -> None:
    service: RefundService = client.app.state.refund_service
    db: Database = client.app.state.db

    proposed = propose_refund(service, ProposeRefundInput(order_id="ORD1018", session_id="sess-ship"))
    assert proposed.pending_approval is not None
    pa = proposed.pending_approval
    assert pa.kind == "cancel_and_refund"

    resp = client.post(
        "/api/approve-refund",
        json={
            "session_id": "sess-ship",
            "action_id": pa.action_id,
            "idempotency_key": pa.idempotency_key,
        },
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "completed"

    with db.connection() as conn:
        ship_status = conn.execute(
            "SELECT status FROM shipments WHERE order_id = 'ORD1018'"
        ).fetchone()["status"]
        order_status = conn.execute(
            "SELECT status FROM orders WHERE id = 'ORD1018'"
        ).fetchone()["status"]
        op_state = conn.execute(
            "SELECT state FROM refund_operations WHERE id = ?",
            (pa.action_id,),
        ).fetchone()["state"]
    assert ship_status == "Cancelled"
    assert order_status == "Refunded"
    assert op_state == "Completed"


def test_startup_reconciliation_completes_when_gateway_has_tx(
    temp_settings: Settings,
    db: Database,
) -> None:
    now_iso = now_ist().isoformat()
    expires_iso = (now_ist() + timedelta(minutes=15)).isoformat()
    with db.transaction(immediate=True) as conn:
        conn.execute(
            "INSERT INTO sessions (id, state_json, updated_at) VALUES ('s-rec-ok', '{}', ?)",
            (now_iso,),
        )
        conn.execute(
            """
            INSERT INTO refund_operations (
                id, session_id, order_id, kind, idempotency_key, amount_paise, fee_paise,
                state, attempts, last_error, created_at, updated_at, expires_at
            ) VALUES ('act-rec-ok', 's-rec-ok', 'ORD1018', 'cancel_and_refund',
                      'idem-rec-ok', 279900, 0, 'ShipmentCancelled', 1, NULL, ?, ?, ?)
            """,
            (now_iso, now_iso, expires_iso),
        )
        conn.execute(
            "INSERT INTO gateway_transactions (idempotency_key, order_id, amount_paise, created_at) "
            "VALUES ('idem-rec-ok', 'ORD1018', 279900, ?)",
            (now_iso,),
        )

    # Restart app: lifespan should reconcile act-rec-ok -> Completed.
    with TestClient(create_app(temp_settings)):
        pass

    with db.connection() as conn:
        op_state = conn.execute(
            "SELECT state FROM refund_operations WHERE id = 'act-rec-ok'"
        ).fetchone()["state"]
        order_status = conn.execute(
            "SELECT status FROM orders WHERE id = 'ORD1018'"
        ).fetchone()["status"]
        ship_status = conn.execute(
            "SELECT status FROM shipments WHERE order_id = 'ORD1018'"
        ).fetchone()["status"]
        refund_status = conn.execute(
            "SELECT status FROM refunds WHERE idempotency_key = 'idem-rec-ok'"
        ).fetchone()["status"]
    assert op_state == "Completed"
    assert order_status == "Refunded"
    assert ship_status == "Cancelled"
    assert refund_status == "Processed"


def test_startup_reconciliation_escalates_when_gateway_missing_tx(
    temp_settings: Settings,
    db: Database,
) -> None:
    now_iso = now_ist().isoformat()
    expires_iso = (now_ist() + timedelta(minutes=15)).isoformat()
    with db.transaction(immediate=True) as conn:
        conn.execute(
            "INSERT INTO sessions (id, state_json, updated_at) VALUES ('s-rec-miss', '{}', ?)",
            (now_iso,),
        )
        conn.execute(
            """
            INSERT INTO refund_operations (
                id, session_id, order_id, kind, idempotency_key, amount_paise, fee_paise,
                state, attempts, last_error, created_at, updated_at, expires_at
            ) VALUES ('act-rec-miss', 's-rec-miss', 'ORD1021', 'return_refund',
                      'idem-rec-miss', 549900, 0, 'Executing', 1, NULL, ?, ?, ?)
            """,
            (now_iso, now_iso, expires_iso),
        )

    with TestClient(create_app(temp_settings)):
        pass

    with db.connection() as conn:
        op_state = conn.execute(
            "SELECT state FROM refund_operations WHERE id = 'act-rec-miss'"
        ).fetchone()["state"]
        refund_status = conn.execute(
            "SELECT status FROM refunds WHERE idempotency_key = 'idem-rec-miss'"
        ).fetchone()["status"]
        esc = conn.execute(
            "SELECT reason, order_id FROM escalations WHERE order_id = 'ORD1021'"
        ).fetchone()
    assert op_state == "Escalated"
    assert refund_status == "PendingReview"
    assert esc is not None
    assert esc["reason"] == "RECONCILIATION_REQUIRED"


def test_reset_db_blocked_while_executing_and_succeeds_when_idle(
    client: TestClient,
    fixed_date: date,
) -> None:
    db: Database = client.app.state.db
    now_iso = now_ist().isoformat()
    expires_iso = (now_ist() + timedelta(minutes=15)).isoformat()

    with db.transaction(immediate=True) as conn:
        conn.execute(
            "INSERT INTO sessions (id, state_json, updated_at) VALUES ('s-exec', '{}', ?)",
            (now_iso,),
        )
        conn.execute(
            """
            INSERT INTO refund_operations (
                id, session_id, order_id, kind, idempotency_key, amount_paise, fee_paise,
                state, attempts, last_error, created_at, updated_at, expires_at
            ) VALUES ('act-exec', 's-exec', 'ORD1001', 'return_refund',
                      'idem-exec', 249900, 0, 'Executing', 1, NULL, ?, ?, ?)
            """,
            (now_iso, now_iso, expires_iso),
        )

    blocked = client.post("/api/reset-db")
    assert blocked.status_code == 409
    assert blocked.json()["error"]["code"] == "OPERATION_EXECUTING"

    with db.transaction(immediate=True) as conn:
        conn.execute("UPDATE refund_operations SET state = 'Failed' WHERE id = 'act-exec'")

    reset = client.post("/api/reset-db")
    assert reset.status_code == 200
    assert reset.json() == {"ok": True, "ledger_date": fixed_date.isoformat()}
    assert client.get("/api/dashboard").json()["operations"] == []


def test_schema_constraints_and_seed_idempotency(db: Database, fixed_date: date) -> None:
    # Seed again without force -> stays identical.
    returned_date = seed_database(db, ledger_date=date(2030, 1, 1), force=False)
    assert returned_date == fixed_date

    # Enum CHECK constraint
    with pytest.raises(sqlite3.IntegrityError):
        with db.transaction(immediate=True) as conn:
            conn.execute(
                "INSERT INTO customers (id, name, email, tier) VALUES ('CX', 'Bad', 'bad@example.in', 'VIP')"
            )

    # Foreign key constraint
    with pytest.raises(sqlite3.IntegrityError):
        with db.transaction(immediate=True) as conn:
            conn.execute(
                """
                INSERT INTO shipments (id, order_id, carrier, tracking_number, status)
                VALUES ('SHP-BAD', 'NO-ORDER', 'Delhivery', 'TRK-BAD', 'InTransit')
                """
            )

    # Partial unique index: second active refund for ORD1017 rejected.
    with pytest.raises(sqlite3.IntegrityError):
        with db.transaction(immediate=True) as conn:
            conn.execute(
                """
                INSERT INTO refunds (id, order_id, operation_id, idempotency_key,
                                     amount_paise, restocking_fee_paise, status, created_at)
                VALUES ('REF-DUP', 'ORD1017', NULL, 'dup-key', 459900, 0, 'PendingReview', '2026-12-30T10:00:00+05:30')
                """
            )
