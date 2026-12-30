/**
 * Formatting helpers and API client for OpsLedger (same-origin /api calls).
 * Never recomputes fees or net refund amounts on the client.
 */

export function formatPaise(paise) {
  if (typeof paise !== "number" || Number.isNaN(paise)) return "—";
  const sign = paise < 0 ? "-" : "";
  const abs = Math.abs(Math.trunc(paise));
  const rupees = Math.floor(abs / 100);
  const rem = String(abs % 100).padStart(2, "0");
  return `${sign}₹${rupees.toLocaleString("en-IN")}.${rem}`;
}

export function formatDestination(dest) {
  if (dest === "original_payment_source") return "Original payment source";
  if (dest === "upi_or_store_credit") return "UPI or store credit";
  return dest || "—";
}

export function formatKind(kind) {
  if (kind === "cancel_and_refund") return "Cancel shipment & refund";
  if (kind === "return_refund") return "Return & refund";
  return kind || "—";
}

async function parseJsonSafe(resp) {
  const text = await resp.text();
  if (!text) return null;
  try {
    return JSON.parse(text);
  } catch {
    return null;
  }
}

export class ApiClientError extends Error {
  constructor(message, { status = 0, code = "NETWORK_ERROR", isNetwork = false } = {}) {
    super(message);
    this.status = status;
    this.code = code;
    this.isNetwork = isNetwork;
  }
}

async function request(path, options = {}) {
  let resp;
  try {
    resp = await fetch(path, {
      headers: { "Content-Type": "application/json", ...(options.headers || {}) },
      ...options,
    });
  } catch (err) {
    throw new ApiClientError(
      err?.message || "Network error contacting the server.",
      { isNetwork: true, code: "NETWORK_ERROR" }
    );
  }
  const data = await parseJsonSafe(resp);
  if (!resp.ok) {
    const apiErr = data?.error;
    throw new ApiClientError(
      apiErr?.message || `Request failed with HTTP ${resp.status}.`,
      {
        status: resp.status,
        code: apiErr?.code || `HTTP_${resp.status}`,
        isNetwork: false,
      }
    );
  }
  return data;
}

export function fetchDashboard() {
  return request("/api/dashboard", { method: "GET" });
}

export function sendChat({ sessionId, message, chaosMode }) {
  return request("/api/chat", {
    method: "POST",
    body: JSON.stringify({
      session_id: sessionId || null,
      message,
      chaos_mode: Boolean(chaosMode),
    }),
  });
}

export function approveRefund({ sessionId, actionId, idempotencyKey, chaosMode }) {
  return request("/api/approve-refund", {
    method: "POST",
    body: JSON.stringify({
      session_id: sessionId,
      action_id: actionId,
      idempotency_key: idempotencyKey,
      chaos_mode: Boolean(chaosMode),
    }),
  });
}

export function cancelAction({ sessionId, actionId }) {
  return request("/api/cancel-action", {
    method: "POST",
    body: JSON.stringify({
      session_id: sessionId,
      action_id: actionId,
    }),
  });
}

export function resetDatabase() {
  return request("/api/reset-db", { method: "POST" });
}
