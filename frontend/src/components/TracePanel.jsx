import { useState } from "react";

const TYPE_STYLES = {
  retrieval: "bg-indigo-500/20 text-indigo-300 border-indigo-500/40",
  llm: "bg-sky-500/20 text-sky-300 border-sky-500/40",
  tool: "bg-emerald-500/20 text-emerald-300 border-emerald-500/40",
  retry: "bg-amber-500/20 text-amber-300 border-amber-500/40",
  escalation: "bg-rose-500/20 text-rose-300 border-rose-500/40",
};

export function TracePanel({ trace }) {
  const [open, setOpen] = useState(false);

  if (!Array.isArray(trace) || trace.length === 0) return null;

  return (
    <div className="mt-2.5 rounded-lg border border-slate-800 bg-slate-950/60">
      <button
        type="button"
        onClick={() => setOpen((prev) => !prev)}
        aria-expanded={open}
        className="flex w-full items-center justify-between px-3 py-1.5 text-left text-xs font-medium text-slate-300 hover:text-white"
      >
        <span>Trace ({trace.length} {trace.length === 1 ? "step" : "steps"})</span>
        <span className="text-slate-500">{open ? "Hide" : "Show"}</span>
      </button>
      {open && (
        <div className="space-y-2 border-t border-slate-800 p-2.5">
          {trace.map((ev) => {
            const badgeClass =
              TYPE_STYLES[ev.type] || "bg-slate-700/40 text-slate-300 border-slate-600";
            const hits = ev.type === "retrieval" && Array.isArray(ev.output?.hits)
              ? ev.output.hits
              : null;

            return (
              <div
                key={`${ev.step}-${ev.name}-${ev.attempt}`}
                className="rounded border border-slate-800 bg-slate-900/80 p-2 text-xs"
              >
                <div className="flex flex-wrap items-center gap-2">
                  <span className="font-mono text-slate-500">#{ev.step}</span>
                  <span className={`rounded border px-1.5 py-0.5 text-[10px] font-semibold uppercase ${badgeClass}`}>
                    {ev.type}
                  </span>
                  <span className="font-mono font-medium text-slate-100">{ev.name}</span>
                  <span className="text-slate-400">attempt {ev.attempt}</span>
                  <span className="text-slate-400">{Number(ev.duration_ms || 0).toFixed(1)} ms</span>
                  <span
                    className={`ml-auto font-medium ${
                      ev.status === "ok"
                        ? "text-emerald-400"
                        : ev.status === "escalated" || ev.status === "degraded" || ev.status === "error"
                        ? "text-rose-400"
                        : "text-amber-300"
                    }`}
                  >
                    {ev.status}
                  </span>
                </div>

                {hits && (
                  <div className="mt-2 space-y-1">
                    {hits.map((h) => (
                      <div
                        key={h.chunk_id}
                        className="flex flex-wrap items-center gap-2 rounded bg-slate-950/70 px-2 py-1 font-mono text-[11px]"
                      >
                        <span className="text-sky-300">{h.chunk_id}</span>
                        <span className="text-slate-400">score {Number(h.score).toFixed(4)}</span>
                        <span className="rounded bg-slate-800 px-1.5 py-0.5 text-[10px] text-slate-200">
                          {h.status}
                        </span>
                        {h.expanded_from && (
                          <span className="text-indigo-300">from {h.expanded_from}</span>
                        )}
                      </div>
                    ))}
                  </div>
                )}

                <div className="mt-2 grid gap-2 sm:grid-cols-2">
                  <div>
                    <div className="mb-0.5 text-[10px] font-semibold uppercase tracking-wide text-slate-500">
                      Input
                    </div>
                    <pre className="max-h-32 overflow-auto rounded bg-slate-950 p-1.5 font-mono text-[11px] text-slate-300">
                      {JSON.stringify(ev.input || {}, null, 2)}
                    </pre>
                  </div>
                  <div>
                    <div className="mb-0.5 text-[10px] font-semibold uppercase tracking-wide text-slate-500">
                      Output
                    </div>
                    <pre className="max-h-32 overflow-auto rounded bg-slate-950 p-1.5 font-mono text-[11px] text-slate-300">
                      {JSON.stringify(ev.output || {}, null, 2)}
                    </pre>
                  </div>
                </div>
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}
