import { useEffect, useState } from "react";
import { get } from "./api";
import { FreeChart, newTab, tabTitle, type FreeTab } from "./FreeChart";
import { PriceChart, type ChartData, type Hist, type Level, type Line, type Mark } from "./PriceChart";

interface StratChart {
  bars: ChartData["bars"]; lines: Line[]; hist: Hist | null; marks: Mark[]; levels: Level[];
  now: Record<string, unknown>;
}

// the strategies that have code (the others are placeholders in the Strategies tab)
const STRATS: { id: string; name: string }[] = [
  { id: "ema200_hammer_rvol_oi", name: "EMA200 hammer + RVOL + OI" },
  { id: "pdh_pdl_breakout", name: "PDH/PDL breakout" },
  { id: "pivot_r1s1_15m", name: "Pivot R1/S1 15m" },
  { id: "pivot_cpr_15m", name: "Narrow CPR 15m" },
  { id: "camarilla_breakout_5m", name: "Camarilla H4/L4 5m" },
  { id: "ema9_21_15m", name: "EMA 9/21 15m" },
  { id: "ema200_reversal_1m", name: "EMA200 1m pullback, vol > each of 3" },
  { id: "ema200_reversal_1m_last1", name: "EMA200 1m pullback, vol > last" },
  { id: "ema200_reversal_1m_avg3", name: "EMA200 1m pullback, vol > avg of 3" },
  { id: "pdh_pdl_reversal_15m", name: "PDH/PDL reversal 15m" },
  { id: "pdh_pdl_reversal_1m", name: "PDH/PDL reversal, 1m pullback" },
];

const yes = (v: unknown) => (v ? <span className="text-emerald-400">yes</span> : <span className="text-slate-500">no</span>);
const num = (v: unknown, d = 2) => (typeof v === "number" ? v.toFixed(d) : "-");

function Now({ sid, now }: { sid: string; now: Record<string, unknown> }) {
  const rows: [string, React.ReactNode][] =
    sid === "ema200_hammer_rvol_oi"
      ? [
          ["warmed up", yes(now.ready)],
          ["15m trend", <span key="t" className={now.trend === "bull" ? "text-emerald-400" : now.trend === "bear" ? "text-red-400" : ""}>{String(now.trend ?? "-")}</span>],
          ["EMA200 (1m)", num(now.ema)],
          ["EMA200 (15m)", num(now.ema15)],
          ["touch band ±", num(now.tol)],
          ["touched the EMA", yes(now.touch)],
          ["hammer / star", yes(now.pattern)],
          ["RVOL", num(now.rvol)],
          ["ATR14", num(now.atr)],
          ["all conditions (before OI)", yes(now.setup)],
        ]
      : sid !== "pdh_pdl_breakout"
      ? Object.entries(now).map(([k, v]): [string, React.ReactNode] => [
          k === "ready" ? "warmed up" : k.replace(/_/g, " "),
          typeof v === "boolean" ? yes(v) : typeof v === "number" ? num(v) : String(v ?? "-"),
        ])
      : [
          ["warmed up", yes(now.ready)],
          ["PDH", num(now.pdh)],
          ["PDL", num(now.pdl)],
          ["buffer (ATR x k)", num(now.buffer)],
          ["buy CE above", num(now.up)],
          ["buy PE below", num(now.dn)],
          ["ATR14", num(now.atr)],
        ];
  return (
    <div className="card text-xs">
      <h3 className="mb-1 text-sm font-semibold">Conditions on the latest candle</h3>
      <dl className="grid grid-cols-2 gap-x-4 sm:grid-cols-3 lg:grid-cols-5">
        {rows.map(([k, v]) => (
          <div key={k} className="flex justify-between gap-2 border-b border-slate-800/60 py-0.5">
            <dt className="text-slate-500">{k}</dt>
            <dd>{v}</dd>
          </div>
        ))}
      </dl>
    </div>
  );
}

