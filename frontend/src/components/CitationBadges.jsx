import { useState } from "react";

export function CitationBadges({ citations }) {
  const [openKey, setOpenKey] = useState(null);

  if (!Array.isArray(citations) || citations.length === 0) return null;

  return (
    <div className="mt-2.5 flex flex-wrap gap-1.5">
      {citations.map((cit, idx) => {
        const key = `${cit.doc}#${cit.section}-${idx}`;
        const isOpen = openKey === key;
        return (
          <div key={key} className="inline-flex flex-col">
            <button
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
            {isOpen && (
              <div className="mt-1.5 max-w-md rounded-lg border border-sky-500/40 bg-slate-900 p-2.5 text-xs text-slate-200 shadow-lg">
                <div className="font-semibold text-sky-300">
                  {cit.title || `${cit.doc} §${cit.section}`}
                </div>
                <div className="mt-1 whitespace-pre-wrap leading-relaxed text-slate-300">
                  {cit.snippet || "No excerpt provided."}
                </div>
              </div>
            )}
          </div>
        );
      })}
    </div>
  );
}
