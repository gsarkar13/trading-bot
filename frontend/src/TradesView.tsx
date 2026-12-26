// Trades (D97): the month at a glance, the daily check, and every trade or skipped
// signal of a day with its reason.
import { useEffect, useMemo, useState } from "react";
import { get } from "./api";
import { JournalView } from "./JournalView";
import { contractLabel } from "./Live";
import type { SignalOut, TradeOut } from "./types";
import { Card, StratChip, num, outcome, rupees, tone, tradeRef } from "./ui";

interface Check {
  day?: string; skipped?: string; compared?: number; matched?: number; serious?: number;
  differences?: { strategy: string; detail: string; kind: string }[];
  execution?: Record<string, { filled: number; missed_entries: number; avg_entry_slippage_inr: number | null; avg_entry_slippage_pct: number | null }>;
  alerts?: Record<string, number>; left_open?: string[];
  test_pilot?: { trades: number; net: number };
}

const BOOKS = [
  { id: "PAPER", label: "Paper book" },
  { id: "REAL", label: "Real money" },
  { id: "SHADOW", label: "Per strategy" },
  { id: "TEST", label: "Test pilot" },
] as const;
type Book = (typeof BOOKS)[number]["id"];
const inBook = (b: string, want: Book) => (want === "SHADOW" ? b.startsWith("SHADOW:") : b === want);

function DailyCheck() {
  const [c, setC] = useState<Check | null>(null);
  useEffect(() => { get<Check>("/api/daily-check").then(setC).catch(() => setC({})); }, []);
  if (!c || !c.day) return null;
  const day = new Date(`${c.day}T12:00:00+05:30`).toLocaleDateString("en-IN", { weekday: "short", day: "2-digit", month: "short" });
  const ex = c.execution?.PAPER ?? c.execution?.SHADOW;
  const bad = (c.serious ?? 0) > 0 || (c.left_open?.length ?? 0) > 0;
  return (
    <section className="space-y-1 rounded-2xl border p-3" style={{ background: bad ? "#2a1510" : "#1e1b4b", borderColor: bad ? "#9a3412" : "#4338ca" }}>
      <div className="text-xs font-extrabold" style={{ color: bad ? "#fdba74" : "#c7d2fe" }}>Daily check · {day}</div>
      {c.skipped ? <div className="text-sm">{c.skipped}</div> : (
        <div className="text-sm">
          Paper vs backtest: <b>{c.matched} of {c.compared}</b> trade(s) match.
          {ex && <> Entries filled {ex.filled}, missed {ex.missed_entries}{ex.avg_entry_slippage_inr !== null && <>, average slippage ₹{ex.avg_entry_slippage_inr.toFixed(2)}</>}.</>}
        </div>
      )}
      {(c.differences ?? []).slice(0, 3).map((d, i) => <div key={i} className="text-xs muted">• {d.strategy}: {d.detail}</div>)}
    </section>
  );
}

interface CalDay {
  kind: "holiday" | "weekend_holiday" | "settlement" | "special";
  name: string;
  special?: string;
}

const isWeekend = (d: string) => [5, 6].includes((new Date(`${d}T12:00:00`).getDay() + 6) % 7);

