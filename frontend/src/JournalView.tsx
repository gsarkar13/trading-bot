// The detailed journal (D114): every day's full record, Excel and AI-pack downloads, and
// the AI review. Read-only, except "Run AI review", which only writes a report file.
import { useEffect, useState } from "react";
import { get, post } from "./api";
import { Card, StratChip, Tile, rupees, tone } from "./ui";

type Num = number | null;
interface JTrade {
  ref: string; book: string; strategy: string | null; contract: string; qty: number;
  in: string; out: string; hold_min: number; entry_order: Num; entry_ask: Num; entry_fill: Num;
  entry_slip: Num; reprices: number | null; stop_index: Num; target_index: Num;
  exit_order: Num; exit_bid: Num; exit_fill: Num; exit_slip: Num; reason: string; net: Num;
}
interface JSignal { time: string; strategy: string; direction: string | null; traded: boolean; reasons: string[] }
interface JMarket { open: number; high: number; low: number; close: number; range_pts: number; change_pct: Num; gap_pct: Num; close_in_range_pct: Num }
interface JDay {
  date: string; weekday: string; market: Record<string, JMarket>;
  summary: { books: Record<string, { trades: number; wins: number; net: number; charges: number }>;
             strategies: Record<string, { trades: number; wins: number; net: number; reasons: Record<string, number> }> };
  trades: JTrade[]; signals: JSignal[]; alerts: { time: string; level: string; category: string; message: string }[];
  daily_check: { matched?: number; compared?: number; differences?: { strategy: string; detail: string; category: string }[] } | null;
}
interface AIState { providers: string[]; running: boolean; reviews: { period: string; markdown: string }[] }

const f2 = (v: Num | undefined) => (v === null || v === undefined ? "-" : v.toFixed(2));
const sg = (v: Num | undefined) => (v === null || v === undefined ? "-" : `${v >= 0 ? "+" : ""}${v.toFixed(2)}`);
const daysAgo = (iso: string, n: number) => {
  const d = new Date(`${iso}T12:00:00`);
  d.setDate(d.getDate() - n);
  return d.toISOString().slice(0, 10);
};

