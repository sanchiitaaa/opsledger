"""FastAPI application entrypoint for OpsLedger."""

from __future__ import annotations

import threading
import time
from collections import deque
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager

from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from backend.agent import OpsLedgerAgent
from backend.config import (
    CHAT_RATE_LIMIT_PER_MINUTE,
    POLICIES_DIR,
    Settings,
    load_settings,
)
from backend.db import Database
from backend.eligibility_engine import RULE_CITATION_MAP
from backend.gateway import PaymentGateway
from backend.llm import GeminiLLMClient, LLMClient
from backend.models import (
    ApiError,
    ApproveRefundRequest,
    ApproveRefundResponse,
    CancelActionRequest,
    CancelActionResponse,
    ChatRequest,
    ChatResponse,
    Customer,
    DashboardResponse,
    ErrorEnvelope,
    Escalation,
    HealthResponse,
    Order,
    Refund,
    RefundExecutorInput,
    RefundOperation,
    ResetDbResponse,
    Shipment,
)
from backend.rag import PolicyIndex
from backend.refund_service import RefundService, ServiceError
from backend.seed import seed_database
from backend.tools import refund_executor


class _SlidingWindowRateLimiter:
    """Thread-safe per-IP sliding-window rate limiter for /api/chat."""

    def __init__(self, max_requests: int, window_seconds: float = 60.0) -> None:
        self._max_requests = max_requests
        self._window_seconds = window_seconds
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        cutoff = now - self._window_seconds
        with self._lock:
            bucket = self._hits.setdefault(key, deque())
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= self._max_requests:
                return False
            bucket.append(now)
            return True


def _error_response(status_code: int, code: str, message: str) -> JSONResponse:
    envelope = ErrorEnvelope(error=ApiError(code=code, message=message))
    return JSONResponse(status_code=status_code, content=envelope.model_dump())


def _http_status_to_code(status_code: int) -> str:
    return {
        404: "NOT_FOUND",
        409: "CONFLICT",
        422: "VALIDATION_ERROR",
        429: "RATE_LIMITED",
    }.get(status_code, "INTERNAL_ERROR")


