// Today (D97): the one screen to glance at during the day.
import { useEffect, useState } from "react";
import { ago, get, post } from "./api";
import { contractLabel } from "./Live";
import { SemiTasks } from "./Panels";
import type { LiveTrade, SignalOut, Status } from "./types";
import { Card, Dot, StopTargetBar, StratChip, Tile, num, outcome, rupees, tone, tradeRef } from "./ui";

const fresh = (iso: string | null | undefined, nowIso: string, s = 30) =>
  !!iso && Date.parse(nowIso) - Date.parse(iso) < s * 1000;

export function Health({ s }: { s: Status }) {
  const ticks = Object.values(s.last_tick);
  const dataOk = ticks.length > 0 && ticks.every((t) => fresh(t, s.now_ist));
  const brk = s.breakers.PAPER.tripped || s.breakers.REAL.tripped;
  const items = [
    { ok: dataOk, warn: ticks.some((t) => fresh(t, s.now_ist, 300)), t: dataOk ? "Data live" : "Data stale" },
    { ok: !s.engine.halted, warn: true, t: s.engine.halted ? "Entries paused" : "Engine running" },
    { ok: !brk, warn: false, t: brk ? "Breaker tripped" : "Limits ok" },
    { ok: s.host.static_ip_ok || s.ceiling === "PAPER", warn: true, t: s.host.static_ip_ok ? "Static IP ok" : "Static IP not ok" },
  ];
  const bad = items.find((i) => !i.ok);
  return (
    <Tile
      label="System"
      value={<span className="flex items-center gap-1.5 pt-1">{items.map((i) => <Dot key={i.t} ok={i.ok} warn={i.warn} title={i.t} />)}</span>}
      sub={bad ? bad.t : "All good"}
      subTone={bad ? "text-amber-300" : "up"}
    />
  );
}

function PnlCard({ s }: { s: Status }) {
  const real = s.ceiling !== "PAPER" && s.armed;
  const p = real ? s.pnl.real : s.pnl.paper;
  const b = real ? s.breakers.REAL : s.breakers.PAPER;
  const n = num(p.net) ?? 0;
  const pos = n >= 0;
  return (
    <section className="space-y-1.5 rounded-2xl p-4" style={{ background: pos ? "#10b981" : "#f97316", color: pos ? "#022c22" : "#2a1103" }}>
      <div className="text-xs font-bold opacity-80">TODAY'S {real ? "REAL" : "PAPER"} P&amp;L · after charges</div>
      <div className="text-4xl font-extrabold tracking-tight">{rupees(p.net)}</div>
      <div className="flex flex-wrap gap-x-4 text-xs font-bold">
        <span>{p.trades} trade{p.trades === 1 ? "" : "s"}</span>
        {p.win_rate !== null && <span>{Math.round(p.win_rate * 100)}% won</span>}
        <span>{b.trades_today} entries today</span>
      </div>
      {b.tripped && <div className="rounded-lg bg-black/20 px-2 py-1 text-xs font-bold">Breaker: {b.reasons.join("; ")}</div>}
    </section>
  );
}

function PositionCard({ t, spot, onError }: { t: LiveTrade; spot: number | null; onError: (m: string) => void }) {
  const act = (a: string) => post(`/api/positions/${t.uid}/stop`, { action: a }).catch((e: Error) => onError(e.message));
  const long = t.direction !== "LONG_PE";
  return (
    <div className="space-y-2 rounded-2xl border border-[#22305a] bg-[#131a33] p-3">
      <div className="flex items-center justify-between gap-2">
        <span className="flex items-center gap-2">
          <StratChip id={t.strategy} />
          <span className="muted font-mono text-[11px]">{tradeRef(t.uid)}</span>
        </span>
        <span className={`text-base font-extrabold ${tone(t.unrealized)}`}>{rupees(t.unrealized)}</span>
      </div>
      <div className="flex justify-between gap-2 text-[13px]">
        <span className="font-bold">{contractLabel(t.key)}</span>
        <span className="muted">{t.entry?.toFixed(2) ?? "-"} → {t.ltp?.toFixed(2) ?? "-"}</span>
      </div>
      <StopTargetBar stop={t.stop_underlying} target={t.target_underlying} spot={spot} entry={t.reference} long={long} />
      <div className="flex flex-wrap gap-2">
        <button className="btn flex-1" onClick={() => act("cost")}>Stop → cost</button>
        <button className="btn flex-1" onClick={() => act("trail")}>Trail stop</button>
        <button className="btn" aria-label="Stop 5 points looser" onClick={() => act("-5")}>−5</button>
        <button className="btn" aria-label="Stop 5 points tighter" onClick={() => act("+5")}>+5</button>
      </div>
      <div className="text-[11px] muted">{t.book} · {t.mode} · {t.state.toLowerCase().replaceAll("_", " ")} · broker stop {t.backstop ?? "-"}</div>
    </div>
  );
}

