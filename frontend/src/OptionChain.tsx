import { useEffect, useRef, useState } from "react";
import { get } from "./api";
import { contractLabel } from "./Live";
import { PriceChart } from "./PriceChart";

interface Leg {
  ltp: number | null; ltpch: number | null; ltpchp: number | null; bid: number | null; ask: number | null;
  volume: number | null; oi: number | null; oich: number | null; oichp: number | null;
  iv: number | null; delta: number | null; gamma: number | null; theta: number | null; vega: number | null;
  symbol: string; key: string | null;
}
interface Row { strike: number; CE: Leg | null; PE: Leg | null }
interface ChainOut {
  spot: number | null; future: number | null; vix: number | null; atm: number | null;
  expiries: { date: string; epoch: number }[];
  summary: {
    call_oi: number; put_oi: number; pcr_oi: number | null; pcr_volume: number | null;
    ce_oi_change: number; pe_oi_change: number; max_pain: number | null;
    max_ce_oi_strike: number | null; max_pe_oi_strike: number | null;
  };
  rows: Row[]; taken_at?: string; stale: boolean; note?: string;
}

/** Indian short form: 12,34,567 -> 12.35L; 1,23,45,678 -> 1.23Cr */
export const short = (v: number | null | undefined): string => {
  if (v === null || v === undefined) return "-";
  const a = Math.abs(v), s = v < 0 ? "-" : "";
  if (a >= 1e7) return `${s}${(a / 1e7).toFixed(2)}Cr`;
  if (a >= 1e5) return `${s}${(a / 1e5).toFixed(2)}L`;
  if (a >= 1e3) return `${s}${(a / 1e3).toFixed(1)}K`;
  return `${s}${a}`;
};
const n2 = (v: number | null | undefined, d = 2) => (v === null || v === undefined ? "-" : v.toFixed(d));
const chgCls = (v: number | null | undefined) => (!v ? "text-slate-500" : v > 0 ? "text-emerald-400" : "text-red-400");

function Stat({ k, v, cls }: { k: string; v: string; cls?: string }) {
  return (
    <div className="flex justify-between gap-2 border-b border-slate-800/60 py-0.5 text-xs">
      <span className="text-slate-500">{k}</span>
      <span className={cls}>{v}</span>
    </div>
  );
}