function Calendar({
  month,
  byDay,
  calDays,
  pick,
  picked,
}: {
  month: string;
  byDay: Map<string, number>;
  calDays: Record<string, CalDay>;
  pick: (d: string) => void;
  picked: string;
}) {
  const [y, m] = month.split("-").map(Number);
  const days = new Date(y, m, 0).getDate();
  const first = (new Date(y, m - 1, 1).getDay() + 6) % 7; // Monday first
  const cells: (string | null)[] = [...Array(first).fill(null)];
  for (let d = 1; d <= days; d++) cells.push(`${month}-${String(d).padStart(2, "0")}`);
  return (
    <div className="grid grid-cols-7 gap-1">
      {["M", "T", "W", "T", "F", "S", "S"].map((d, i) => (
        <span
          key={i}
          className="text-center text-[10px] font-bold"
          style={{ color: i >= 5 ? "#fbbf24" : "#9aa6c4" }}
        >
          {d}
        </span>
      ))}
      {cells.map((d, i) => {
        if (!d) return <span key={i} />;
        const v = byDay.get(d);
        const info = calDays[d];
        const isHol = info?.kind === "holiday" || info?.kind === "weekend_holiday";
        const isSettle = info?.kind === "settlement";
        const wk = isWeekend(d);
        const bg =
          v !== undefined
            ? v >= 0
              ? "#14532d"
              : "#7c2d12"
            : isHol
              ? "#422006"
              : wk
                ? "#0f152a"
                : "#1f2a4d";
        const fg =
          v !== undefined
            ? v >= 0
              ? "#bbf7d0"
              : "#fed7aa"
            : isHol
              ? "#fde047"
              : wk
                ? "#94a3b8"
                : "#9aa6c4";
        const border = isHol
          ? "1px solid #eab308"
          : isSettle && v === undefined
            ? "1px dashed #38bdf8"
            : wk && v === undefined
              ? "1px dashed #2b3963"
              : "1px solid transparent";
        const sub =
          v !== undefined
            ? Math.abs(v) >= 1000
              ? `${(v / 1000).toFixed(1)}k`
              : v.toFixed(0)
            : isHol
              ? "Hol"
              : wk
                ? "Off"
                : isSettle
                  ? "Setl"
                  : null;
        const tip = info
          ? `${info.kind === "settlement" ? "Settlement holiday (trading open)" : info.kind === "special" ? "Special session" : "NSE Holiday"}: ${info.name}${info.special ? ` (${info.special})` : ""}`
          : wk
            ? "Weekend (market closed)"
            : "";
        return (
          <button
            key={d}
            onClick={() => pick(d)}
            title={tip}
            aria-label={`${d}${tip ? ` ${tip}` : ""}${v === undefined ? "" : ` ${rupees(v)}`}`}
            className={`flex h-10 flex-col items-center justify-center rounded-lg text-[11px] font-bold ${picked === d ? "ring-2 ring-sky-400" : ""}`}
            style={{ background: bg, color: fg, border }}
          >
            {Number(d.slice(8))}
            {sub && <span className="text-[9px] font-semibold leading-none">{sub}</span>}
          </button>
        );
      })}
    </div>
  );
}

/** Trades screen: the day-by-day trades, or the detailed journal (D114). */
export function TradesView({ today }: { today: string }) {
  const [view, setView] = useState<"trades" | "journal">(() => {
    try { return localStorage.getItem("trades_view") === "journal" ? "journal" : "trades"; } catch { return "trades"; }
  });
  const pick = (v: "trades" | "journal") => {
    setView(v);
    try { localStorage.setItem("trades_view", v); } catch { /* private mode */ }
  };
  return (
    <>
      <div className="flex gap-1.5">
        {(["trades", "journal"] as const).map((v) => (
          <button key={v} onClick={() => pick(v)} className={`pill px-4 py-1.5 font-bold ${view === v ? "bg-sky-700 text-white" : "bg-[#131a33] muted"}`}>
            {v === "trades" ? "Trades" : "📒 Journal"}
          </button>
        ))}
      </div>
      {view === "journal" ? <JournalView today={today} /> : <TradesList today={today} />}
    </>
  );
}

