// More (D97): controls (mode ceiling, real-money arming, pause) and the less frequent pages.
import { ServerPanel } from "./ServerView";
import { useState, type ReactNode } from "react";
import { post } from "./api";
import { Lab } from "./Lab";
import { Books, Events, Gate, Journal, Ledger, Settings } from "./Tables";
import type { Mode, Status } from "./types";
import { Card } from "./ui";

const MODES: Mode[] = ["PAPER", "SEMI", "LIVE"];

export function Controls({ s, onError }: { s: Status; onError: (m: string) => void }) {
  const [code, setCode] = useState<string | null>(null);
  const [typed, setTyped] = useState("");
  const act = (p: Promise<unknown>) => p.catch((e: Error) => onError(e.message));
  return (
    <Card title="Controls" right={`${s.host.label} · ${s.host.role}`}>
      <div className="flex items-center justify-between gap-2">
        <span className="text-sm">New entries</span>
        <button className={s.engine.halted ? "btn" : "btn-amber"} onClick={() => act(post(s.engine.halted ? "/api/engine/resume" : "/api/engine/pause"))}>
          {s.engine.halted ? "Resume" : "Pause"}
        </button>
      </div>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="text-sm">Highest mode today</span>
        <div className="flex gap-1">
          {MODES.map((m) => {
            const blocked = MODES.indexOf(m) > MODES.indexOf(s.config_ceiling);
            return (
              <button key={m} disabled={blocked} title={blocked ? `config allows up to ${s.config_ceiling}` : ""}
                onClick={() => act(post("/api/ceiling", { mode: m }))}
                className={`pill px-3 py-2 ${s.ceiling === m ? "bg-sky-700 text-white" : "bg-[#0f1630] muted"} disabled:opacity-40`}>{m}</button>
            );
          })}
        </div>
      </div>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="text-sm">Real money today</span>
        {s.armed ? (
          <button className="btn-red" onClick={() => act(post("/api/arm/disarm"))}>ARMED · disarm</button>
        ) : code ? (
          <span className="flex items-center gap-1">
            <span className="text-xs muted">code {code}</span>
            <input className="inp w-20" inputMode="numeric" aria-label="arming code" value={typed} onChange={(e) => setTyped(e.target.value)} />
            <button className="btn" onClick={() => act(post("/api/arm/confirm", { code: typed }).then(() => setCode(null)))}>Confirm</button>
          </span>
        ) : (
          <button className="btn" onClick={() => act(post<{ code: string }>("/api/arm/request").then((r) => setCode(r.code)))}>Arm</button>
        )}
      </div>
      <div className="text-[11px] muted">
        LIVE possible here: {s.host.live_possible ? "yes" : `no (${s.host.live_blockers.join("; ") || "-"})`} · static IP {s.host.static_ip_ok ? "ok" : "not ok"} ·
        clock drift {s.host.clock_drift_ms === null ? "?" : `${Math.round(s.host.clock_drift_ms)} ms`}
      </div>
    </Card>
  );
}

type Page = "Lab" | "Ledger" | "Events" | "Review" | "Settings" | "Server";
const TILES: { id: Page; label: string; sub: string; color: string }[] = [
  { id: "Lab", label: "Backtest Lab", sub: "test strategies on history", color: "#4c1d95" },
  { id: "Review", label: "Review", sub: "journal, books, gate", color: "#0c4a6e" },
  { id: "Ledger", label: "Ledger", sub: "every trade, charges", color: "#064e3b" },
  { id: "Events", label: "Events", sub: "alerts and logs", color: "#7c2d12" },
  { id: "Settings", label: "Settings", sub: "risk and config", color: "#3f3f46" },
  { id: "Server", label: "Server", sub: "CPU, RAM, disk, archive", color: "#134e4a" },
];

export function More({ s, onError, readOnly = false, extra }: { s: Status | null; onError: (m: string) => void; readOnly?: boolean; extra?: ReactNode }) {
  const [page, setPage] = useState<Page | null>(null);
  if (page) {
    return (
      <>
        <button className="btn" onClick={() => setPage(null)}>‹ More</button>
        {page === "Lab" && (readOnly ? <Lab /> : (
          <div className="space-y-2">
            <p className="text-xs muted">The Lab runs in its own always-on service (also evenings and weekends).</p>
            <iframe title="Backtest Lab" className="h-[80vh] w-full rounded-2xl border border-[#22305a]" src={location.port === "8600" ? `${location.protocol}//${location.hostname}:8601/?embed=1` : "/?embed=1"} />
          </div>
        ))}
        {page === "Ledger" && <Ledger />}
        {page === "Events" && <Events />}
        {page === "Review" && <><Journal /><Gate onError={onError} readOnly={readOnly} /><Books /></>}
        {page === "Settings" && <Settings />}
        {page === "Server" && <ServerPanel />}
      </>
    );
  }
  return (
    <>
      {s && !readOnly && <Controls s={s} onError={onError} />}
      {extra}
      <div className="grid grid-cols-2 gap-3">
        {TILES.filter((t) => !(readOnly && t.id === "Settings")).map((t) => (
          <button key={t.id} onClick={() => setPage(t.id)} className="flex min-h-[88px] flex-col justify-between rounded-2xl p-3 text-left" style={{ background: t.color }}>
            <span className="text-sm font-extrabold">{t.label}</span>
            <span className="text-[11px] opacity-80">{t.sub}</span>
          </button>
        ))}
      </div>
    </>
  );
}