function StrategyChart({ sid, underlyings }: { sid: string; underlyings: string[] }) {
  const [u, setU] = useState(underlyings[0] ?? "NIFTY");
  const [tf, setTf] = useState(1);
  const [days, setDays] = useState(1);
  const [d, setD] = useState<StratChart | null>(null);
  return (
    <div className="space-y-3">
      <div className="card flex flex-wrap items-center gap-2 text-xs">
        {underlyings.map((x) => (
          <button key={x} className={`pill ${x === u ? "bg-sky-700" : "bg-slate-800"}`} onClick={() => setU(x)}>{x}</button>
        ))}
        <span className="text-slate-600">|</span>
        {[1, 3, 5, 15].map((x) => (
          <button key={x} className={`pill ${x === tf ? "bg-sky-700" : "bg-slate-800"}`} onClick={() => setTf(x)}>{x}m</button>
        ))}
        <span className="text-slate-600">|</span>
        {[1, 2, 5].map((x) => (
          <button key={x} className={`pill ${x === days ? "bg-sky-700" : "bg-slate-800"}`} onClick={() => setDays(x)}>{x}d</button>
        ))}
        <span className="flex flex-wrap gap-2 text-slate-400">
          {(d?.lines ?? []).filter((l) => l.name).map((l) => (
            <span key={l.name} className="flex items-center gap-1">
              <span className="inline-block h-0.5 w-4" style={{ background: l.color }} />{l.name}
            </span>
          ))}
          {d?.hist && <span>bars below: {d.hist.name} (green = above {d.hist.threshold})</span>}
        </span>
      </div>
      <PriceChart
        title={`${STRATS.find((s) => s.id === sid)?.name ?? sid} · ${u} · ${tf}m`}
        height={420}
        everyMs={15000}
        deps={[sid, u, tf, days]}
        load={() =>
          get<StratChart>(`/api/strategy-chart?sid=${sid}&u=${u}&tf=${tf}&days=${days}`).then((x) => {
            setD(x);
            return { bars: x.bars, lines: x.lines, hist: x.hist, marks: x.marks, levels: x.levels };
          })
        }
      />
      {d && <Now sid={sid} now={d.now} />}
      <p className="text-xs text-slate-500">
        The lines are computed by the strategy's own indicator code with its current settings, so this is what the
        strategy sees. Markers: circles = pattern candles (✓ = every condition met before the OI check), arrows = signals
        (with the outcome), squares = exits of its measurement (shadow) trades. Updates every 15 s.
      </p>
    </div>
  );
}

const loadTabs = (): FreeTab[] => {
  try { return JSON.parse(localStorage.getItem("freeCharts") ?? "[]") as FreeTab[]; } catch { return []; }
};

/** The Charts tab: one sub-tab per strategy (plan item B), plus any number of free
 * charts added with + (plan items A and C), remembered in this browser. */
export function StrategyCharts({ underlyings }: { underlyings: string[] }) {
  const [sel, setSel] = useState(STRATS[0].id);
  const [tabs, setTabs] = useState<FreeTab[]>(loadTabs);
  useEffect(() => {
    try { localStorage.setItem("freeCharts", JSON.stringify(tabs)); } catch { /* private mode */ }
  }, [tabs]);
  const free = tabs.find((t) => t.id === sel);
  return (
    <div className="space-y-3">
      <nav className="flex flex-wrap gap-1">
        {STRATS.map((s) => (
          <button key={s.id} className={`pill ${s.id === sel ? "bg-violet-700" : "bg-slate-800"}`} onClick={() => setSel(s.id)}>{s.name}</button>
        ))}
        {tabs.map((t) => (
          <span key={t.id} className={`pill flex items-center gap-1 ${t.id === sel ? "bg-sky-700" : "bg-slate-800"}`}>
            <button onClick={() => setSel(t.id)}>{tabTitle(t)}</button>
            <button className="text-slate-300 hover:text-red-300" title="close"
              onClick={() => { setTabs(tabs.filter((x) => x.id !== t.id)); if (sel === t.id) setSel(STRATS[0].id); }}>×</button>
          </span>
        ))}
        <button className="pill bg-slate-800 font-bold" title="add a chart" onClick={() => { const t = newTab(); setTabs([...tabs, t]); setSel(t.id); }}>+ chart</button>
      </nav>
      {free ? (
        <FreeChart key={free.id} tab={free} onChange={(t) => setTabs(tabs.map((x) => (x.id === t.id ? t : x)))} />
      ) : (
        <StrategyChart key={sel} sid={sel} underlyings={underlyings} />
      )}
    </div>
  );
}
