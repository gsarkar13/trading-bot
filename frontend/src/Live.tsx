import { useEffect, useState } from "react";
import { get, inr } from "./api";
import { PriceChart, type ChartData, type Level, type Mark } from "./PriceChart";
import type { LiveTrade } from "./types";

interface Candles {
  bars: ChartData["bars"];
  ema200: { time: number; value: number }[];
  pdh: number | null;
  pdl: number | null;
}
interface OptCandles { bars: ChartData["bars"]; ltp: number | null; bid: number | null; ask: number | null }

/** "OPT|NIFTY|2026-12-08|24000|CE" -> "NIFTY 08 Dec 24000 CE" */
export const contractLabel = (key: string): string => {
  const [kind, u, exp, strike, ot] = key.split("|");
  if (kind !== "OPT") return key;
  const d = new Date(`${exp}T00:00:00+05:30`);
  const day = d.toLocaleDateString("en-IN", { timeZone: "Asia/Kolkata", day: "2-digit", month: "short" });
  return `${u} ${day} ${strike} ${ot}`;
};

const clock = (t: number | null | undefined) =>
  t ? new Date(t * 1000).toLocaleTimeString("en-IN", { timeZone: "Asia/Kolkata", hour: "2-digit", minute: "2-digit", hour12: false }) : "-";

const dur = (a: number | null, b: number) => {
  if (!a) return "-";
  const m = Math.max(0, Math.round((b - a) / 60));
  return m < 60 ? `${m} min` : `${Math.floor(m / 60)} h ${m % 60} min`;
};

const pnlCls = (v: number | null | undefined) =>
  v === null || v === undefined ? "text-slate-400" : v >= 0 ? "text-emerald-400" : "text-red-400";

function marks(t: LiveTrade): Mark[] {
  const out: Mark[] = [];
  if (t.opened_at) out.push({ time: t.opened_at, color: "#38bdf8", text: "entry", up: true });
  if (t.exit) out.push({ time: t.exit.at, color: "#f59e0b", text: `exit ${t.exit.price}`, up: false });
  return out;
}

function TradeView({ t, now }: { t: LiveTrade; now: number }) {
  const pnl = t.open ? t.unrealized : t.exit?.net ?? null;
  const optLevels = (): Level[] => {
    const l: Level[] = [];
    if (t.entry !== null) l.push({ price: t.entry, color: "#38bdf8", title: "entry" });
    if (t.open && t.backstop) l.push({ price: t.backstop, color: "#ef4444", title: "SL (broker)", dashed: true });
    if (t.exit) l.push({ price: t.exit.price, color: "#f59e0b", title: "exit" });
    return l;
  };
  const idxLevels = (c: Candles): Level[] => {
    const l: Level[] = [];
    if (t.reference !== null) l.push({ price: t.reference, color: "#38bdf8", title: "signal" });
    if (t.stop_underlying !== null) l.push({ price: t.stop_underlying, color: "#ef4444", title: "stop" });
    if (t.target_underlying !== null) l.push({ price: t.target_underlying, color: "#22c55e", title: "target" });
    if (c.pdh !== null) l.push({ price: c.pdh, color: "#64748b", title: "PDH", dashed: true });
    if (c.pdl !== null) l.push({ price: c.pdl, color: "#64748b", title: "PDL", dashed: true });
    return l;
  };
  const u = t.underlying ?? "NIFTY";
  return (
    <div className="space-y-3">
      <div className="card grid grid-cols-2 gap-x-4 gap-y-1 text-xs sm:grid-cols-4">
        <div className="col-span-2 text-sm font-semibold sm:col-span-4">
          {contractLabel(t.key)} · {t.direction ?? ""} ·{" "}
          <span className={t.open ? "text-sky-400" : "text-slate-400"}>{t.open ? t.state : "closed"}</span>
        </div>
        <Info k="strategy" v={t.strategy ?? "-"} />
        <Info k="book" v={`${t.book} (${t.mode})`} />
        <Info k="qty" v={String(t.qty || t.exit?.qty || 0)} />
        <Info k="entry" v={t.entry !== null ? t.entry.toFixed(2) : "-"} />
        <Info k={t.open ? "LTP" : "exit"} v={t.open ? (t.ltp !== null ? t.ltp.toFixed(2) : "-") : t.exit ? t.exit.price.toFixed(2) : "-"} />
        <Info k={t.open ? "P&L now (at bid)" : "net P&L"} v={inr(pnl)} cls={pnlCls(pnl)} />
        <Info k={`${u} stop / target`} v={`${t.stop_underlying ?? "-"} / ${t.target_underlying ?? "-"}`} />
        <Info k="SL at broker" v={t.backstop ? t.backstop.toFixed(2) : "-"} />
        <Info k="opened" v={clock(t.opened_at)} />
        <Info k="time in trade" v={dur(t.opened_at, t.exit?.at ?? now)} />
        {t.exit && <Info k="charges" v={t.exit.charges.toFixed(2)} />}
      </div>
      <div className="grid gap-3 lg:grid-cols-2">
        <PriceChart
          title={`${contractLabel(t.key)} · 1m`}
          everyMs={t.open ? 5000 : 60000}
          deps={[t.uid, t.open]}
          load={() =>
            get<OptCandles>(`/api/option-candles?key=${encodeURIComponent(t.key)}`).then((d) => ({
              bars: d.bars, levels: optLevels(), marks: marks(t),
            }))
          }
        />
        <PriceChart
          title={`${u} · 1m · 200 EMA`}
          everyMs={t.open ? 10000 : 60000}
          deps={[t.uid, t.open]}
          load={() =>
            get<Candles>(`/api/candles?u=${u}&tf=1&days=1`).then((c) => ({
              bars: c.bars, line: c.ema200, levels: idxLevels(c), marks: marks(t),
            }))
          }
        />
      </div>
      <div className="card text-xs">
        <h3 className="mb-1 text-sm font-semibold">Why it traded (strategy checklist)</h3>
        <dl className="grid grid-cols-1 gap-x-4 sm:grid-cols-2 lg:grid-cols-3">
          {Object.entries(t.checklist).map(([k, v]) => (
            <div key={k} className="flex justify-between gap-2 border-b border-slate-800/60">
              <dt className="text-slate-500">{k}</dt>
              <dd className="truncate">{typeof v === "object" ? JSON.stringify(v) : String(v)}</dd>
            </div>
          ))}
        </dl>
        <div className="mt-2">
          AI (advisory only):{" "}
          {t.ai ? (
            <span className={t.ai.approve ? "text-emerald-400" : "text-amber-400"}>
              {t.ai.approve ? "approve" : "disapprove"} ({t.ai.confidence}) - {t.ai.reason}
            </span>
          ) : (
            <span className="text-slate-500">no verdict</span>
          )}
        </div>
      </div>
    </div>
  );
}

