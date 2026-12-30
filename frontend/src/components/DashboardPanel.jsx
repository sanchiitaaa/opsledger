import { useState } from "react";
import { formatPaise } from "../api.js";

function statusPillClass(status) {
  switch (status) {
    case "Refunded":
    case "Processed":
    case "Completed":
      return "bg-emerald-500/15 text-emerald-300 border-emerald-500/40";
    case "PendingReview":
    case "Escalated":
      return "bg-amber-500/20 text-amber-200 border-amber-400/50";
    case "Failed":
    case "Cancelled":
      return "bg-rose-500/15 text-rose-300 border-rose-500/40";
    case "Shipped":
    case "InTransit":
      return "bg-sky-500/15 text-sky-300 border-sky-500/40";
    default:
      return "bg-slate-800 text-slate-300 border-slate-700";
  }
}

export function DashboardPanel({ dashboard, loading, slowLoad, error, onRetry }) {
  const [tab, setTab] = useState("orders");

  const orders = dashboard?.orders || [];
  const refunds = dashboard?.refunds || [];
  const escalations = dashboard?.escalations || [];
  const shipmentsByOrder = Object.fromEntries(
    (dashboard?.shipments || []).map((s) => [s.order_id, s])
  );
  const customersById = Object.fromEntries(
    (dashboard?.customers || []).map((c) => [c.id, c])
  );

  return (
    <aside className="flex h-full min-h-[24rem] flex-col rounded-xl border border-slate-800 bg-slate-900/70">
      <div className="flex items-center justify-between border-b border-slate-800 px-3 py-2">
        <div className="flex gap-1.5" role="tablist" aria-label="Database records">
          <button
            type="button"
            role="tab"
            aria-selected={tab === "orders"}
            onClick={() => setTab("orders")}
            className={`rounded-lg px-3 py-1.5 text-xs font-semibold transition ${
              tab === "orders"
                ? "bg-sky-600 text-white"
                : "bg-slate-800/80 text-slate-300 hover:bg-slate-800"
            }`}
          >
            Orders ({orders.length})
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={tab === "refunds"}
            onClick={() => setTab("refunds")}
            className={`rounded-lg px-3 py-1.5 text-xs font-semibold transition ${
              tab === "refunds"
                ? "bg-sky-600 text-white"
                : "bg-slate-800/80 text-slate-300 hover:bg-slate-800"
            }`}
          >
            Refunds ({refunds.length})
          </button>
        </div>
        <span className="text-[11px] text-slate-400">Read-only</span>
      </div>

      {loading && !dashboard && (
        <div className="flex flex-1 flex-col items-center justify-center p-6 text-center text-sm text-slate-400">
          <div className="h-5 w-5 animate-spin rounded-full border-2 border-sky-400 border-t-transparent" />
          <div className="mt-2">Loading ledger state...</div>
          {slowLoad && (
            <div className="mt-1 text-xs text-amber-300">
              Server waking up — free-tier instances can take up to a minute on first load.
            </div>
          )}
        </div>
      )}

      {error && !dashboard && (
        <div className="m-3 rounded-lg border border-rose-500/40 bg-rose-500/10 p-3 text-xs text-rose-200">
          <div className="font-semibold">Unable to load dashboard</div>
          <div className="mt-1">{error}</div>
          <button
            type="button"
            onClick={onRetry}
            className="mt-2 rounded bg-rose-600 px-2.5 py-1 font-medium text-white hover:bg-rose-500"
          >
            Retry
          </button>
        </div>
      )}

      {dashboard && (
        <div className="flex-1 space-y-3 overflow-y-auto p-3">
          {tab === "orders" && (
            <div className="space-y-2">
              {orders.length === 0 ? (
                <div className="rounded-lg border border-slate-800 p-4 text-center text-xs text-slate-400">
                  No orders found.
                </div>
              ) : (
                orders.map((ord) => {
                  const ship = shipmentsByOrder[ord.id];
                  const cust = customersById[ord.customer_id];
                  return (
                    <div
                      key={ord.id}
                      className="rounded-lg border border-slate-800 bg-slate-950/60 p-2.5 text-xs"
                    >
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <div className="flex items-center gap-2">
                          <span className="font-mono font-semibold text-white">{ord.id}</span>
                          {cust && (
                            <span className="rounded bg-slate-800 px-1.5 py-0.5 text-[10px] text-slate-300">
                              {cust.tier}
                            </span>
                          )}
                          {ord.is_defective && (
                            <span className="rounded bg-rose-500/20 px-1.5 py-0.5 text-[10px] text-rose-200">
                              Defective
                            </span>
                          )}
                        </div>
                        <span className={`rounded border px-1.5 py-0.5 text-[10px] font-semibold ${statusPillClass(ord.status)}`}>
                          {ord.status}
                        </span>
                      </div>
                      <div className="mt-1 text-slate-300">{ord.item_name}</div>
                      <div className="mt-1.5 flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px] text-slate-400">
                        <span className="font-mono text-slate-200">{formatPaise(ord.amount_paise)}</span>
                        <span>{ord.payment_method}</span>
                        {ord.delivered_date && <span>Delivered {ord.delivered_date}</span>}
                        {ship && (
                          <span className={`rounded border px-1 py-0.2 text-[10px] ${statusPillClass(ship.status)}`}>
                            Ship: {ship.status}
                          </span>
                        )}
                      </div>
                    </div>
                  );
                })
              )}
            </div>
          )}

          {tab === "refunds" && (
            <div className="space-y-3">
              <div className="space-y-2">
                {refunds.length === 0 ? (
                  <div className="rounded-lg border border-slate-800 p-4 text-center text-xs text-slate-400">
                    No refunds recorded.
                  </div>
                ) : (
                  refunds.map((ref) => {
                    const isPendingReview = ref.status === "PendingReview";
                    return (
                      <div
                        key={ref.id}
                        className={`rounded-lg border p-2.5 text-xs ${
                          isPendingReview
                            ? "border-amber-400/70 bg-amber-500/10"
                            : "border-slate-800 bg-slate-950/60"
                        }`}
                      >
                        <div className="flex flex-wrap items-center justify-between gap-2">
                          <div className="flex items-center gap-2">
                            <span className="font-mono font-semibold text-white">{ref.order_id}</span>
                            <span className="font-mono text-[10px] text-slate-400">{ref.id}</span>
                          </div>
                          <span className={`rounded border px-1.5 py-0.5 text-[10px] font-semibold ${statusPillClass(ref.status)}`}>
                            {ref.status}
                          </span>
                        </div>
                        <div className="mt-1.5 flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px] text-slate-300">
                          <span className="font-mono font-semibold text-slate-100">
                            {formatPaise(ref.amount_paise)}
                          </span>
                          <span>Fee: {formatPaise(ref.restocking_fee_paise)}</span>
                        </div>
                      </div>
                    );
                  })
                )}
              </div>

              <div className="border-t border-slate-800 pt-3">
                <div className="mb-2 text-xs font-semibold text-slate-200">
                  Escalations ({escalations.length})
                </div>
                {escalations.length === 0 ? (
                  <div className="rounded-lg border border-slate-800 bg-slate-950/40 p-3 text-xs text-slate-400">
                    No escalations.
                  </div>
                ) : (
                  <div className="space-y-2">
                    {escalations.map((esc) => (
                      <div
                        key={esc.id}
                        className="rounded-lg border border-amber-500/50 bg-amber-500/10 p-2.5 text-xs text-amber-100"
                      >
                        <div className="flex flex-wrap items-center justify-between gap-1">
                          <span className="font-mono font-semibold text-amber-200">{esc.id}</span>
                          <span className="rounded bg-amber-500/20 px-1.5 py-0.5 text-[10px] font-semibold text-amber-200">
                            {esc.reason}
                          </span>
                        </div>
                        {esc.order_id && (
                          <div className="mt-1 font-mono text-[11px] text-amber-300">
                            Order: {esc.order_id}
                          </div>
                        )}
                        <div className="mt-1 whitespace-pre-wrap text-[11px] text-amber-100/90">
                          {esc.detail}
                        </div>
                      </div>
                    ))}
                  </div>
                )}
              </div>
            </div>
          )}
        </div>
      )}
    </aside>
  );
}
