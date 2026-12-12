import { ServerBar } from "./ServerView";
import { useState } from "react";
import { ChartsView } from "./App";
import { Lab } from "./Lab";
import { More } from "./More";
import { StrategiesView } from "./StrategiesView";
import { TradesView } from "./TradesView";
import { ICONS, Shell, type NavItem } from "./ui";

type Tab = "Trades" | "Strategies" | "Charts" | "Lab" | "More";

/** The always-on lab service (port 8601): the Backtest Lab plus the trading dashboard's
 * history pages, read-only from the database, for evenings and weekends (D82). Trading,
 * positions, option chains and switching strategies stay in the dashboard on port 8600,
 * which runs with the engine on trading days. Same look as the dashboard (D97). */
export function AfterHours() {
  const [tab, setTab] = useState<Tab>(() => {
    try { return (localStorage.getItem("afterHoursTab2") as Tab) || "Trades"; } catch { return "Trades"; }
  });
  const [err, setErr] = useState<string | null>(null);
  const pick = (t: Tab) => {
    setTab(t);
    try { localStorage.setItem("afterHoursTab2", t); } catch { /* private mode */ }
  };
  const dash = `${location.protocol}//${location.hostname}:8600/`;
  const today = new Date().toLocaleDateString("en-CA", { timeZone: "Asia/Kolkata" });
  const items: NavItem<Tab>[] = [
    { id: "Trades", label: "Trades", icon: ICONS.trades },
    { id: "Strategies", label: "Strategies", icon: ICONS.strategies },
    { id: "Charts", label: "Charts", icon: ICONS.charts },
    { id: "Lab", label: "Lab", icon: ICONS.lab },
    { id: "More", label: "More", icon: ICONS.more },
  ];
  const header = (
    <header className="flex flex-wrap items-center justify-between gap-2">
      <div>
        <div className="text-xs muted">after hours · read-only</div>
        <div className="text-lg font-extrabold lg:hidden">Algo Desk</div>
      </div>
      <div className="order-last w-full sm:order-none sm:w-auto"><ServerBar /></div>
      {location.port === "8601" ? (
        <a className="pill bg-[#1e2a4a] px-3 py-1.5 text-sky-300" href={dash}>Trading desk ›</a>
      ) : (
        <span className="pill bg-[#1e2a4a] px-3 py-1.5 text-[11px] text-slate-400">live from 08:50</span>
      )}
    </header>
  );
  return (
    <Shell items={items} tab={tab} setTab={pick} header={header}>
      {err && <div className="card text-xs text-red-400" onClick={() => setErr(null)}>{err}</div>}
      {tab === "Trades" && <TradesView today={today} />}
      {tab === "Strategies" && <StrategiesView onError={setErr} readOnly />}
      {tab === "Charts" && <ChartsView underlyings={["NIFTY", "BANKNIFTY"]} openUids={[]} nowIso={null} />}
      {tab === "Lab" && <Lab />}
      {tab === "More" && <More s={null} onError={setErr} readOnly />}
    </Shell>
  );
}