def create_app(
    settings: Settings | None = None,
    *,
    llm_client: LLMClient | None = None,
    chat_rate_limit: int = CHAT_RATE_LIMIT_PER_MINUTE,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> FastAPI:
    """Create and configure the OpsLedger FastAPI application."""
    cfg = settings or load_settings()
    db = Database(cfg.db_path)
    gateway = PaymentGateway(db)
    refund_service = RefundService(
        db=db,
        gateway=gateway,
        ledger_date_override=cfg.ledger_date_override,
        sleep_fn=sleep_fn,
    )
    resolved_llm: LLMClient = llm_client or GeminiLLMClient(
        api_key=cfg.gemini_api_key,
        model=cfg.gemini_model,
    )
    rate_limiter = _SlidingWindowRateLimiter(max_requests=chat_rate_limit, window_seconds=60.0)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        db.initialize()
        seed_database(db, ledger_date=cfg.ledger_date_override, force=False)
        refund_service.reconcile_in_flight_operations()

        policy_index = PolicyIndex(POLICIES_DIR)
        policy_index.validate_rule_citations(RULE_CITATION_MAP)

        agent = OpsLedgerAgent(
            db=db,
            refund_service=refund_service,
            policy_index=policy_index,
            llm_client=resolved_llm,
        )

        app.state.db = db
        app.state.gateway = gateway
        app.state.refund_service = refund_service
        app.state.policy_index = policy_index
        app.state.agent = agent
        yield

    app = FastAPI(title="OpsLedger Backend", version="0.2.0", lifespan=lifespan)

    @app.exception_handler(ServiceError)
    async def handle_service_error(_request: Request, exc: ServiceError) -> JSONResponse:
        return _error_response(exc.status_code, exc.code, exc.message)

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(
        _request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        first = exc.errors()[0] if exc.errors() else {}
        loc = ".".join(str(part) for part in first.get("loc", []))
        msg = first.get("msg", "Invalid request payload.")
        detail = f"{loc}: {msg}" if loc else msg
        return _error_response(422, "VALIDATION_ERROR", detail)

    @app.exception_handler(StarletteHTTPException)
    async def handle_http_exception(
        _request: Request, exc: StarletteHTTPException
    ) -> JSONResponse:
        status_code = exc.status_code
        message = str(exc.detail) if exc.detail else "Request failed."
        return _error_response(status_code, _http_status_to_code(status_code), message)

    @app.exception_handler(Exception)
    async def handle_unexpected_error(_request: Request, _exc: Exception) -> JSONResponse:
        return _error_response(500, "INTERNAL_ERROR", "An internal server error occurred.")

    @app.get("/api/health", response_model=HealthResponse)
    def health() -> HealthResponse:
        return HealthResponse(ok=True)

    @app.post("/api/chat", response_model=ChatResponse)
    def chat(payload: ChatRequest, request: Request) -> ChatResponse:
        client_ip = request.client.host if request.client else "unknown"
        if not rate_limiter.allow(client_ip):
            raise ServiceError(
                429,
                "RATE_LIMITED",
                "Too many chat requests from this client. Please retry shortly.",
            )
        # chaos_mode is accepted by the API contract; Phase 3 wires fault injection.
        _ = payload.chaos_mode
        return request.app.state.agent.handle_message(payload.session_id, payload.message)

    @app.get("/api/dashboard", response_model=DashboardResponse)
    def dashboard() -> DashboardResponse:
        with db.connection() as conn:
            ledger_date = db.get_ledger_date(conn).isoformat()
            customers = [
                Customer(
                    id=r["id"],
                    name=r["name"],
                    email=r["email"],
                    tier=r["tier"],
                )
                for r in conn.execute("SELECT id, name, email, tier FROM customers ORDER BY id")
            ]
            orders = [
                Order(
                    id=r["id"],
                    customer_id=r["customer_id"],
                    item_name=r["item_name"],
                    category=r["category"],
                    amount_paise=int(r["amount_paise"]),
                    status=r["status"],
                    payment_method=r["payment_method"],
                    region=r["region"],
                    is_defective=bool(r["is_defective"]),
                    is_hygiene=bool(r["is_hygiene"]),
                    is_opened=bool(r["is_opened"]),
                    has_original_packaging=bool(r["has_original_packaging"]),
                    delivered_date=r["delivered_date"],
                    customer_notes=r["customer_notes"],
                )
                for r in conn.execute(
                    """
                    SELECT id, customer_id, item_name, category, amount_paise,
                           status, payment_method, region, is_defective, is_hygiene,
                           is_opened, has_original_packaging, delivered_date, customer_notes
                    FROM orders ORDER BY id
                    """
                )
            ]
            shipments = [
                Shipment(
                    id=r["id"],
                    order_id=r["order_id"],
                    carrier=r["carrier"],
                    tracking_number=r["tracking_number"],
                    status=r["status"],
                )
                for r in conn.execute(
                    "SELECT id, order_id, carrier, tracking_number, status FROM shipments ORDER BY id"
                )
            ]
            refunds = [
                Refund(
                    id=r["id"],
                    order_id=r["order_id"],
                    operation_id=r["operation_id"],
                    idempotency_key=r["idempotency_key"],
                    amount_paise=int(r["amount_paise"]),
                    restocking_fee_paise=int(r["restocking_fee_paise"]),
                    status=r["status"],
                    created_at=r["created_at"],
                )
                for r in conn.execute(
                    """
                    SELECT id, order_id, operation_id, idempotency_key,
                           amount_paise, restocking_fee_paise, status, created_at
                    FROM refunds ORDER BY created_at, id
                    """
                )
            ]
            operations = [
                RefundOperation(
                    id=r["id"],
                    session_id=r["session_id"],
                    order_id=r["order_id"],
                    kind=r["kind"],
                    idempotency_key=r["idempotency_key"],
                    amount_paise=int(r["amount_paise"]),
                    fee_paise=int(r["fee_paise"]),
                    state=r["state"],
                    attempts=int(r["attempts"]),
                    last_error=r["last_error"],
                    created_at=r["created_at"],
                    updated_at=r["updated_at"],
                    expires_at=r["expires_at"],
                )
                for r in conn.execute(
                    """
                    SELECT id, session_id, order_id, kind, idempotency_key,
                           amount_paise, fee_paise, state, attempts, last_error,
                           created_at, updated_at, expires_at
                    FROM refund_operations ORDER BY created_at, id
                    """
                )
            ]
            escalations = [
                Escalation(
                    id=r["id"],
                    session_id=r["session_id"],
                    order_id=r["order_id"],
                    reason=r["reason"],
                    detail=r["detail"],
                    created_at=r["created_at"],
                )
                for r in conn.execute(
                    """
                    SELECT id, session_id, order_id, reason, detail, created_at
                    FROM escalations ORDER BY created_at, id
                    """
                )
            ]
        return DashboardResponse(
            ledger_date=ledger_date,
            customers=customers,
            orders=orders,
            shipments=shipments,
            refunds=refunds,
            operations=operations,
            escalations=escalations,
        )

    @app.post("/api/approve-refund", response_model=ApproveRefundResponse)
    def approve_refund(payload: ApproveRefundRequest) -> ApproveRefundResponse:
        return refund_executor(
            refund_service,
            RefundExecutorInput(
                session_id=payload.session_id,
                action_id=payload.action_id,
                idempotency_key=payload.idempotency_key,
                chaos_mode=payload.chaos_mode,
            ),
        )

    @app.post("/api/cancel-action", response_model=CancelActionResponse)
    def cancel_action(payload: CancelActionRequest) -> CancelActionResponse:
        refund_service.cancel_action(payload.session_id, payload.action_id)
        return CancelActionResponse(ok=True)

    @app.post("/api/reset-db", response_model=ResetDbResponse)
    def reset_db() -> ResetDbResponse:
        ledger_date = refund_service.reset_database()
        return ResetDbResponse(ok=True, ledger_date=ledger_date.isoformat())

    # Serve built frontend/dist AFTER all /api routes are registered.
    dist_dir = Path(__file__).resolve().parent.parent / "frontend" / "dist"
    if dist_dir.is_dir():
        assets_dir = dist_dir / "assets"
        if assets_dir.is_dir():
            app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

        @app.get("/", include_in_schema=False)
        def serve_index() -> FileResponse:
            return FileResponse(str(dist_dir / "index.html"))

        @app.get("/{full_path:path}", include_in_schema=False)
        def serve_spa(full_path: str) -> FileResponse:
            if full_path.startswith("api/"):
                raise ServiceError(404, "NOT_FOUND", "API endpoint not found.")
            candidate = (dist_dir / full_path).resolve()
            if candidate.is_file() and str(candidate).startswith(str(dist_dir.resolve())):
                return FileResponse(str(candidate))
            return FileResponse(str(dist_dir / "index.html"))

    return app


app = create_app()
