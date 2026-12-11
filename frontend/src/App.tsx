import { ServerBar } from "./ServerView";
import { useEffect, useState } from "react";
import { ApiError, get, post } from "./api";
import { IndexChart, OptionChart } from "./FreeChart";
import { Live } from "./Live";
import { More } from "./More";
import { OptionChain } from "./OptionChain";
import { StrategiesView } from "./StrategiesView";
import { StrategyCharts } from "./StrategyCharts";
import { Today } from "./Today";
import { TradesView } from "./TradesView";
import type { SignalOut, Status } from "./types";
import { ICONS, Shell, type NavItem } from "./ui";

export function Login({ done, title = "Algo Desk" }: { done: () => void; title?: string }) {
  const [pw, setPw] = useState("");
  const [err, setErr] = useState<string | null>(null);
  return (
    <form className="card mx-4 mt-24 space-y-3 sm:mx-auto sm:max-w-sm" onSubmit={(e) => {
      e.preventDefault();
      post("/api/login", { password: pw }).then(done).catch((x: Error) => setErr(x.message));
    }}>
      <h1 className="text-xl font-extrabold">{title}</h1>
      <input className="inp w-full" type="password" autoFocus placeholder="dashboard password" value={pw} onChange={(e) => setPw(e.target.value)} />
      <button className="btn w-full" type="submit">Log in</button>
      {err && <p className="text-sm text-red-400">{err}</p>}
    </form>
  );
}

type Tab = "Today" | "Trades" | "Strategies" | "Charts" | "More";
const CHARTS = ["Today's trades", "Index", "Option", "Option chain", "Strategy charts"] as const;

export function ChartsView({ underlyings, openUids, nowIso, initial }: {
  underlyings: string[]; openUids: string[]; nowIso: string | null; initial?: (typeof CHARTS)[number];
}) {
  const live = nowIso !== null;
  const tabs = CHARTS.filter((c) => live || (c !== "Today's trades" && c !== "Option chain"));
  const [c, setC] = useState<(typeof CHARTS)[number]>(initial && tabs.includes(initial) ? initial : tabs[0]);
  return (
    <>
      <div className="flex gap-1.5 overflow-x-auto">
        {tabs.map((x) => (
          <button key={x} onClick={() => setC(x)} className={`pill shrink-0 px-3 py-1.5 ${c === x ? "bg-[#1e2a4a] text-sky-300" : "bg-[#131a33] muted"}`}>{x}</button>
        ))}
      </div>
      {c === "Today's trades" && nowIso !== null && <Live openUids={openUids} nowIso={nowIso} />}
      {c === "Strategy charts" && <StrategyCharts underlyings={underlyings} />}
      {c === "Index" && <IndexChart />}
      {c === "Option" && <OptionChart />}
      {c === "Option chain" && <OptionChain underlyings={underlyings} />}
    </>
  );
}

function Header({ s }: { s: Status }) {
  const t = new Date(s.now_ist);
  const when = t.toLocaleString("en-IN", { timeZone: "Asia/Kolkata", weekday: "short", day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit", hour12: false });
  const mode = s.armed && s.ceiling !== "PAPER" ? s.ceiling : "PAPER";
  const color = mode === "LIVE" ? "bg-red-600 text-white" : mode === "SEMI" ? "bg-amber-500 text-black" : "bg-[#1e2a4a] text-indigo-300";
  return (
    <header className="flex flex-wrap items-center justify-between gap-2">
      <div>
        <div className="text-xs muted">{when}</div>
        <div className="text-lg font-extrabold lg:hidden">Algo Desk</div>
      </div>
      <div className="order-last w-full sm:order-none sm:w-auto"><ServerBar /></div>
      <div className="flex items-center gap-2">
        {s.engine.halted && <span className="pill bg-amber-500 text-black">PAUSED</span>}
        <span className={`pill px-3 py-1.5 ${color}`}>{mode}{mode !== "PAPER" ? " · REAL MONEY" : ""}</span>
      </div>
    </header>
  );
}

export default function App() {
  const [s, setS] = useState<Status | null>(null);
  const [need, setNeed] = useState(false);
  const [signals, setSignals] = useState<SignalOut[]>([]);
  const [tab, setTab] = useState<Tab>(() => {
    try { return (localStorage.getItem("tab") as Tab) || "Today"; } catch { return "Today"; }
  });
  const [chartsAt, setChartsAt] = useState<(typeof CHARTS)[number] | undefined>(undefined);
  const [err, setErr] = useState<string | null>(null);
  const pick = (t: Tab) => {
    setTab(t);
    setChartsAt(undefined);
    try { localStorage.setItem("tab", t); } catch { /* private mode */ }
  };
  const openUids = (s?.positions ?? []).filter((p) => !p.book.startsWith("SHADOW") && p.book !== "TEST").map((p) => p.uid);

  const start = () => {
    setNeed(false);
    get<Status>("/api/status").then(setS).catch((e: ApiError) => e.status === 401 && setNeed(true));
  };
  useEffect(start, []);
  useEffect(() => {
    if (need || !s) return;
    const proto = location.protocol === "https:" ? "wss" : "ws";
    let ws: WebSocket | null = null;
    let stop = false;
    const connect = () => {
      ws = new WebSocket(`${proto}://${location.host}/ws`);
      ws.onmessage = (m) => setS(JSON.parse(m.data));
      ws.onclose = (e) => {
        if (e.code === 4401) setNeed(true);
        else if (!stop) setTimeout(connect, 2000);
      };
    };
    connect();
    const t = setInterval(() => get<SignalOut[]>("/api/signals?limit=100").then(setSignals).catch(() => undefined), 10_000);
    get<SignalOut[]>("/api/signals?limit=100").then(setSignals).catch(() => undefined);
    return () => { stop = true; ws?.close(); clearInterval(t); };
  }, [need, s === null]);
  useEffect(() => {
    if (!err) return;
    const t = setTimeout(() => setErr(null), 6000);
    return () => clearTimeout(t);
  }, [err]);

  if (need) return <Login done={start} />;
  if (!s) return <p className="p-6 muted">Connecting…</p>;
  const unders = Object.keys(s.last_tick).length ? Object.keys(s.last_tick) : ["NIFTY", "BANKNIFTY"];
  const items: NavItem<Tab>[] = [
    { id: "Today", label: "Today", icon: ICONS.today, badge: openUids.length },
    { id: "Trades", label: "Trades", icon: ICONS.trades },
    { id: "Strategies", label: "Strategies", icon: ICONS.strategies },
    { id: "Charts", label: "Charts", icon: ICONS.charts },
    { id: "More", label: "More", icon: ICONS.more },
  ];
  return (
    <Shell items={items} tab={tab} setTab={pick} header={<Header s={s} />}>
      {err && <div className="card border-red-700 text-sm text-red-300" onClick={() => setErr(null)}>{err}</div>}
      {tab === "Today" && <Today s={s} signals={signals} onError={setErr} openLive={() => { setTab("Charts"); setChartsAt("Today's trades"); }} />}
      {tab === "Trades" && <TradesView today={s.now_ist.slice(0, 10)} />}
      {tab === "Strategies" && <StrategiesView onError={setErr} />}
      {tab === "Charts" && <ChartsView key={chartsAt ?? "c"} underlyings={unders} openUids={openUids} nowIso={s.now_ist} initial={chartsAt} />}
      {tab === "More" && <More s={s} onError={setErr} />}
    </Shell>
  );
}