/** Live option chain (plan item E). Read-only; refreshes every 5 s while visible. */
export function OptionChain({ underlyings }: { underlyings: string[] }) {
  const [u, setU] = useState(underlyings[0] ?? "NIFTY");
  const [expiry, setExpiry] = useState<number | null>(null);
  const [n, setN] = useState(20);
  const [full, setFull] = useState(() => window.innerWidth >= 900);
  const [d, setD] = useState<ChainOut | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [leg, setLeg] = useState<string | null>(null);
  const atmRow = useRef<HTMLTableRowElement>(null);
  const box = useRef<HTMLDivElement>(null);
  const scrolled = useRef("");

  useEffect(() => {
    let alive = true;
    const load = () => {
      if (document.hidden) return;
      get<ChainOut>(`/api/option-chain?u=${u}&n=${n}${expiry ? `&expiry=${expiry}` : ""}`)
        .then((x) => alive && (setD(x), setErr(null)))
        .catch((e: Error) => alive && setErr(e.message));
    };
    load();
    const t = setInterval(load, 5000);
    return () => {
      alive = false;
      clearInterval(t);
    };
  }, [u, expiry, n]);

  // bring the at-the-money strike into view once per chain choice
  useEffect(() => {
    const k = `${u}|${expiry}|${n}`;
    if (d && atmRow.current && box.current && scrolled.current !== k) {
      // scroll the table only, not the page
      box.current.scrollTop = atmRow.current.offsetTop - box.current.clientHeight / 2;
      scrolled.current = k;
    }
  }, [d]);

  const maxOi = Math.max(1, ...(d?.rows ?? []).flatMap((r) => [r.CE?.oi ?? 0, r.PE?.oi ?? 0]));
  const spot = d?.spot ?? null;
  const s = d?.summary;

  const oiCell = (l: Leg | null, side: "CE" | "PE") => (
    <td className="relative min-w-[64px] text-right">
      <div
        className={`absolute inset-y-0.5 ${side === "CE" ? "right-0" : "left-0"} rounded-sm ${side === "CE" ? "bg-red-500/20" : "bg-emerald-500/20"}`}
        style={{ width: `${((l?.oi ?? 0) / maxOi) * 100}%` }}
      />
      <span className="relative">{short(l?.oi)}</span>
    </td>
  );
  const ltpCell = (l: Leg | null) => (
    <td className="text-right">
      <button
        className={`underline-offset-2 hover:underline ${l?.key ? "" : "cursor-default"} ${l?.key && l.key === leg ? "text-sky-400" : ""}`}
        disabled={!l?.key}
        onClick={() => l?.key && setLeg(l.key === leg ? null : l.key)}
      >
        {n2(l?.ltp)}
      </button>
      <div className={`text-[10px] ${chgCls(l?.ltpch)}`}>{l?.ltpchp !== null && l?.ltpchp !== undefined ? `${l.ltpchp.toFixed(1)}%` : ""}</div>
    </td>
  );

  return (
    <div className="space-y-3">
      <div className="card flex flex-wrap items-center gap-2 text-xs">
        {underlyings.map((x) => (
          <button key={x} className={`pill ${x === u ? "bg-sky-700" : "bg-slate-800"}`} onClick={() => { setU(x); setExpiry(null); setLeg(null); }}>{x}</button>
        ))}
        <select className="inp text-xs" value={expiry ?? ""} onChange={(e) => setExpiry(e.target.value ? Number(e.target.value) : null)}>
          <option value="">nearest expiry</option>
          {(d?.expiries ?? []).map((e) => <option key={e.epoch} value={e.epoch}>{e.date}</option>)}
        </select>
        <select className="inp text-xs" value={n} onChange={(e) => setN(Number(e.target.value))}>
          {[10, 20, 50].map((x) => <option key={x} value={x}>±{x} strikes</option>)}
        </select>
        <label className="flex items-center gap-1 text-slate-400">
          <input type="checkbox" checked={full} onChange={(e) => setFull(e.target.checked)} /> all columns
        </label>
        <span className="ml-auto text-slate-500">
          {d?.taken_at?.slice(11, 19)}
          {d?.stale && <span className="ml-1 text-amber-400">(last chain: broker busy, trading comes first)</span>}
        </span>
        {err && <span className="text-red-400">{err}</span>}
      </div>

      {d && s && (
        <div className="card grid grid-cols-2 gap-x-4 sm:grid-cols-3 lg:grid-cols-4">
          <Stat k="spot" v={n2(spot)} />
          <Stat k="future" v={n2(d.future)} />
          <Stat k="India VIX" v={n2(d.vix)} />
          <Stat k="ATM strike" v={String(d.atm ?? "-")} />
          <Stat k="PCR (OI)" v={n2(s.pcr_oi)} cls={s.pcr_oi === null ? "" : s.pcr_oi >= 1 ? "text-emerald-400" : "text-red-400"} />
          <Stat k="PCR (volume)" v={n2(s.pcr_volume)} />
          <Stat k="max pain" v={String(s.max_pain ?? "-")} />
          <Stat k="highest call OI (resistance)" v={String(s.max_ce_oi_strike ?? "-")} cls="text-red-300" />
          <Stat k="highest put OI (support)" v={String(s.max_pe_oi_strike ?? "-")} cls="text-emerald-300" />
          <Stat k="call OI / change" v={`${short(s.call_oi)} / ${short(s.ce_oi_change)}`} />
          <Stat k="put OI / change" v={`${short(s.put_oi)} / ${short(s.pe_oi_change)}`} />
        </div>
      )}

      {leg && (
        <PriceChart
          title={`${contractLabel(leg)} · 1m`}
          everyMs={10000}
          height={240}
          deps={[leg]}
          load={() => get<{ bars: [] }>(`/api/option-candles?key=${encodeURIComponent(leg)}`).then((x) => ({ bars: x.bars }))}
        />
      )}

      <div ref={box} className="relative max-h-[70vh] overflow-auto rounded-lg border border-slate-800 bg-slate-900">
        <table className="tbl whitespace-nowrap">
          <thead>
            <tr>
              <th className="sticky top-0 z-10 bg-slate-900 text-right text-red-300">CE OI</th><th className="sticky top-0 z-10 bg-slate-900 text-right text-red-300">ΔOI</th>
              {full && <><th className="sticky top-0 z-10 bg-slate-900 text-right">Vol</th><th className="sticky top-0 z-10 bg-slate-900 text-right">IV</th><th className="sticky top-0 z-10 bg-slate-900 text-right">Δ</th><th className="sticky top-0 z-10 bg-slate-900 text-right">Γ</th><th className="sticky top-0 z-10 bg-slate-900 text-right">Θ</th></>}
              <th className="sticky top-0 z-10 bg-slate-900 text-right">{full ? "bid/ask" : "IV"}</th>
              <th className="sticky top-0 z-10 bg-slate-900 text-right text-red-300">CE LTP</th>
              <th className="sticky top-0 z-10 bg-slate-900 text-center">strike</th>
              <th className="sticky top-0 z-10 bg-slate-900 text-right text-emerald-300">PE LTP</th>
              <th className="sticky top-0 z-10 bg-slate-900 text-right">{full ? "bid/ask" : "IV"}</th>
              {full && <><th className="sticky top-0 z-10 bg-slate-900 text-right">Θ</th><th className="sticky top-0 z-10 bg-slate-900 text-right">Γ</th><th className="sticky top-0 z-10 bg-slate-900 text-right">Δ</th><th className="sticky top-0 z-10 bg-slate-900 text-right">IV</th><th className="sticky top-0 z-10 bg-slate-900 text-right">Vol</th></>}
              <th className="sticky top-0 z-10 bg-slate-900 text-right text-emerald-300">ΔOI</th><th className="sticky top-0 z-10 bg-slate-900 text-right text-emerald-300">PE OI</th>
            </tr>
          </thead>
          <tbody>
            {(d?.rows ?? []).map((r) => {
              const atm = r.strike === d?.atm;
              const ceItm = spot !== null && r.strike < spot;
              const peItm = spot !== null && r.strike > spot;
              const c = r.CE, p = r.PE;
              const ce = ceItm ? "bg-amber-500/5" : "";
              const pe = peItm ? "bg-amber-500/5" : "";
              return (
                <tr key={r.strike} ref={atm ? atmRow : undefined} className={atm ? "outline outline-1 outline-sky-500" : ""}>
                  {oiCell(c, "CE")}
                  <td className={`text-right ${chgCls(c?.oich)} ${ce}`}>{short(c?.oich)}</td>
                  {full && <>
                    <td className={`text-right ${ce}`}>{short(c?.volume)}</td>
                    <td className={`text-right ${ce}`}>{n2(c?.iv, 1)}</td>
                    <td className={`text-right ${ce}`}>{n2(c?.delta)}</td>
                    <td className={`text-right ${ce}`}>{n2(c?.gamma, 4)}</td>
                    <td className={`text-right ${ce}`}>{n2(c?.theta, 1)}</td>
                  </>}
                  <td className={`text-right text-slate-400 ${ce}`}>{full ? `${n2(c?.bid)} / ${n2(c?.ask)}` : n2(c?.iv, 1)}</td>
                  {ltpCell(c)}
                  <td className={`text-center font-semibold ${atm ? "bg-sky-900/60" : "bg-slate-800/60"}`}>
                    {r.strike}
                    {r.strike === s?.max_pain && <div className="text-[10px] font-normal text-violet-300">max pain</div>}
                  </td>
                  {ltpCell(p)}
                  <td className={`text-right text-slate-400 ${pe}`}>{full ? `${n2(p?.bid)} / ${n2(p?.ask)}` : n2(p?.iv, 1)}</td>
                  {full && <>
                    <td className={`text-right ${pe}`}>{n2(p?.theta, 1)}</td>
                    <td className={`text-right ${pe}`}>{n2(p?.gamma, 4)}</td>
                    <td className={`text-right ${pe}`}>{n2(p?.delta)}</td>
                    <td className={`text-right ${pe}`}>{n2(p?.iv, 1)}</td>
                    <td className={`text-right ${pe}`}>{short(p?.volume)}</td>
                  </>}
                  <td className={`text-right ${chgCls(p?.oich)} ${pe}`}>{short(p?.oich)}</td>
                  {oiCell(p, "PE")}
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
      <p className="text-xs text-slate-500">
        Shaded cells are in the money. Tap a price to chart that option. IV in %, Θ per day (₹ per unit), Δ/Γ from Fyers.
        The chain refreshes every 5 s while this tab is open and pauses when the broker's request budget is needed for trading.
      </p>
    </div>
  );
}