function Info({ k, v, cls }: { k: string; v: string; cls?: string }) {
  return (
    <div className="flex justify-between gap-2 border-b border-slate-800/60 py-0.5">
      <span className="text-slate-500">{k}</span>
      <span className={cls}>{v}</span>
    </div>
  );
}

/** The Live tab: today's trades, newest open first; picks a new trade by itself. */
export function Live({ openUids, nowIso }: { openUids: string[]; nowIso: string }) {
  const [rows, setRows] = useState<LiveTrade[]>([]);
  const [shadow, setShadow] = useState(false);
  const [sel, setSel] = useState<string | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const openKey = openUids.join(",");

  useEffect(() => {
    let alive = true;
    const load = () =>
      get<LiveTrade[]>(`/api/live?shadow=${shadow}`)
        .then((r) => {
          if (!alive) return;
          setErr(null);
          setRows(r);
          setSel((cur) => {
            const fresh = r.find((x) => x.open && !cur);
            if (fresh) return fresh.uid;
            if (cur && r.some((x) => x.uid === cur)) return cur;
            return r[0]?.uid ?? null;
          });
        })
        .catch((e: Error) => alive && setErr(e.message));
    load();
    const t = setInterval(load, 5000);
    return () => {
      alive = false;
      clearInterval(t);
    };
  }, [shadow, openKey]);

  // a trade that has just opened takes the screen
  useEffect(() => {
    const newest = rows.find((x) => x.open && openUids.includes(x.uid));
    if (newest && !rows.find((x) => x.uid === sel)?.open) setSel(newest.uid);
  }, [openKey]);

  const t = rows.find((x) => x.uid === sel) ?? null;
  return (
    <div className="space-y-3">
      <div className="card flex flex-wrap items-center gap-2 text-xs">
        {rows.length === 0 && <span className="text-slate-500">No trades yet today. A trade opens here by itself.</span>}
        {rows.map((x) => {
          const p = x.open ? x.unrealized : x.exit?.net ?? null;
          return (
            <button
              key={x.uid}
              className={`pill flex items-center gap-1 ${x.uid === sel ? "bg-sky-700" : "bg-slate-800"}`}
              onClick={() => setSel(x.uid)}
            >
              {x.open && <span className="h-2 w-2 rounded-full bg-emerald-400" />}
              {clock(x.opened_at)} {contractLabel(x.key)}
              {x.book.startsWith("SHADOW") && <span className="text-slate-400">(shadow)</span>}
              <span className={pnlCls(p)}>{inr(p)}</span>
            </button>
          );
        })}
        <label className="ml-auto flex items-center gap-1 text-slate-400">
          <input type="checkbox" checked={shadow} onChange={(e) => setShadow(e.target.checked)} />
          show strategy (shadow) books
        </label>
        {err && <span className="text-red-400">{err}</span>}
      </div>
      {t && <TradeView key={t.uid} t={t} now={Date.parse(nowIso) / 1000} />}
    </div>
  );
}
