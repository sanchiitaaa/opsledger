import { useEffect, useRef } from "react";
import { formatDestination, formatKind, formatPaise } from "../api.js";

export function ApprovalModal({
  pending,
  chaosMode,
  submitting,
  cancelling,
  errorMessage,
  isNetworkError,
  onConfirm,
  onCancel,
}) {
  const confirmRef = useRef(null);
  const cancelRef = useRef(null);

  useEffect(() => {
    confirmRef.current?.focus();
    const handleKeyDown = (e) => {
      if (e.key === "Escape" && !submitting && !cancelling) {
        e.preventDefault();
        onCancel();
      }
      if (e.key === "Tab") {
        const focusables = [confirmRef.current, cancelRef.current].filter(Boolean);
        if (focusables.length < 2) return;
        const first = focusables[0];
        const last = focusables[focusables.length - 1];
        if (e.shiftKey && document.activeElement === first) {
          e.preventDefault();
          last.focus();
        } else if (!e.shiftKey && document.activeElement === last) {
          e.preventDefault();
          first.focus();
        }
      }
    };
    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, [submitting, cancelling, onCancel]);

  if (!pending) return null;

  const isCancelAndRefund = pending.kind === "cancel_and_refund";

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/80 p-4 backdrop-blur-xs"
      role="dialog"
      aria-modal="true"
      aria-labelledby="approval-modal-title"
    >
      <div className="w-full max-w-lg rounded-xl border border-slate-700 bg-slate-900 p-5 shadow-2xl">
        <div className="flex items-start justify-between gap-3">
          <div>
            <h2 id="approval-modal-title" className="text-lg font-semibold text-white">
              Approve Refund Execution
            </h2>
            <p className="mt-0.5 text-xs text-slate-400">
              Review server-computed values before executing. Nothing has been changed yet.
            </p>
          </div>
          {chaosMode && (
            <span className="shrink-0 rounded-full border border-amber-400/60 bg-amber-500/20 px-2.5 py-0.5 text-[11px] font-semibold uppercase tracking-wide text-amber-200">
              Chaos ON
            </span>
          )}
        </div>

        {isCancelAndRefund && (
          <div className="mt-3 rounded-lg border border-amber-500/50 bg-amber-500/10 p-2.5 text-xs text-amber-200">
            This action will <strong>cancel the in-transit shipment</strong> first and then
            process the refund. Carrier cancellations are not automatically reversible.
          </div>
        )}

        <dl className="mt-4 divide-y divide-slate-800 rounded-lg border border-slate-800 bg-slate-950/60 text-sm">
          <div className="flex justify-between gap-4 px-3.5 py-2">
            <dt className="text-slate-400">Order ID</dt>
            <dd className="font-mono font-semibold text-white">{pending.order_id}</dd>
          </div>
          <div className="flex justify-between gap-4 px-3.5 py-2">
            <dt className="text-slate-400">Action type</dt>
            <dd className="font-medium text-slate-100">{formatKind(pending.kind)}</dd>
          </div>
          <div className="flex justify-between gap-4 px-3.5 py-2">
            <dt className="text-slate-400">Original amount</dt>
            <dd className="font-mono text-slate-100">
              {formatPaise(pending.original_amount_paise)}
            </dd>
          </div>
          <div className="flex justify-between gap-4 px-3.5 py-2">
            <dt className="text-slate-400">Restocking fee</dt>
            <dd className="font-mono text-slate-100">
              {formatPaise(pending.restocking_fee_paise)}
            </dd>
          </div>
          <div className="flex justify-between gap-4 px-3.5 py-2.5">
            <dt className="font-medium text-slate-200">Net refund</dt>
            <dd className="font-mono text-base font-bold text-emerald-400">
              {formatPaise(pending.refundable_amount_paise)}
            </dd>
          </div>
          <div className="flex justify-between gap-4 px-3.5 py-2">
            <dt className="text-slate-400">Refund destination</dt>
            <dd className="text-right text-slate-100">
              {formatDestination(pending.refund_destination)}
            </dd>
          </div>
          <div className="px-3.5 py-2">
            <dt className="text-xs text-slate-400">Idempotency key</dt>
            <dd className="mt-0.5 break-all font-mono text-xs text-sky-300">
              {pending.idempotency_key}
            </dd>
          </div>
        </dl>

        {submitting && (
          <div className="mt-3 flex items-center gap-2 rounded-lg border border-sky-500/40 bg-sky-500/10 p-2.5 text-xs text-sky-200">
            <span className="inline-block h-3 w-3 animate-spin rounded-full border-2 border-sky-300 border-t-transparent" />
            <span>
              Executing refund request... If Chaos Mode is on, transient 503/timeout retries
              (0.5s, 1.0s) may take a few seconds.
            </span>
          </div>
        )}

        {errorMessage && (
          <div className="mt-3 rounded-lg border border-rose-500/50 bg-rose-500/10 p-2.5 text-xs text-rose-200">
            <div className="font-semibold">
              {isNetworkError ? "Network interruption" : "Approval failed"}
            </div>
            <div className="mt-0.5">{errorMessage}</div>
            {isNetworkError && (
              <div className="mt-1 text-rose-300">
                Retrying will reuse the exact same action ID and idempotency key safely.
              </div>
            )}
          </div>
        )}

        <div className="mt-5 flex flex-wrap justify-end gap-2.5">
          <button
            ref={cancelRef}
            type="button"
            disabled={submitting || cancelling}
            onClick={onCancel}
            className="rounded-lg border border-slate-700 bg-slate-800 px-4 py-2 text-sm font-medium text-slate-200 hover:bg-slate-700 disabled:cursor-not-allowed disabled:opacity-50"
          >
            {cancelling ? "Cancelling..." : "Cancel"}
          </button>
          <button
            ref={confirmRef}
            type="button"
            disabled={submitting || cancelling}
            onClick={onConfirm}
            className="rounded-lg bg-emerald-600 px-4 py-2 text-sm font-semibold text-white hover:bg-emerald-500 disabled:cursor-not-allowed disabled:opacity-60"
          >
            {submitting ? "Processing..." : isNetworkError ? "Retry Confirm" : "Confirm"}
          </button>
        </div>
      </div>
    </div>
  );
}
