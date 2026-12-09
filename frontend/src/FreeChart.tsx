import { useEffect, useState } from "react";
import { get } from "./api";
import { contractLabel } from "./Live";
import { PriceChart, type ChartData, type Level, type Line, type Pane } from "./PriceChart";
import {
  CATALOG, atr, bollinger, ema, label, macd, rsi, sma, supertrend, toPts, volumeProfile, vwap,
  type Indicator, type IndicatorType, type OHLCV,
} from "./indicators";

export interface FreeTab { id: string; key: string; tf: string; days: number; ind: Indicator[] }

interface BarsOut { bars: OHLCV[]; prior_day: { high: number; low: number; close: number } | null; note: string | null }
interface Strikes { underlying: string; spot: number | null; expiries: { date: string; strikes: number[] }[] }

const COLORS = ["#38bdf8", "#f59e0b", "#a78bfa", "#f472b6", "#34d399", "#fb7185"];
// bars per session at each timeframe, to fetch enough history for the indicators to settle
const PER_DAY: Record<string, number> = { "1": 375, "3": 125, "5": 75, "15": 25, "60": 7, D: 1 };

export const tabTitle = (t: FreeTab) => {
  const k = t.key.startsWith("INDEX|") ? t.key.slice(6) : contractLabel(t.key);
  return `${k} ${t.tf === "D" ? "1D" : `${t.tf}m`}`;
};

export const newTab = (): FreeTab => ({
  id: Math.random().toString(36).slice(2, 9),
  key: "INDEX|NIFTY", tf: "5", days: 2,
  ind: [{ type: "EMA", n: 20 }, { type: "VWAP" }, { type: "VOL" }],
});

function build(b: OHLCV[], ind: Indicator[], pd: BarsOut["prior_day"], cutoff: number): ChartData {
  const close = b.map((x) => x.close);
  const lines: Line[] = [];
  const panes: Pane[] = [];
  const levels: Level[] = [];
  let c = 0;
  const color = () => COLORS[c++ % COLORS.length];
  for (const i of ind) {
    switch (i.type) {
      case "EMA": lines.push({ name: label(i), color: color(), points: toPts(b, ema(close, i.n ?? 20)) }); break;
      case "SMA": lines.push({ name: label(i), color: color(), points: toPts(b, sma(close, i.n ?? 50)) }); break;
      case "VWAP": lines.push({ name: "VWAP", color: "#e2e8f0", dashed: true, points: toPts(b, vwap(b)) }); break;
      case "BB": {
        const x = bollinger(close, i.n ?? 20, i.k ?? 2), col = color();
        lines.push({ name: label(i), color: col, points: toPts(b, x.upper) }, { name: "", color: col, dashed: true, points: toPts(b, x.mid) }, { name: "", color: col, points: toPts(b, x.lower) });
        break;
      }
      case "ST": {
        const x = supertrend(b, i.n ?? 10, i.k ?? 3);
        lines.push(
          { name: label(i), color: "#22c55e", points: toPts(b, x.value.map((v, j) => (x.up[j] ? v : null))) },
          { name: "", color: "#ef4444", points: toPts(b, x.value.map((v, j) => (x.up[j] ? null : v))) },
        );
        break;
      }
      case "PDHL":
        if (pd) levels.push({ price: pd.high, color: "#22c55e", title: "PDH", dashed: true }, { price: pd.low, color: "#ef4444", title: "PDL", dashed: true });
        break;
      case "VOL":
        panes.push({ id: "vol", hist: { name: "Volume", points: b.map((x) => ({ time: x.time, value: x.volume, color: x.close >= x.open ? "#22c55e66" : "#ef444466" })) } });
        break;
      case "RSI": panes.push({ id: "rsi", lines: [{ name: label(i), color: "#a78bfa", points: toPts(b, rsi(close, i.n ?? 14)) }], refs: [30, 70] }); break;
      case "MACD": {
        const m = macd(close);
        panes.push({
          id: "macd",
          hist: { name: "MACD", points: b.flatMap((x, j) => (m.hist[j] === null ? [] : [{ time: x.time, value: Math.round((m.hist[j] as number) * 100) / 100, color: (m.hist[j] as number) >= 0 ? "#22c55e88" : "#ef444488" }])) },
          lines: [{ name: "MACD", color: "#38bdf8", points: toPts(b, m.line) }, { name: "signal", color: "#f59e0b", points: toPts(b, m.signal) }],
          refs: [0],
        });
        break;
      }
      case "ATR": panes.push({ id: "atr", lines: [{ name: label(i), color: "#f472b6", points: toPts(b, atr(b, i.n ?? 14)) }] }); break;
      case "VP": break;  // drawn from the bars shown, below
    }
  }
  // indicators were computed on the extra history; show only the asked-for days
  const keep = <T extends { time: number }>(xs: T[]) => xs.filter((x) => x.time >= cutoff);
  // volume profile of the candles on screen (an index: the near-month future's volume)
  const profile = ind.some((i) => i.type === "VP") ? volumeProfile(keep(b)) : null;
  if (profile)
    levels.push(
      { price: profile.poc, color: "#f59e0b", title: "POC" },
      { price: profile.vah, color: "#38bdf8", title: "VAH", dashed: true },
      { price: profile.val, color: "#38bdf8", title: "VAL", dashed: true },
    );
  return {
    profile,
    bars: keep(b),
    lines: lines.map((l) => ({ ...l, points: keep(l.points) })),
    panes: panes.map((p) => ({ ...p, lines: p.lines?.map((l) => ({ ...l, points: keep(l.points) })), hist: p.hist && { ...p.hist, points: keep(p.hist.points) } })),
    levels,
  };
}

