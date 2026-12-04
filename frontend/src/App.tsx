import { useEffect, useState } from "react";
import { ApiError, get, post } from "./api";
import { Chart } from "./Chart";
import { Live } from "./Live";
import { OptionChain } from "./OptionChain";
import { StrategyCharts } from "./StrategyCharts";
import { Checklists, Positions, SemiTasks } from "./Panels";
import { Books, Events, Gate, Journal, Ledger, Settings, Strategies } from "./Tables";
import { TopBar } from "./TopBar";
import type { SignalOut, Status } from "./types";

export function Login({ done, title = "Algo Desk" }: { done: () => void; title?: string }) {
  const [pw, setPw] = useState("");
  const [err, setErr] = useState<string | null>(null);
  return (
    <form className="card mx-auto mt-24 max-w-sm space-y-3" onSubmit={(e) => {
      e.preventDefault();
      post("/api/login", { password: pw }).then(done).catch((x: Error) => setErr(x.message));
    }}>
      <h1 className="text-lg font-semibold">{title}</h1>
      <input className="inp w-full" type="password" autoFocus placeholder="dashboard password" value={pw} onChange={(e) => setPw(e.target.value)} />
      <button className="btn w-full" type="submit">Log in</button>
      {err && <p className="text-sm text-red-400">{err}</p>}
    </form>
  );
}

const TABS = ["Trade", "Live", "Charts", "Options", "Backtest", "Strategies", "Ledger", "Events", "Review", "Settings"] as const;

export default function App() {
  const [s, setS] = useState<Status | null>(null);
  const [need, setNeed] = useState(false);
  const [signals, setSignals] = useState<SignalOut[]>([]);
  const [tab, setTab] = useState<(typeof TABS)[number]>("Trade");
  const [err, setErr] = useState<string | null>(null);
  const [seen, setSeen] = useState<Set<string>>(new Set());
  const [autoLive, setAutoLive] = useState<boolean>(() => {
    try { return localStorage.getItem("autoLive") !== "0"; } catch { return true; }
  });
  const openUids = (s?.positions ?? []).filter((p) => !p.book.startsWith("SHADOW")).map((p) => p.uid);

  // a new trade (portfolio book) brings the Live tab forward, once per trade
  useEffect(() => {
    const fresh = openUids.filter((u) => !seen.has(u));
    if (!fresh.length) return;
    setSeen((x) => new Set([...x, ...fresh]));
    if (autoLive) setTab("Live");
  }, [openUids.join(",")]);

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
    const t = setInterval(() => get<SignalOut[]>("/api/signals?limit=50").then(setSignals).catch(() => undefined), 10_000);
    get<SignalOut[]>("/api/signals?limit=50").then(setSignals).catch(() => undefined);
    return () => { stop = true; ws?.close(); clearInterval(t); };
  }, [need, s === null]);
  useEffect(() => {
    if (!err) return;
    const t = setTimeout(() => setErr(null), 6000);
    return () => clearTimeout(t);
  }, [err]);

  if (need) return <Login done={start} />;
  if (!s) return <p className="p-6 text-slate-400">Connecting…</p>;
  const crit = s.alerts.filter((a) => a.level === "critical").slice(-3);
  return (
    <div className="mx-auto max-w-7xl space-y-3 p-2 sm:p-4">
      <TopBar s={s} onError={setErr} />
      {err && <div className="card border-red-700 text-sm text-red-300">{err}</div>}
      {s.engine.halted && <div className="card border-amber-700 text-sm text-amber-300">New entries stopped: {s.engine.halted}</div>}
      {crit.map((a, i) => <div key={i} className="card border-red-800 text-xs text-red-300">{a.at.slice(11, 19)} {a.message}</div>)}
      <nav className="flex gap-1 overflow-x-auto">
        {TABS.map((t) => (
          <button key={t} className={`pill ${t === tab ? "bg-sky-700" : "bg-slate-800"}`} onClick={() => setTab(t)}>
            {t}
            {t === "Live" && openUids.length > 0 && <span className="ml-1 rounded-full bg-emerald-600 px-1.5">{openUids.length}</span>}
          </button>
        ))}
        <label className="ml-auto flex shrink-0 items-center gap-1 text-xs text-slate-400">
          <input type="checkbox" checked={autoLive} onChange={(e) => {
            setAutoLive(e.target.checked);
            try { localStorage.setItem("autoLive", e.target.checked ? "1" : "0"); } catch { /* private mode */ }
          }} />
          open Live on a new trade
        </label>
      </nav>
      {tab === "Trade" && (
        <div className="grid gap-3 lg:grid-cols-3">
          <div className="space-y-3 lg:col-span-2">
            <Chart underlyings={Object.keys(s.last_tick).length ? Object.keys(s.last_tick) : ["NIFTY", "BANKNIFTY"]} />
            <Checklists signals={signals} s={s} />
          </div>
          <div className="order-first space-y-3 lg:order-none">
            <SemiTasks s={s} onError={setErr} />
            <Positions s={s} onError={setErr} />
          </div>
        </div>
      )}
      {tab === "Live" && <Live openUids={openUids} nowIso={s.now_ist} />}
      {tab === "Charts" && <StrategyCharts underlyings={Object.keys(s.last_tick).length ? Object.keys(s.last_tick) : ["NIFTY", "BANKNIFTY"]} />}
      {tab === "Backtest" && (
        <div className="space-y-2">
          <p className="text-xs text-slate-400">
            The Backtest Lab is its own always-on service, so it also works in the evening and at weekends when this dashboard is off:{" "}
            <a className="text-sky-400 underline" href={`${location.protocol}//${location.hostname}:8601/`} target="_blank" rel="noreferrer">
              {location.hostname}:8601
            </a>{" "}(same password).
          </p>
          <iframe title="Backtest Lab" className="h-[80vh] w-full rounded border border-slate-800" src={`${location.protocol}//${location.hostname}:8601/?embed=1`} />
        </div>
      )}
      {tab === "Options" && <OptionChain underlyings={Object.keys(s.last_tick).length ? Object.keys(s.last_tick) : ["NIFTY", "BANKNIFTY"]} />}
      {tab === "Strategies" && <><Strategies onError={setErr} /><Gate onError={setErr} /><Books /></>}
      {tab === "Ledger" && <Ledger />}
      {tab === "Events" && <Events />}
      {tab === "Review" && <><Journal /><Books /></>}
      {tab === "Settings" && <Settings />}
    </div>
  );
}