function TradesList({ today }: { today: string }) {
  const [trades, setTrades] = useState<TradeOut[]>([]);
  const [signals, setSignals] = useState<SignalOut[]>([]);
  const [book, setBook] = useState<Book>("PAPER");
  const [picked, setPicked] = useState(today);
  const [month, setMonth] = useState(today.slice(0, 7));
  const [calDays, setCalDays] = useState<Record<string, CalDay>>({});
  useEffect(() => {
    const load = () => {
      get<TradeOut[]>("/api/trades?limit=2000").then(setTrades).catch(() => undefined);
      get<SignalOut[]>("/api/signals?limit=500").then(setSignals).catch(() => undefined);
    };
    load();
    const t = setInterval(load, 20_000);
    return () => clearInterval(t);
  }, []);
  useEffect(() => {
    let alive = true;
    get<{ month: string; days: Record<string, CalDay> }>(`/api/calendar?month=${month}`)
      .then((r) => {
        if (alive) setCalDays(r.days ?? {});
      })
      .catch(() => {
        if (alive) setCalDays({});
      });
    return () => {
      alive = false;
    };
  }, [month]);
  const mine = useMemo(() => trades.filter((t) => inBook(t.book, book)), [trades, book]);
  const byDay = useMemo(() => {
    const m = new Map<string, number>();
    for (const t of mine) {
      const d = t.exit_at.slice(0, 10);
      m.set(d, (m.get(d) ?? 0) + (num(t.net) ?? 0));
    }
    return m;
  }, [mine]);
  const monthNet = [...byDay.entries()].filter(([d]) => d.startsWith(month)).reduce((a, [, v]) => a + v, 0);
  const dayTrades = mine.filter((t) => t.exit_at.slice(0, 10) === picked);
  const skipped = book === "TEST" ? [] : signals.filter((x) => x.at.slice(0, 10) === picked && !x.outcome.startsWith("OPENED") && !x.outcome.startsWith("TEST"));
  const pickedInfo = calDays[picked];
  const pickedWeekend = isWeekend(picked);
  const monthHolidays = Object.entries(calDays).filter(([d]) => d.startsWith(month));
  const shift = (k: number) => {
    const [y, m] = month.split("-").map(Number);
    const d = new Date(y, m - 1 + k, 1);
    setMonth(`${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}`);
  };
  const label = new Date(`${month}-15T12:00:00`).toLocaleDateString("en-IN", { month: "long", year: "numeric" });
  const dayNet = dayTrades.reduce((a, t) => a + (num(t.net) ?? 0), 0);
  return (
    <>
      <div className="flex gap-1.5 overflow-x-auto">
        {BOOKS.map((b) => (
          <button key={b.id} onClick={() => setBook(b.id)}
            className={`pill shrink-0 px-3 py-1.5 ${book === b.id ? "bg-[#1e2a4a] text-sky-300" : "bg-[#131a33] muted"}`}>{b.label}</button>
        ))}
      </div>
      <DailyCheck />
      <Card
        title={<span className="flex items-center gap-2"><button className="btn min-h-0 px-2 py-0.5" aria-label="Previous month" onClick={() => shift(-1)}>‹</button>{label}<button className="btn min-h-0 px-2 py-0.5" aria-label="Next month" onClick={() => shift(1)}>›</button></span>}
        right={<span className={`font-bold ${tone(monthNet)}`}>{rupees(monthNet)}</span>}
      >
        <Calendar month={month} byDay={byDay} calDays={calDays} pick={setPicked} picked={picked} />
        <div className="flex flex-wrap gap-x-3 gap-y-1 text-[11px] muted">
          <span><span className="up">■</span> profit day</span>
          <span><span className="down">■</span> loss day</span>
          <span><span style={{ color: "#eab308" }}>■</span> holiday</span>
          <span><span style={{ color: "#64748b" }}>▢</span> weekend</span>
          <span>■ no trade</span>
        </div>
        {monthHolidays.length > 0 && (
          <div className="flex flex-wrap gap-1.5 pt-1">
            {monthHolidays.map(([d, info]) => {
              const isSettle = info.kind === "settlement";
              const short = new Date(`${d}T12:00:00`).toLocaleDateString("en-IN", { day: "numeric", month: "short" });
              return (
                <button
                  key={d}
                  onClick={() => setPicked(d)}
                  className="rounded-full px-2.5 py-0.5 text-[11px] font-semibold"
                  style={
                    isSettle
                      ? { background: "#0c2238", border: "1px dashed #38bdf8", color: "#bae6fd" }
                      : { background: "#422006", border: "1px solid #eab308", color: "#fde047" }
                  }
                >
                  {short} · {info.name}{isSettle ? " (settlement)" : info.kind === "weekend_holiday" ? " (weekend)" : ""}
                </button>
              );
            })}
          </div>
        )}
      </Card>
      <div className="flex items-center justify-between px-1">
        <span className="text-sm font-extrabold">{new Date(`${picked}T12:00:00`).toLocaleDateString("en-IN", { weekday: "long", day: "numeric", month: "short" })}</span>
        <span className={`text-sm font-bold ${tone(dayNet)}`}>{dayTrades.length ? `${dayTrades.length} trade${dayTrades.length === 1 ? "" : "s"} · ${rupees(dayNet)}` : ""}</span>
      </div>
      {pickedInfo ? (
        <div
          className="rounded-2xl border px-3 py-2 text-xs font-semibold"
          style={
            pickedInfo.kind === "settlement"
              ? { background: "#0c2238", borderColor: "#38bdf8", color: "#bae6fd" }
              : { background: "#422006", borderColor: "#eab308", color: "#fef08a" }
          }
        >
          {pickedInfo.kind === "settlement"
            ? `Settlement holiday · ${pickedInfo.name} (trading open)`
            : pickedInfo.kind === "special"
              ? `Special session · ${pickedInfo.name}`
              : `${pickedInfo.kind === "weekend_holiday" ? "NSE Weekend Holiday" : "NSE Holiday"} · ${pickedInfo.name} — market closed`}
          {pickedInfo.special ? ` · ${pickedInfo.special}` : ""}
        </div>
      ) : pickedWeekend ? (
        <div className="rounded-2xl border border-[#2b3963] bg-[#0f152a] px-3 py-2 text-xs font-semibold text-[#94a3b8]">
          Weekend · market closed
        </div>
      ) : null}
      {dayTrades.length === 0 && skipped.length === 0 && !pickedInfo && !pickedWeekend && (
        <div className="card text-xs muted">Nothing on this day.</div>
      )}
      {dayTrades.map((t) => {
        const mins = Math.round((Date.parse(t.exit_at) - Date.parse(t.entry_at)) / 60000);
        return (
          <div key={t.id} className="space-y-1 rounded-2xl border border-[#22305a] bg-[#131a33] px-3 py-2.5">
            <div className="flex items-center justify-between gap-2">
              <span className="flex min-w-0 items-center gap-2 text-[13px] font-bold">
                <span className="muted">{t.entry_at.slice(11, 16)}</span><StratChip id={t.strategy} />
                {t.uid && <span className="muted font-mono text-[11px]">{tradeRef(t.uid)}</span>}
              </span>
              <span className={`text-sm font-extrabold ${tone(t.net)}`}>{rupees(t.net)}</span>
            </div>
            <div className="flex flex-wrap justify-between gap-x-2 text-[11px] muted">
              <span>{contractLabel(t.instrument)} · {t.entry} → {t.exit} · {mins} min</span>
              <span>charges ₹{num(t.charges_total)?.toFixed(0)}{t.book.startsWith("SHADOW") ? "" : ` · ${t.book}`}</span>
            </div>
          </div>
        );
      })}
      {skipped.length > 0 && (
        <Card title="Signals not taken" right={`${skipped.length}`}>
          {skipped.slice(0, 40).map((x) => (
            <div key={x.uid} className="flex items-start gap-2 border-t border-[#1f2a4d] pt-2 text-xs first:border-0 first:pt-0">
              <span className="w-11 shrink-0 font-semibold muted">{x.at.slice(11, 16)}</span>
              <div className="min-w-0 flex-1 space-y-1"><StratChip id={x.strategy} /><div className="muted">{outcome(x.outcome)}</div></div>
            </div>
          ))}
        </Card>
      )}
    </>
  );
}
