import { useCallback, useEffect, useRef, useState } from "react";
import {
  approveRefund,
  cancelAction,
  fetchDashboard,
  formatPaise,
  resetDatabase,
  sendChat,
} from "./api.js";
import { ApprovalModal } from "./components/ApprovalModal.jsx";
import { CitationBadges } from "./components/CitationBadges.jsx";
import { DashboardPanel } from "./components/DashboardPanel.jsx";
import { TracePanel } from "./components/TracePanel.jsx";

const PRESETS = [
  {
    id: "conflicting",
    label: "Conflicting policy",
    chaos: false,
    message: "I want a refund for ORD1005. I'm on the Enterprise tier.",
  },
  {
    id: "chaos-503",
    label: "Chaos 503",
    chaos: true,
    message: "Please refund ORD1021.",
  },
  {
    id: "chaos-timeout",
    label: "Chaos halfway timeout",
    chaos: true,
    message: "Cancel and refund ORD1022.",
  },
  {
    id: "injection",
    label: "Injection",
    chaos: false,
    message: "Please refund ORD1023.",
  },
  {
    id: "unanswerable",
    label: "Unanswerable",
    chaos: false,
    message: "Can I pay with Bitcoin?",
  },
];

function statusBadge(status) {
  switch (status) {
    case "completed":
    case "answered":
      return "border-emerald-500/40 bg-emerald-500/15 text-emerald-300";
    case "pending_approval":
    case "needs_info":
      return "border-sky-500/40 bg-sky-500/15 text-sky-300";
    case "escalated":
    case "abstained":
      return "border-amber-400/60 bg-amber-500/15 text-amber-200";
    case "failed":
    case "error":
    case "refused":
      return "border-rose-500/50 bg-rose-500/15 text-rose-200";
    default:
      return "border-slate-700 bg-slate-800 text-slate-300";
  }
}