function OptionPicker({ onPick }: { onPick: (key: string) => void }) {
  const [u, setU] = useState("NIFTY");
  const [s, setS] = useState<Strikes | null>(null);
  const [exp, setExp] = useState("");
  const [ot, setOt] = useState<"CE" | "PE">("CE");
  const [strike, setStrike] = useState<number | null>(null);
  useEffect(() => {
    get<Strikes>(`/api/option-strikes?u=${u}`).then((x) => {
      setS(x);
      setExp(x.expiries[0]?.date ?? "");
    }).catch(() => setS(null));
  }, [u]);
  const strikes = s?.expiries.find((e) => e.date === exp)?.strikes ?? [];
  const spot = s?.spot ?? null;
  const atmI = spot === null || !strikes.length ? -1 : strikes.reduce((bi, k, i) => (Math.abs(k - spot) < Math.abs(strikes[bi] - spot) ? i : bi), 0);
  const pick = (k: number) => onPick(`OPT|${u}|${exp}|${k}|${ot}`);
  // ITM for a call is the strike below spot; for a put, above
  const by = (shift: number) => strikes[atmI + (ot === "CE" ? -shift : shift)];
  return (
    <div className="flex flex-wrap items-center gap-2 rounded border border-slate-800 p-2 text-xs">
      <select className="inp text-xs" value={u} onChange={(e) => setU(e.target.value)}>
        {["NIFTY", "BANKNIFTY"].map((x) => <option key={x}>{x}</option>)}
      </select>
      <select className="inp text-xs" value={exp} onChange={(e) => setExp(e.target.value)}>
        {(s?.expiries ?? []).map((e) => <option key={e.date} value={e.date}>{e.date}</option>)}
      </select>
      {(["CE", "PE"] as const).map((x) => (
        <button key={x} className={`pill ${x === ot ? (x === "CE" ? "bg-emerald-700" : "bg-red-700") : "bg-slate-800"}`} onClick={() => setOt(x)}>{x}</button>
      ))}
      {atmI >= 0 && (
        <>
          <button className="btn text-xs" onClick={() => by(1) !== undefined && pick(by(1))}>1 ITM</button>
          <button className="btn text-xs" onClick={() => pick(strikes[atmI])}>ATM {strikes[atmI]}</button>
          <button className="btn text-xs" onClick={() => by(-1) !== undefined && pick(by(-1))}>1 OTM</button>
        </>
      )}
      <select className="inp text-xs" value={strike ?? ""} onChange={(e) => setStrike(Number(e.target.value))}>
        <option value="">strike…</option>
        {strikes.map((k) => <option key={k} value={k}>{k}{k === strikes[atmI] ? " (ATM)" : ""}</option>)}
      </select>
      <button className="btn text-xs" disabled={strike === null} onClick={() => strike !== null && pick(strike)}>chart it</button>
      {spot !== null && <span className="text-slate-500">spot {spot.toFixed(2)}</span>}
    </div>
  );
}

