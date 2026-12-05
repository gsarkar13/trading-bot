import { useState } from "react";
import { Lab } from "./Lab";
import { StrategyCharts } from "./StrategyCharts";
import { Books, Events, Gate, Journal, Ledger, Strategies } from "./Tables";

const TABS = ["Backtest", "Ledger", "Events", "Strategies", "Review", "Charts"] as const;
type Tab = (typeof TABS)[number];

/** The always-on lab service (port 8601): the Backtest Lab plus the trading dashboard's
 * history pages, read-only from the database, for evenings and weekends (D82). Trading,
 * positions, option chains and switching strategies stay in the dashboard on port 8600,
 * which runs with the engine on trading days. */
export function AfterHours() {
  const [tab, setTab] = useState<Tab>(() => {
    try { return (localStorage.getItem("afterHoursTab") as Tab) || "Backtest"; } catch { return "Backtest"; }
  });
  const [err, setErr] = useState<string | null>(null);
  const pick = (t: Tab) => {
    setTab(t);
    try { localStorage.setItem("afterHoursTab", t); } catch { /* private mode */ }
  };
  const dash = `${location.protocol}//${location.hostname}:8600/`;
  return (
    <div className="mx-auto max-w-7xl space-y-3 p-2 sm:p-4">
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-sm font-semibold">algo · after hours</span>
        <span className="text-xs text-slate-400">
          read-only, always on · trading dashboard: <a className="text-sky-400 underline" href={dash}>{location.hostname}:8600</a> (trading days, from 08:50)
        </span>
      </div>
      <nav className="flex flex-wrap gap-1">
        {TABS.map((t) => (
          <button key={t} className={`pill ${t === tab ? "bg-sky-700" : "bg-slate-800"}`} onClick={() => pick(t)}>{t}</button>
        ))}
      </nav>
      {err && <div className="card text-xs text-red-400" onClick={() => setErr(null)}>{err}</div>}
      {tab === "Backtest" && <Lab />}
      {tab === "Ledger" && <Ledger />}
      {tab === "Events" && <Events />}
      {tab === "Strategies" && <><Strategies onError={setErr} readOnly /><Gate onError={setErr} readOnly /><Books /></>}
      {tab === "Review" && <><Journal /><Books /></>}
      {tab === "Charts" && <StrategyCharts underlyings={["NIFTY", "BANKNIFTY"]} />}
    </div>
  );
}
