import { useState } from "react";

export function CitationBadges({ citations }) {
  const [openKey, setOpenKey] = useState(null);

  if (!Array.isArray(citations) || citations.length === 0) return null;

  return (
    <div className="mt-2.5 space-y-2">
      <div className="flex flex-wrap gap-1.5">
        {citations.map((cit, idx) => {
          const key = `${cit.doc}#${cit.section}-${idx}`;
          const isOpen = openKey === key;
          return (
            <button
              key={key}
              type="button"
              onClick={() => setOpenKey(isOpen ? null : key)}
              aria-expanded={isOpen}
              className={`rounded-md border px-2 py-0.5 text-xs font-medium transition ${
                isOpen
                  ? "border-sky-400 bg-sky-500/20 text-sky-200"
                  : "border-slate-700 bg-slate-800/80 text-sky-300 hover:border-sky-500/70 hover:bg-slate-800"
              }`}
            >
              {cit.doc} §{cit.section}
            </button>
          );
        })}
      </div>

      {/* Inline policy excerpt callout so reviewers see the cited rule without clicking */}
      <div className="space-y-1.5">
        {citations.map((cit, idx) => {
          const key = `callout-${cit.doc}#${cit.section}-${idx}`;
          const isHighlighted = openKey === `${cit.doc}#${cit.section}-${idx}`;
          return (
            <div
              key={key}
              className={`rounded-lg border-l-2 px-3 py-1.5 text-xs transition ${
                isHighlighted
                  ? "border-sky-400 bg-sky-500/10 text-slate-100"
                  : "border-slate-700 bg-slate-900/70 text-slate-300"
              }`}
            >
              <div className="flex flex-wrap items-baseline gap-1.5">
                <span className="font-mono text-[11px] font-semibold text-sky-300">
                  [{cit.doc} §{cit.section}]
                </span>
                {cit.title && (
                  <span className="font-medium text-slate-200">{cit.title}</span>
                )}
              </div>
              {cit.snippet && (
                <p className="mt-0.5 whitespace-pre-wrap text-[11px] leading-relaxed text-slate-400">
                  {cit.snippet}
                </p>
              )}
            </div>
          );
        })}
      </div>
    </div>
  );
}