/** One free chart tab (plan items A and C): any index or option, any timeframe, any indicators. */
export function FreeChart({ tab, onChange, pick = false }: { tab: FreeTab; onChange: (t: FreeTab) => void; pick?: boolean }) {
  const [picking, setPicking] = useState(pick);
  const [note, setNote] = useState<string | null>(null);
  const isOpt = tab.key.startsWith("OPT|");
  const set = (p: Partial<FreeTab>) => onChange({ ...tab, ...p });
  const has = new Set(tab.ind.map((i) => i.type));
  return (
    <div className="space-y-3">
      <div className="card space-y-2 text-xs">
        <div className="flex flex-wrap items-center gap-2">
          {["NIFTY", "BANKNIFTY", "INDIAVIX"].map((x) => (
            <button key={x} className={`pill ${tab.key === `INDEX|${x}` ? "bg-sky-700" : "bg-slate-800"}`} onClick={() => { set({ key: `INDEX|${x}` }); setPicking(false); }}>{x}</button>
          ))}
          <button className={`pill ${isOpt || picking ? "bg-sky-700" : "bg-slate-800"}`} onClick={() => setPicking(!picking)}>
            {isOpt ? contractLabel(tab.key) : "option…"}
          </button>
          <span className="text-slate-600">|</span>
          {["1", "3", "5", "15", "60", "D"].map((x) => (
            <button key={x} className={`pill ${x === tab.tf ? "bg-sky-700" : "bg-slate-800"}`} onClick={() => set({ tf: x })}>{x === "D" ? "1D" : `${x}m`}</button>
          ))}
          <span className="text-slate-600">|</span>
          {(tab.tf === "D" ? [30, 60, 120] : isOpt ? [1, 2, 5] : [1, 2, 5, 10]).map((x) => (
            <button key={x} className={`pill ${x === tab.days ? "bg-sky-700" : "bg-slate-800"}`} onClick={() => set({ days: x })}>{x}d</button>
          ))}
        </div>
        {picking && <OptionPicker onPick={(k) => { set({ key: k, days: Math.min(tab.days, 5) }); setPicking(false); }} />}
        <div className="flex flex-wrap items-center gap-1">
          {tab.ind.map((i, j) => (
            <span key={j} className="pill flex items-center gap-1 bg-slate-800">
              {i.type === "VP" ? "Vol profile" : label(i).split(" ")[0]}
              {i.n !== undefined && i.type !== "MACD" && (
                <input className="w-12 rounded bg-slate-700 px-1" type="number" min={1} value={i.n}
                  onChange={(e) => set({ ind: tab.ind.map((x, k) => (k === j ? { ...x, n: Math.max(1, Number(e.target.value) || 1) } : x)) })} />
              )}
              <button className="text-slate-400 hover:text-red-400" onClick={() => set({ ind: tab.ind.filter((_, k) => k !== j) })}>×</button>
            </span>
          ))}
          <select className="inp text-xs" value="" onChange={(e) => {
            const c = CATALOG.find((x) => x.type === (e.target.value as IndicatorType));
            if (c) set({ ind: [...tab.ind, { type: c.type, n: c.n, k: c.k }] });
          }}>
            <option value="">+ indicator</option>
            {CATALOG.filter((c) => !c.pane || !has.has(c.type) || c.type === "EMA").map((c) => <option key={c.type} value={c.type}>{c.label}</option>)}
          </select>
          {!isOpt && (has.has("VWAP") || has.has("VP") || has.has("VOL")) && <span className="text-slate-500">volume, VWAP and profile use the near-month future's volume (an index has none)</span>}
          {note && <span className="text-amber-400">{note}</span>}
        </div>
      </div>
      <PriceChart
        title={tabTitle(tab)}
        height={380 + 90 * tab.ind.filter((i) => CATALOG.find((c) => c.type === i.type)?.pane).length}
        everyMs={tab.tf === "1" ? 5000 : 15000}
        deps={[tab.key, tab.tf, tab.days, JSON.stringify(tab.ind)]}
        load={() => {
          const warm = Math.ceil(250 / PER_DAY[tab.tf]) + 1;  // enough for EMA200-class lines
          const days = isOpt ? tab.days : tab.days + warm;
          return get<BarsOut>(`/api/bars?key=${encodeURIComponent(tab.key)}&tf=${tab.tf}&days=${days}`).then((x) => {
            setNote(x.note ? "showing the last data: broker busy, trading comes first" : null);
            const dates = [...new Set(x.bars.map((b) => new Date(b.time * 1000).toLocaleDateString("en-CA", { timeZone: "Asia/Kolkata" })))];
            const first = dates[Math.max(0, dates.length - tab.days)];
            const cutoff = first ? Date.parse(`${first}T00:00:00+05:30`) / 1000 : 0;
            return build(x.bars, tab.ind, x.prior_day, tab.tf === "D" ? 0 : cutoff);
          });
        }}
      />
    </div>
  );
}

/** A chart tab whose settings are remembered on this device (Charts > Index / Option). */
function useSaved(name: string, make: () => FreeTab): [FreeTab, (t: FreeTab) => void] {
  const [t, setT] = useState<FreeTab>(() => {
    try {
      const raw = localStorage.getItem(name);
      if (raw) return JSON.parse(raw) as FreeTab;
    } catch { /* private mode */ }
    return make();
  });
  const save = (x: FreeTab) => {
    setT(x);
    try { localStorage.setItem(name, JSON.stringify(x)); } catch { /* private mode */ }
  };
  return [t, save];
}

/** Charts > Index: any index, timeframe and indicators; volume profile on by default. */
export function IndexChart() {
  const [t, save] = useSaved("chart_index_v2", () => ({
    id: "index", key: "INDEX|NIFTY", tf: "5", days: 2,
    ind: [{ type: "EMA", n: 200 }, { type: "VWAP" }, { type: "PDHL" }, { type: "VP" }, { type: "VOL" }],
  }));
  return <FreeChart tab={t} onChange={save} />;
}

/** Charts > Option: an option's own candles; starts on today's ATM call of the nearest
 *  expiry, and goes back to it when the saved contract has expired. */
export function OptionChart() {
  const [t, save] = useSaved("chart_option_v1", () => ({
    id: "option", key: "", tf: "1", days: 1, ind: [{ type: "VWAP" }, { type: "VP" }, { type: "VOL" }],
  }));
  const today = new Date().toLocaleDateString("en-CA", { timeZone: "Asia/Kolkata" });
  const stale = !t.key.startsWith("OPT|") || (t.key.split("|")[2] ?? "") < today;
  useEffect(() => {
    if (!stale) return;
    get<Strikes>("/api/option-strikes?u=NIFTY").then((x) => {
      const e = x.expiries.find((y) => y.date >= today) ?? x.expiries[0];
      if (!e || x.spot === null) return;
      const atm = e.strikes.reduce((a, k) => (Math.abs(k - (x.spot as number)) < Math.abs(a - (x.spot as number)) ? k : a), e.strikes[0]);
      save({ ...t, key: `OPT|NIFTY|${e.date}|${atm}|CE` });
    }).catch(() => undefined);
  }, [stale]);
  if (stale) return <div className="card text-xs muted">Finding today's at-the-money option…</div>;
  return <FreeChart tab={t} onChange={save} />;
}