export function JournalView({ today }: { today: string }) {
  const [days, setDays] = useState<string[]>([]);
  const [date, setDate] = useState(today);
  const [d, setD] = useState<JDay | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [book, setBook] = useState<"PAPER" | "SHADOW" | "ALL">("PAPER");
  const [from, setFrom] = useState(daysAgo(today, 30));
  const [to, setTo] = useState(today);
  const [ai, setAi] = useState<AIState | null>(null);
  const [aiMsg, setAiMsg] = useState<string | null>(null);
  const [showReview, setShowReview] = useState(false);

  useEffect(() => {
    get<string[]>(`/api/journal/days?date_from=${daysAgo(today, 60)}&date_to=${today}`).then((x) => {
      setDays(x);
      if (x.length && !x.includes(today)) setDate(x[x.length - 1]);
    }).catch(() => undefined);
    get<AIState>("/api/journal/ai").then(setAi).catch(() => undefined);
  }, [today]);
  useEffect(() => {
    setErr(null);
    get<JDay>(`/api/journal/day?date=${date}`).then(setD).catch((e: Error) => setErr(e.message));
  }, [date]);

  const runAi = () => {
    setAiMsg("Running… (up to 3 minutes)");
    post<{ status: string; file?: string }>("/api/journal/ai-review", { date_from: from, date_to: to })
      .then((r) => { setAiMsg(r.status === "done" ? `Done: ${r.file}` : r.status); return get<AIState>("/api/journal/ai"); })
      .then((x) => { setAi(x); setShowReview(true); })
      .catch((e: Error) => setAiMsg(e.message));
  };
  const span = `date_from=${from}&date_to=${to}`;
  const trades = (d?.trades ?? []).filter((t) => book === "ALL" || (book === "SHADOW" ? t.book.startsWith("SHADOW") : t.book === "PAPER" || t.book === "REAL"));
  const paper = d?.summary.books.PAPER;

  return (
    <>
      <Card title="Export & AI">
        <div className="flex flex-wrap items-center gap-2 text-xs">
          <label className="muted">From <input type="date" className="inp text-xs" value={from} onChange={(e) => setFrom(e.target.value)} /></label>
          <label className="muted">To <input type="date" className="inp text-xs" value={to} onChange={(e) => setTo(e.target.value)} /></label>
          <a className="btn text-xs" href={`/api/journal/xlsx?${span}`} download>⬇ Excel</a>
          <a className="btn text-xs" href={`/api/journal/ai-pack?${span}`} download title="One JSON file with the instructions inside: give it to any AI">⬇ AI pack (.json)</a>
          <button className="btn text-xs" disabled={!ai?.providers.length || ai?.running} onClick={runAi}
            title={ai?.providers.length ? `Uses ${ai.providers.join(", ")}` : "Set an AI API key on the server first"}>🤖 Run AI review</button>
        </div>
        <div className="text-[11px] muted">
          {ai?.providers.length ? `AI: ${ai.providers.join(", ")} · weekly review after Friday's close` : "No AI key set: download the AI pack and give it to any AI (ChatGPT, Gemini, Claude…)."}
          {aiMsg && <span className="ml-2 text-amber-300">{aiMsg}</span>}
        </div>
        {ai?.reviews.length ? (
          <div className="text-xs">
            <button className="btn min-h-0 px-2 py-1 text-xs" onClick={() => setShowReview(!showReview)}>
              {showReview ? "Hide" : "Show"} latest AI review ({ai.reviews[0].period.replace("_", " → ")})
            </button>
            {showReview && <pre className="mt-2 max-h-96 overflow-auto whitespace-pre-wrap rounded-lg bg-[#0b1024] p-2 text-[11px]">{ai.reviews[0].markdown}</pre>}
          </div>
        ) : null}
      </Card>

      <div className="flex gap-1.5 overflow-x-auto">
        {days.slice(-12).reverse().map((x) => (
          <button key={x} onClick={() => setDate(x)}
            className={`pill shrink-0 px-3 py-1.5 ${date === x ? "bg-[#1e2a4a] text-sky-300" : "bg-[#131a33] muted"}`}>
            {new Date(`${x}T12:00:00`).toLocaleDateString("en-IN", { day: "numeric", month: "short" })}
          </button>
        ))}
        <input type="date" className="inp shrink-0 text-xs" value={date} onChange={(e) => setDate(e.target.value)} aria-label="Pick a day" />
      </div>
      {err && <div className="card text-xs text-red-400">{err}</div>}
      {d && (
        <>
          <div className="grid grid-cols-2 gap-2 lg:grid-cols-4">
            <Tile label={`${d.weekday} · paper`} value={<span className={tone(paper?.net ?? 0)}>{rupees(paper?.net ?? 0)}</span>} sub={`${paper?.trades ?? 0} trades · ${paper?.wins ?? 0} won`} />
            <Tile label="Signals" value={d.signals.length} sub={`${d.signals.filter((s) => s.traded).length} traded`} />
            <Tile label="Paper vs backtest" value={d.daily_check ? `${d.daily_check.matched ?? 0}/${d.daily_check.compared ?? 0}` : "-"} sub="trades matching" />
            <Tile label="Warnings" value={d.alerts.length} sub="warn / critical" />
          </div>

          <Card title="Market">
            <div className="overflow-x-auto">
              <table className="w-full text-xs">
                <thead className="muted"><tr><th className="text-left">Index</th><th>Open</th><th>High</th><th>Low</th><th>Close</th><th>Range</th><th>Chg %</th><th>Gap %</th><th>Close in range</th></tr></thead>
                <tbody>
                  {Object.entries(d.market).map(([u, m]) => (
                    <tr key={u} className="text-center"><td className="text-left font-semibold">{u}</td><td>{f2(m.open)}</td><td>{f2(m.high)}</td><td>{f2(m.low)}</td><td>{f2(m.close)}</td><td>{f2(m.range_pts)}</td>
                      <td className={tone(m.change_pct ?? 0)}>{sg(m.change_pct)}</td><td>{sg(m.gap_pct)}</td><td>{m.close_in_range_pct ?? "-"}%</td></tr>
                  ))}
                </tbody>
              </table>
            </div>
          </Card>

          <Card title="Trades" right={
            <span className="flex gap-1">{(["PAPER", "SHADOW", "ALL"] as const).map((b) => (
              <button key={b} onClick={() => setBook(b)} className={`pill px-2 py-0.5 text-[11px] ${book === b ? "bg-sky-700" : "bg-slate-800"}`}>{b === "SHADOW" ? "Each strategy" : b === "ALL" ? "All" : "Paper"}</button>
            ))}</span>}>
            {trades.length === 0 ? <div className="text-xs muted">No trades.</div> : (
              <div className="overflow-x-auto">
                <table className="w-full whitespace-nowrap text-[11px]">
                  <thead className="muted"><tr>
                    <th className="text-left">#</th><th className="text-left">Strategy</th><th>In</th><th>Out</th><th className="text-left">Contract</th>
                    <th>Order</th><th>Ask</th><th>Fill</th><th>Slip</th><th>Exit ord</th><th>Bid</th><th>Fill</th><th>Slip</th>
                    <th className="text-left">Reason</th><th>Net ₹</th>
                  </tr></thead>
                  <tbody>
                    {trades.map((t) => (
                      <tr key={`${t.book}${t.ref}`} className="border-t border-[#1f2a4d] text-center">
                        <td className="text-left font-mono">{t.ref}</td><td className="text-left"><StratChip id={t.strategy} /></td>
                        <td>{t.in}</td><td>{t.out}</td><td className="text-left">{t.contract}</td>
                        <td>{f2(t.entry_order)}</td><td>{f2(t.entry_ask)}</td><td>{f2(t.entry_fill)}</td><td>{sg(t.entry_slip)}</td>
                        <td>{f2(t.exit_order)}</td><td>{f2(t.exit_bid)}</td><td>{f2(t.exit_fill)}</td><td>{sg(t.exit_slip)}</td>
                        <td className="text-left">{t.reason}</td><td className={`font-bold ${tone(t.net ?? 0)}`}>{sg(t.net)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </Card>

          {Object.keys(d.summary.strategies).length > 0 && (
            <Card title="Each strategy (its own shadow book)">
              {Object.entries(d.summary.strategies).map(([k, v]) => (
                <div key={k} className="flex items-center justify-between border-t border-[#1f2a4d] pt-1 text-xs first:border-0">
                  <StratChip id={k} />
                  <span className="muted">{v.trades} trade(s) · {v.wins} won · {Object.entries(v.reasons).map(([r, n]) => `${r} ${n}`).join(", ")}</span>
                  <span className={`font-bold ${tone(v.net)}`}>{rupees(v.net)}</span>
                </div>
              ))}
            </Card>
          )}

          <Card title="Signals" right={`${d.signals.length}`}>
            <div className="max-h-80 overflow-auto">
              {d.signals.map((s, i) => (
                <div key={i} className="flex items-start gap-2 border-t border-[#1f2a4d] py-1 text-[11px] first:border-0">
                  <span className="w-10 shrink-0 muted">{s.time}</span>
                  <StratChip id={s.strategy} />
                  <span className="font-semibold">{s.direction === "LONG_CE" ? "CE ▲" : s.direction === "LONG_PE" ? "PE ▼" : ""}</span>
                  <span className={s.traded ? "up" : "muted"}>{s.traded ? "traded" : s.reasons.join("; ")}</span>
                </div>
              ))}
            </div>
          </Card>

          {(d.daily_check?.differences?.length ?? 0) > 0 && (
            <Card title="Paper vs backtest differences">
              {d.daily_check!.differences!.map((x, i) => (
                <div key={i} className="border-t border-[#1f2a4d] py-1 text-[11px] first:border-0"><StratChip id={x.strategy} /> <span className="muted">[{x.category}]</span> {x.detail}</div>
              ))}
            </Card>
          )}

          {d.alerts.length > 0 && (
            <Card title="Warnings">
              {d.alerts.map((a, i) => (
                <div key={i} className="border-t border-[#1f2a4d] py-1 text-[11px] first:border-0"><span className="muted">{a.time} {a.category}</span> {a.message}</div>
              ))}
            </Card>
          )}
        </>
      )}
    </>
  );
}
