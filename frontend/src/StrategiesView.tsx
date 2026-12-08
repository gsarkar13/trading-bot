// Strategies (D97): one coloured card per strategy: on/off, mode, gate progress, its own
// paper results, why it is (not) trading.
import { useEffect, useState } from "react";
import { get, post } from "./api";
import type { BookStat, Mode, StrategyRow } from "./types";
import { Toggle, num, rupees, sname, stratColor, tone } from "./ui";

interface GateRow { strategy: string; passed: boolean; overridden: boolean; metrics: Record<string, unknown> }
const FILTERS = ["On", "All", "Attention"] as const;
const NEED = 40; // gate: paper trades needed (config gate.min_paper_trades)

export function StrategiesView({ onError, readOnly = false }: { onError: (m: string) => void; readOnly?: boolean }) {
  const [rows, setRows] = useState<StrategyRow[]>([]);
  const [gate, setGate] = useState<Record<string, GateRow>>({});
  const [books, setBooks] = useState<Record<string, BookStat>>({});
  const [f, setF] = useState<(typeof FILTERS)[number]>("On");
  const [open, setOpen] = useState<string | null>(null);
  const load = () => {
    get<StrategyRow[]>("/api/strategies").then(setRows).catch(() => undefined);
    get<GateRow[]>("/api/gate").then((g) => setGate(Object.fromEntries(g.map((x) => [x.strategy, x])))).catch(() => undefined);
    get<{ books: BookStat[] }>("/api/books").then((b) => setBooks(Object.fromEntries(b.books.map((x) => [x.book, x])))).catch(() => undefined);
  };
  useEffect(() => { load(); const t = setInterval(load, 15_000); return () => clearInterval(t); }, []);
  const act = (p: Promise<unknown>) => p.then(load).catch((e: Error) => onError(e.message));
  const coded = rows.filter((r) => r.code_status === "implemented");
  const attention = (r: StrategyRow) => r.active && (r.effective_reasons.length > 0 && r.requested_mode !== "PAPER" || !!r.warm && r.warm !== "ready");
  const shown = coded.filter((r) => (f === "All" ? true : f === "On" ? r.active : attention(r) || r.notes.includes("drift")));
  const on = coded.filter((r) => r.active).length;
  return (
    <>
      <div className="flex items-center justify-between px-1">
        <h1 className="text-xl font-extrabold">Strategies</h1>
        <span className="text-xs muted">{on} on · {coded.length - on} off</span>
      </div>
      {readOnly && <div className="card text-xs text-amber-300">Read-only after hours. Switch strategies in the trading dashboard (port 8600) on trading days.</div>}
      <div className="flex gap-1.5">
        {FILTERS.map((x) => (
          <button key={x} onClick={() => setF(x)} className={`pill px-3 py-1.5 ${f === x ? "bg-[#1e2a4a] text-sky-300" : "bg-[#131a33] muted"}`}>
            {x === "Attention" ? "Needs attention" : x}
          </button>
        ))}
      </div>
      {shown.length === 0 && <div className="card text-xs muted">{f === "On" ? "No strategy is switched on. Choose All." : "Nothing here."}</div>}
      <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
        {shown.map((r) => {
          const [bg, fg] = stratColor(r.id);
          const g = gate[r.id];
          const n = Number(g?.metrics?.trades ?? books[`SHADOW:${r.id}`]?.trades ?? 0);
          const b = books[`SHADOW:${r.id}`];
          const pilot = r.id === "test_pilot";
          const pct = Math.min(100, (n / NEED) * 100);
          return (
            <div key={r.id} className="min-w-0 space-y-2 rounded-2xl border border-[#22305a] bg-[#131a33] p-3">
              <div className="flex items-center gap-3">
                <span className="flex h-9 w-9 shrink-0 items-center justify-center rounded-xl text-xs font-extrabold" style={{ background: bg, color: fg }}>
                  {sname(r.id).replace(/[^A-Za-z0-9]/g, "").slice(0, 2).toUpperCase()}
                </span>
                <button className="min-w-0 flex-1 text-left" onClick={() => setOpen(open === r.id ? null : r.id)}>
                  <div className="truncate text-sm font-bold">{r.name}</div>
                  <div className="truncate text-[11px] muted">
                    {pilot ? "paper exerciser · not a strategy" : `${r.effective_mode}${r.requested_mode !== r.effective_mode ? ` (asked ${r.requested_mode})` : ""} · #${r.priority}`}
                    {r.warm && r.warm !== "ready" ? ` · warming ${r.warm}` : ""}
                  </div>
                </button>
                <Toggle label={`${r.name} on/off`} on={r.active} disabled={readOnly || r.exposed}
                  onChange={(v) => act(post(`/api/strategies/${r.id}/active`, { active: v }))} />
              </div>
              {!pilot && (
                <div className="flex items-center gap-2 text-[11px] muted">
                  <span className="w-20 shrink-0">{g?.passed ? <span className="up font-bold">Gate passed</span> : g?.overridden ? "Overridden" : `Gate ${n}/${NEED}`}</span>
                  <div className="h-1.5 flex-1 overflow-hidden rounded-full bg-[#1f2a4d]">
                    <div className="h-1.5 rounded-full" style={{ width: `${g?.passed ? 100 : pct}%`, background: g?.passed ? "#4ade80" : "#38bdf8" }} />
                  </div>
                  <span className={`font-bold ${tone(b?.net_pnl)}`}>{b ? rupees(b.net_pnl) : "-"}</span>
                </div>
              )}
              {open === r.id && (
                <div className="space-y-2 border-t border-[#1f2a4d] pt-2 text-xs">
                  {b && (
                    <div className="grid grid-cols-4 gap-2">
                      {[["Trades", String(b.trades)], ["Won", `${Math.round(b.win_rate * 100)}%`], ["Per trade", rupees(b.expectancy)], ["Worst run", rupees(-(num(b.max_drawdown) ?? 0))]].map(([k, v]) => (
                        <div key={k} className="rounded-lg bg-[#0f1630] p-2"><div className="text-[10px] muted">{k}</div><div className="font-bold">{v}</div></div>
                      ))}
                    </div>
                  )}
                  {r.effective_reasons.length > 0 && <div className="muted">Why not {r.requested_mode}: {r.effective_reasons.join("; ")}</div>}
                  {r.notes && <div className="muted">{r.notes}</div>}
                  {!readOnly && !pilot && (
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="muted">Mode</span>
                      {(["PAPER", "SEMI", "LIVE"] as Mode[]).map((m) => (
                        <button key={m} disabled={r.exposed} onClick={() => act(post(`/api/strategies/${r.id}/mode`, { mode: m }))}
                          className={`pill px-3 py-1.5 ${r.requested_mode === m ? "bg-sky-700 text-white" : "bg-[#0f1630] muted"}`}>{m}</button>
                      ))}
                      <span className="ml-auto flex gap-1">
                        <button className="btn min-h-0 px-2 py-1" aria-label="Higher priority" onClick={() => act(post(`/api/strategies/${r.id}/move`, { up: true }))}>↑</button>
                        <button className="btn min-h-0 px-2 py-1" aria-label="Lower priority" onClick={() => act(post(`/api/strategies/${r.id}/move`, { up: false }))}>↓</button>
                      </span>
                    </div>
                  )}
                </div>
              )}
            </div>
          );
        })}
      </div>
    </>
  );
}