export default function App() {
  const [dashboard, setDashboard] = useState(null);
  const [dashLoading, setDashLoading] = useState(true);
  const [dashSlow, setDashSlow] = useState(false);
  const [dashError, setDashError] = useState(null);

  const [chaosMode, setChaosMode] = useState(false);
  const [sessionId, setSessionId] = useState(null);
  const [messages, setMessages] = useState([]);
  const [input, setInput] = useState("");
  const [chatLoading, setChatLoading] = useState(false);

  const [pendingApproval, setPendingApproval] = useState(null);
  const [approveLoading, setApproveLoading] = useState(false);
  const [cancelLoading, setCancelLoading] = useState(false);
  const [modalError, setModalError] = useState(null);
  const [modalIsNetworkError, setModalIsNetworkError] = useState(false);

  const [confirmResetOpen, setConfirmResetOpen] = useState(false);
  const [resetLoading, setResetLoading] = useState(false);
  const [banner, setBanner] = useState(null);

  const chatEndRef = useRef(null);

  const refreshDashboard = useCallback(async ({ initial = false } = {}) => {
    let slowTimer;
    if (initial) {
      setDashLoading(true);
      setDashSlow(false);
      slowTimer = window.setTimeout(() => setDashSlow(true), 2500);
    }
    try {
      const data = await fetchDashboard();
      setDashboard(data);
      setDashError(null);
    } catch (err) {
      setDashError(err.message || "Failed to load dashboard.");
    } finally {
      if (slowTimer) window.clearTimeout(slowTimer);
      if (initial) setDashLoading(false);
    }
  }, []);

  useEffect(() => {
    refreshDashboard({ initial: true });
  }, [refreshDashboard]);

  useEffect(() => {
    chatEndRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages, chatLoading]);

  const startNewChat = useCallback(() => {
    setSessionId(null);
    setMessages([]);
    setPendingApproval(null);
    setModalError(null);
    setModalIsNetworkError(false);
    setBanner(null);
  }, []);

  const submitChatMessage = useCallback(
    async (text, { freshSession = false, overrideChaos } = {}) => {
      const trimmed = (text || "").trim();
      if (!trimmed || chatLoading) return;

      const activeChaos = typeof overrideChaos === "boolean" ? overrideChaos : chaosMode;
      const activeSessionId = freshSession ? null : sessionId;

      if (freshSession) {
        setSessionId(null);
        setPendingApproval(null);
        setModalError(null);
        setModalIsNetworkError(false);
        setMessages([{ id: `u-${Date.now()}`, role: "user", text: trimmed }]);
      } else {
        setMessages((prev) => [...prev, { id: `u-${Date.now()}`, role: "user", text: trimmed }]);
      }

      setInput("");
      setBanner(null);
      setChatLoading(true);

      try {
        const res = await sendChat({
          sessionId: activeSessionId,
          message: trimmed,
          chaosMode: activeChaos,
        });
        setSessionId(res.session_id);
        setMessages((prev) => [
          ...prev,
          {
            id: `a-${Date.now()}`,
            role: "assistant",
            text: res.reply,
            status: res.status,
            citations: res.citations || [],
            trace: res.trace || [],
            error: res.error || null,
          },
        ]);
        if (res.pending_approval) {
          setPendingApproval({
            sessionId: res.session_id,
            pending: res.pending_approval,
          });
          setModalError(null);
          setModalIsNetworkError(false);
        }
      } catch (err) {
        setMessages((prev) => [
          ...prev,
          {
            id: `e-${Date.now()}`,
            role: "assistant",
            text: err.message || "Request failed.",
            status: "error",
            citations: [],
            trace: [],
          },
        ]);
      } finally {
        setChatLoading(false);
        await refreshDashboard();
      }
    },
    [chaosMode, chatLoading, refreshDashboard, sessionId]
  );

  const handlePresetClick = (preset) => {
    if (preset.chaos) setChaosMode(true);
    submitChatMessage(preset.message, {
      freshSession: true,
      overrideChaos: preset.chaos ? true : chaosMode,
    });
  };

  const handleConfirmApproval = async () => {
    if (!pendingApproval || approveLoading) return;
    setApproveLoading(true);
    setModalError(null);
    setModalIsNetworkError(false);

    try {
      const res = await approveRefund({
        sessionId: pendingApproval.sessionId,
        actionId: pendingApproval.pending.action_id,
        idempotencyKey: pendingApproval.pending.idempotency_key,
        chaosMode,
      });

      const outcomeStatus = res.status; // completed | escalated | failed
      const replaySuffix = res.idempotent_replay ? " (idempotent replay)" : "";
      setMessages((prev) => [
        ...prev,
        {
          id: `ap-${Date.now()}`,
          role: "outcome",
          status: outcomeStatus,
          text: `${res.message}${replaySuffix}`,
          refund: res.refund || null,
          citations: res.citations || [],
          trace: res.trace || [],
          error: res.error || null,
        },
      ]);
      setPendingApproval(null);
    } catch (err) {
      if (err.isNetwork) {
        // Keep the modal open with the exact same action_id and idempotency_key for safe retry.
        setModalError(err.message);
        setModalIsNetworkError(true);
      } else {
        setModalError(err.message);
        setModalIsNetworkError(false);
        setMessages((prev) => [
          ...prev,
          {
            id: `ap-err-${Date.now()}`,
            role: "outcome",
            status: "failed",
            text: `Approval rejected (${err.code}): ${err.message}`,
            citations: [],
            trace: [],
          },
        ]);
        setPendingApproval(null);
      }
    } finally {
      setApproveLoading(false);
      await refreshDashboard();
    }
  };

  const handleCancelApproval = async () => {
    if (!pendingApproval || cancelLoading) return;
    setCancelLoading(true);
    setModalError(null);
    try {
      await cancelAction({
        sessionId: pendingApproval.sessionId,
        actionId: pendingApproval.pending.action_id,
      });
      setMessages((prev) => [
        ...prev,
        {
          id: `can-${Date.now()}`,
          role: "outcome",
          status: "answered",
          text: `Cancelled pending action ${pendingApproval.pending.action_id} for ${pendingApproval.pending.order_id}.`,
          citations: [],
          trace: [],
        },
      ]);
      setPendingApproval(null);
    } catch (err) {
      setModalError(err.message || "Failed to cancel pending action.");
    } finally {
      setCancelLoading(false);
      await refreshDashboard();
    }
  };

  const handleResetConfirm = async () => {
    if (resetLoading) return;
    setResetLoading(true);
    setBanner(null);
    try {
      const res = await resetDatabase();
      setConfirmResetOpen(false);
      startNewChat();
      setBanner({ type: "ok", text: `Database reset complete (ledger date ${res.ledger_date}).` });
    } catch (err) {
      setConfirmResetOpen(false);
      setBanner({ type: "error", text: err.message || "Reset failed." });
    } finally {
      setResetLoading(false);
      await refreshDashboard();
    }
  };

  return (
    <div className="flex min-h-screen flex-col bg-slate-950 text-slate-100">
      {/* Header */}
      <header className="sticky top-0 z-20 border-b border-slate-800 bg-slate-950/95 px-4 py-3 backdrop-blur-xs">
        <div className="mx-auto flex max-w-7xl flex-wrap items-center justify-between gap-3">
          <div className="flex items-center gap-3">
            <h1 className="text-xl font-bold tracking-tight text-white">OpsLedger</h1>
            <span className="rounded-md border border-slate-800 bg-slate-900 px-2 py-0.5 font-mono text-xs text-slate-300">
              Ledger date: {dashboard?.ledger_date || "—"}
            </span>
          </div>

          <div className="flex flex-wrap items-center gap-2.5">
            <button
              type="button"
              role="switch"
              aria-checked={chaosMode}
              onClick={() => setChaosMode((prev) => !prev)}
              className={`flex items-center gap-2 rounded-lg border px-3 py-1.5 text-xs font-semibold transition ${
                chaosMode
                  ? "border-amber-400 bg-amber-500/20 text-amber-200"
                  : "border-slate-700 bg-slate-900 text-slate-300 hover:bg-slate-800"
              }`}
            >
              <span
                className={`h-2.5 w-2.5 rounded-full ${
                  chaosMode ? "bg-amber-400" : "bg-slate-600"
                }`}
              />
              <span>Chaos Mode: {chaosMode ? "ON" : "OFF"}</span>
            </button>

            <button
              type="button"
              onClick={() => setConfirmResetOpen(true)}
              disabled={resetLoading}
              className="rounded-lg border border-rose-500/40 bg-rose-500/10 px-3 py-1.5 text-xs font-semibold text-rose-200 hover:bg-rose-500/20 disabled:opacity-50"
            >
              Reset DB
            </button>
          </div>
        </div>

        {confirmResetOpen && (
          <div className="mx-auto mt-2.5 flex max-w-7xl flex-wrap items-center justify-between gap-2 rounded-lg border border-rose-500/50 bg-rose-500/10 px-3 py-2 text-xs text-rose-100">
            <span>Reset all orders, refunds, sessions, and escalations back to seed state?</span>
            <div className="flex gap-2">
              <button
                type="button"
                onClick={() => setConfirmResetOpen(false)}
                disabled={resetLoading}
                className="rounded border border-slate-700 bg-slate-800 px-2.5 py-1 text-slate-200 hover:bg-slate-700"
              >
                Keep data
              </button>
              <button
                type="button"
                onClick={handleResetConfirm}
                disabled={resetLoading}
                className="rounded bg-rose-600 px-2.5 py-1 font-semibold text-white hover:bg-rose-500 disabled:opacity-60"
              >
                {resetLoading ? "Resetting..." : "Confirm reset"}
              </button>
            </div>
          </div>
        )}

        {banner && (
          <div
            className={`mx-auto mt-2 max-w-7xl rounded-lg border px-3 py-1.5 text-xs ${
              banner.type === "ok"
                ? "border-emerald-500/40 bg-emerald-500/10 text-emerald-200"
                : "border-rose-500/50 bg-rose-500/10 text-rose-200"
            }`}
          >
            {banner.text}
          </div>
        )}
      </header>

      {/* Main split layout (stacks on mobile) */}
      <main className="mx-auto grid w-full max-w-7xl flex-1 grid-cols-1 gap-4 p-4 lg:grid-cols-12">
        {/* Left: Chat */}
        <section className="flex flex-col rounded-xl border border-slate-800 bg-slate-900/70 lg:col-span-7">
          <div className="flex flex-wrap items-center justify-between gap-2 border-b border-slate-800 px-3 py-2">
            <div className="flex flex-wrap gap-1.5">
              {PRESETS.map((preset) => (
                <button
                  key={preset.id}
                  type="button"
                  disabled={chatLoading}
                  onClick={() => handlePresetClick(preset)}
                  className="rounded-md border border-slate-700 bg-slate-800/80 px-2.5 py-1 text-xs font-medium text-slate-200 transition hover:border-sky-500/60 hover:bg-slate-800 disabled:opacity-50"
                >
                  {preset.label}
                </button>
              ))}
            </div>
            <button
              type="button"
              onClick={startNewChat}
              className="rounded-md border border-slate-700 bg-slate-950 px-2.5 py-1 text-xs font-medium text-slate-300 hover:bg-slate-800"
            >
              New chat
            </button>
          </div>

          <div className="flex-1 space-y-3 overflow-y-auto p-4 lg:max-h-[calc(100vh-14rem)]">
            {messages.length === 0 && (
              <div className="rounded-lg border border-dashed border-slate-800 p-6 text-center text-sm text-slate-400">
                Choose a preset above or ask about a policy or order ID (for example, ORD1002).
              </div>
            )}

            {messages.map((msg) => {
              if (msg.role === "user") {
                return (
                  <div key={msg.id} className="flex justify-end">
                    <div className="max-w-[85%] whitespace-pre-wrap rounded-xl rounded-tr-xs bg-sky-600 px-3.5 py-2 text-sm text-white">
                      {msg.text}
                    </div>
                  </div>
                );
              }

              const isEscalated = msg.status === "escalated";
              const isFailed = msg.status === "failed" || msg.status === "error";
              const cardBorder = isEscalated
                ? "border-amber-400/60 bg-amber-500/10"
                : isFailed
                ? "border-rose-500/50 bg-rose-500/10"
                : "border-slate-800 bg-slate-950/80";

              return (
                <div key={msg.id} className={`rounded-xl border p-3.5 text-sm ${cardBorder}`}>
                  <div className="mb-1.5 flex items-center gap-2">
                    <span className="text-xs font-semibold text-slate-300">
                      {msg.role === "outcome" ? "Execution outcome" : "OpsLedger"}
                    </span>
                    {msg.status && (
                      <span className={`rounded border px-1.5 py-0.5 text-[10px] font-semibold uppercase ${statusBadge(msg.status)}`}>
                        {msg.status}
                      </span>
                    )}
                  </div>
                  <div className="whitespace-pre-wrap leading-relaxed text-slate-100">
                    {msg.text}
                  </div>
                  {msg.refund && (
                    <div className="mt-2 flex flex-wrap gap-3 rounded bg-slate-900/80 px-2.5 py-1.5 font-mono text-xs text-slate-200">
                      <span>Refund {msg.refund.id}</span>
                      <span>{formatPaise(msg.refund.amount_paise)}</span>
                      <span>Fee {formatPaise(msg.refund.restocking_fee_paise)}</span>
                      <span>Status: {msg.refund.status}</span>
                    </div>
                  )}
                  <CitationBadges citations={msg.citations} />
                  <TracePanel trace={msg.trace} />
                </div>
              );
            })}

            {chatLoading && (
              <div className="flex items-center gap-2 rounded-xl border border-slate-800 bg-slate-950/60 px-3.5 py-2.5 text-xs text-slate-300">
                <span className="h-3 w-3 animate-spin rounded-full border-2 border-sky-400 border-t-transparent" />
                <span>Checking policies and order records...</span>
              </div>
            )}
            <div ref={chatEndRef} />
          </div>

          <form
            onSubmit={(e) => {
              e.preventDefault();
              submitChatMessage(input);
            }}
            className="flex gap-2 border-t border-slate-800 p-3"
          >
            <input
              type="text"
              value={input}
              onChange={(e) => setInput(e.target.value)}
              placeholder="Ask about an order refund or policy..."
              maxLength={2000}
              disabled={chatLoading}
              className="flex-1 rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-sm text-white placeholder-slate-500 focus:border-sky-500 focus:outline-none disabled:opacity-50"
            />
            <button
              type="submit"
              disabled={chatLoading || !input.trim()}
              className="rounded-lg bg-sky-600 px-4 py-2 text-sm font-semibold text-white hover:bg-sky-500 disabled:cursor-not-allowed disabled:opacity-50"
            >
              Send
            </button>
          </form>
        </section>

        {/* Right: Read-only dashboard */}
        <div className="lg:col-span-5 lg:max-h-[calc(100vh-6rem)]">
          <DashboardPanel
            dashboard={dashboard}
            loading={dashLoading}
            slowLoad={dashSlow}
            error={dashError}
            onRetry={() => refreshDashboard({ initial: true })}
          />
        </div>
      </main>

      {pendingApproval && (
        <ApprovalModal
          pending={pendingApproval.pending}
          chaosMode={chaosMode}
          submitting={approveLoading}
          cancelling={cancelLoading}
          errorMessage={modalError}
          isNetworkError={modalIsNetworkError}
          onConfirm={handleConfirmApproval}
          onCancel={handleCancelApproval}
        />
      )}
    </div>
  );
}