export function ExitAll({ onError }: { onError: (m: string) => void }) {
  const [ask, setAsk] = useState(false);
  const [phrase, setPhrase] = useState("");
  if (!ask) return <button className="btn-red w-full" onClick={() => setAsk(true)}>EXIT ALL · stop new trades</button>;
  return (
    <div className="space-y-2 rounded-2xl border border-red-800 bg-[#2a1012] p-3">
      <div className="text-sm font-bold text-red-300">Exit every position and stop new entries?</div>
      <label className="flex items-center gap-2 text-xs muted">
        Type FLATTEN
        <input className="inp flex-1" autoFocus value={phrase} onChange={(e) => setPhrase(e.target.value)} />
      </label>
      <div className="flex gap-2">
        <button className="btn flex-1" onClick={() => { setAsk(false); setPhrase(""); }}>Cancel</button>
        <button className="btn-red flex-1" disabled={phrase.trim().toUpperCase() !== "FLATTEN"}
          onClick={() => post("/api/flatten", { phrase }).then(() => { setAsk(false); setPhrase(""); }).catch((e: Error) => onError(e.message))}>
          Exit all now
        </button>
      </div>
    </div>
  );
}

function SignalsCard({ signals, nowIso }: { signals: SignalOut[]; nowIso: string }) {
  const [open, setOpen] = useState<string | null>(null);
  const today = nowIso.slice(0, 10);
  const rows = signals.filter((x) => x.at?.slice(0, 10) === today && x.strategy !== "test_pilot").slice(0, 8);
  return (
    <Card title="Latest signals" right={`${rows.length} today`}>
      {rows.length === 0 && <p className="text-xs muted">No signals yet today.</p>}
      {rows.map((x) => {
        const opened = x.outcome.startsWith("OPENED");
        return (
          <div key={x.uid} className="flex items-start gap-2 border-t border-[#1f2a4d] pt-2 text-xs first:border-0 first:pt-0">
            <span className="w-11 shrink-0 font-semibold muted">{x.at?.slice(11, 16)}</span>
            <div className="min-w-0 flex-1 space-y-1">
              <div className="flex flex-wrap items-center gap-1.5">
                <StratChip id={x.strategy} />
                <span className="font-semibold">{x.direction === "LONG_CE" ? "CE ▲" : x.direction === "LONG_PE" ? "PE ▼" : x.direction}</span>
              </div>
              <div className={opened ? "up" : "muted"}>{outcome(x.outcome)}</div>
              {open === x.uid && (
                <dl className="grid grid-cols-2 gap-x-3 rounded-lg bg-[#0f1630] p-2">
                  {Object.entries(x.checklist).map(([k, v]) => (
                    <div key={k} className="flex justify-between gap-2 border-b border-[#1f2a4d] py-0.5">
                      <dt className="muted">{k}</dt>
                      <dd className="truncate">{typeof v === "object" ? JSON.stringify(v) : String(v)}</dd>
                    </div>
                  ))}
                  {x.ai && <div className="col-span-2 pt-1">AI: {x.ai.approve ? "approve" : "disapprove"} ({x.ai.confidence}) · {x.ai.reason}</div>}
                </dl>
              )}
            </div>
            <button className="btn min-h-0 px-2 py-1 text-xs" aria-expanded={open === x.uid} aria-label="Show the checklist"
              onClick={() => setOpen(open === x.uid ? null : x.uid)}>{open === x.uid ? "−" : "+"}</button>
          </div>
        );
      })}
    </Card>
  );
}

export function Today({ s, signals, onError, openLive }: { s: Status; signals: SignalOut[]; onError: (m: string) => void; openLive: () => void }) {
  const [live, setLive] = useState<LiveTrade[]>([]);
  useEffect(() => {
    const load = () => get<LiveTrade[]>("/api/live").then(setLive).catch(() => undefined);
    load();
    const t = setInterval(load, 3000);
    return () => clearInterval(t);
  }, []);
  const open = live.filter((t) => t.open && t.book !== "TEST");
  const crit = s.alerts.filter((a) => a.level === "critical").slice(-3);
  const nifty = s.spot.NIFTY ?? null;
  const premium = open.reduce((a, t) => a + (t.entry ?? 0) * t.qty, 0);
  return (
    <>
      <div className="grid grid-cols-3 gap-2">
        <Tile label="NIFTY" value={nifty?.toLocaleString("en-IN", { maximumFractionDigits: 1 }) ?? "-"} sub={`tick ${ago(s.last_tick.NIFTY, s.now_ist)}`} />
        <Tile label="India VIX" value={s.vix?.toFixed(2) ?? "-"} sub={s.vix === null ? "" : s.vix > 18 ? "high" : s.vix < 12 ? "low" : "normal"} subTone={s.vix !== null && s.vix > 18 ? "text-amber-300" : "muted"} />
        <Health s={s} />
      </div>
      {s.engine.halted && <div className="card border-amber-700 text-sm font-semibold text-amber-300">New entries stopped: {s.engine.halted}</div>}
      {crit.map((a, i) => <div key={i} className="card border-red-800 text-xs text-red-300">{a.at.slice(11, 19)} {a.message}</div>)}
      <PnlCard s={s} />
      <SemiTasks s={s} onError={onError} />
      <div className="flex items-center justify-between px-1">
        <span className="text-sm font-extrabold">Open positions · {open.length}</span>
        <span className="text-xs muted">{premium > 0 ? `${rupees(premium, false)} premium in use` : ""}</span>
      </div>
      {open.length === 0 && <div className="card text-xs muted">No open positions.</div>}
      <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
        {open.map((t) => <PositionCard key={t.uid} t={t} spot={t.underlying ? s.spot[t.underlying] ?? null : nifty} onError={onError} />)}
      </div>
      {open.length > 0 && <button className="btn w-full" onClick={openLive}>Charts of today's trades</button>}
      <ExitAll onError={onError} />
      <SignalsCard signals={signals} nowIso={s.now_ist} />
    </>
  );
}
