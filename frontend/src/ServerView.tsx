// Server health (D115): a small bar in the header and a full panel (header tap or More → Server).
import { useEffect, useState } from "react";
import { get } from "./api";
import { Card } from "./ui";

interface Plan { name: string; ram_gb: number; vcpu: number; disk_gb: number; transfer_tb: number; usd_month: number }
interface Proc { rss: number; cpu_pct?: number }
interface Sample {
  at: string; cpu_pct?: number; steal_pct?: number; load1?: number | null; ncpu?: number;
  mem_total?: number; mem_avail?: number; mem_pct?: number; swap_total?: number; swap_pct?: number;
  disk_total?: number; disk_used?: number; disk_pct?: number; rx_bps?: number; tx_bps?: number;
  month_bytes?: number; month_pct?: number; procs?: Record<string, Proc>; pressure?: string[];
}
interface Hist { at: string; cpu_pct?: number; steal_pct?: number; mem_pct?: number; disk_pct?: number; rx_bps?: number; tx_bps?: number }
export interface SystemStatus {
  now: Sample; history: Hist[]; monitor_ok: boolean; warn_pct: number; critical_pct: number;
  monthly_transfer_gb: number; plan: Plan | null; next_plan: { ram: Plan | null; disk: Plan | null };
  archive: { running: boolean; bytes: number; days: number; first: string | null; last: string | null; paused: string | null; probe_ok: boolean };
  archive_enabled: boolean;
}

const gb = (b?: number) => (b === undefined ? "-" : b >= 2 ** 30 ? `${(b / 2 ** 30).toFixed(1)} GB` : `${Math.round(b / 2 ** 20)} MB`);
const rate = (b?: number) => (b === undefined ? "-" : b >= 1e6 ? `${(b / 1e6).toFixed(1)} MB/s` : `${Math.round(b / 1e3)} kB/s`);

function level(pct: number | undefined, s: SystemStatus, warn = s.warn_pct, crit = s.critical_pct): "ok" | "warn" | "crit" {
  if (pct === undefined || pct === null) return "ok";
  return pct >= crit ? "crit" : pct >= warn ? "warn" : "ok";
}
const COLOR = { ok: "#22c55e", warn: "#f59e0b", crit: "#ef4444" } as const;

function useSystem(everyMs: number) {
  const [s, setS] = useState<SystemStatus | null>(null);
  useEffect(() => {
    let live = true;
    const load = () => get<SystemStatus>("/api/system").then((x) => live && setS(x)).catch(() => undefined);
    load();
    const t = setInterval(load, everyMs);
    return () => { live = false; clearInterval(t); };
  }, [everyMs]);
  return s;
}

function Meter({ label, pct, sub, s, warn = s.warn_pct, crit = s.critical_pct }: { label: string; pct?: number; sub?: string; s: SystemStatus; warn?: number; crit?: number }) {
  const lv = level(pct, s, warn, crit);
  return (
    <div>
      <div className="flex items-baseline justify-between text-xs">
        <span className="font-bold">{label}</span>
        <span style={{ color: COLOR[lv] }} className="font-extrabold">{pct === undefined ? "-" : `${pct.toFixed(0)}%`}</span>
      </div>
      <div className="relative mt-1 h-2.5 overflow-hidden rounded-full bg-[#0b1024]">
        <div className="h-full rounded-full" style={{ width: `${Math.min(100, pct ?? 0)}%`, background: COLOR[lv] }} />
        <div className="absolute top-0 h-full w-px bg-amber-400/70" style={{ left: `${warn}%` }} />
        <div className="absolute top-0 h-full w-px bg-red-400/80" style={{ left: `${crit}%` }} />
      </div>
      {sub && <div className="mt-0.5 text-[11px] muted">{sub}</div>}
    </div>
  );
}

function Spark({ data, k, color }: { data: Hist[]; k: keyof Hist; color: string }) {
  const v = data.map((d) => d[k] as number | undefined);
  if (v.filter((x) => x !== undefined && x !== null).length < 2) return <div className="h-10 text-[11px] muted">collecting…</div>;
  const w = 300, h = 40;
  const pts = v
    .map((y, i) => (y === undefined || y === null ? null : `${((i / (v.length - 1)) * w).toFixed(1)},${(h - (Math.min(100, y) / 100) * h).toFixed(1)}`))
    .filter(Boolean)
    .join(" ");
  return (
    <svg viewBox={`0 0 ${w} ${h}`} className="h-10 w-full" preserveAspectRatio="none" role="img" aria-label={`${String(k)} last 24 hours`}>
      <line x1="0" x2={w} y1={h * 0.2} y2={h * 0.2} stroke="#f59e0b" strokeOpacity="0.35" strokeDasharray="3 3" />
      <polyline points={pts} fill="none" stroke={color} strokeWidth="1.5" vectorEffect="non-scaling-stroke" />
    </svg>
  );
}

function archiveLine(s: SystemStatus): [string, string] {
  const a = s.archive;
  if (!s.archive_enabled) return ["Off", "muted"];
  if (!a.probe_ok) return ["Waiting: run `sudo algo-tool archive probe` once", "text-amber-300"];
  if (a.paused) return [`Paused: ${a.paused}`, "text-amber-300"];
  if (a.running) return ["Recording", "text-emerald-300"];
  return ["Idle (records 09:00–15:31 on trading days)", "muted"];
}

export function ServerPanel() {
  const s = useSystem(15_000);
  if (!s) return <Card title="Server">Loading…</Card>;
  const n = s.now;
  const memSub = n.mem_total ? `${gb(n.mem_total - (n.mem_avail ?? 0))} of ${gb(n.mem_total)}` + (n.swap_pct !== undefined ? ` · swap ${n.swap_pct.toFixed(0)}%` : "") : undefined;
  const diskSub = n.disk_total ? `${gb(n.disk_used)} of ${gb(n.disk_total)} · archive ${gb(s.archive.bytes)}` : undefined;
  const [aText, aTone] = archiveLine(s);
  const procs = Object.entries(n.procs ?? {}).sort((a, b) => b[1].rss - a[1].rss);
  return (
    <div className="space-y-3">
      <Card title="Server now" right={<span className="text-[11px] muted">{s.monitor_ok ? "updated every 15 s" : "monitor off: quick reading"}</span>}>
        <div className="grid gap-3 sm:grid-cols-2">
          <Meter s={s} label="CPU" pct={n.cpu_pct} sub={n.load1 !== undefined && n.load1 !== null ? `load ${n.load1} on ${n.ncpu ?? "?"} vCPU` : undefined} />
          <Meter s={s} label="CPU steal (credits used up)" pct={n.steal_pct} warn={20} crit={40} sub="above 20% the server is being slowed" />
          <Meter s={s} label="RAM" pct={n.mem_pct} sub={memSub} />
          <Meter s={s} label="Disk" pct={n.disk_pct} sub={diskSub} />
          <Meter s={s} label="Network this month" pct={n.month_pct} sub={`${gb(n.month_bytes)} of ${s.monthly_transfer_gb} GB · now ↓ ${rate(n.rx_bps)} ↑ ${rate(n.tx_bps)}`} />
        </div>
        {!!n.pressure?.length && <p className="mt-2 text-xs text-amber-300">Under pressure: {n.pressure.join(", ")}</p>}
      </Card>
      <Card title="Last 24 hours" right={<span className="text-[11px] muted">dashed line = {s.warn_pct}%</span>}>
        <div className="space-y-1">
          <div className="text-[11px] muted">CPU</div><Spark data={s.history} k="cpu_pct" color="#38bdf8" />
          <div className="text-[11px] muted">RAM</div><Spark data={s.history} k="mem_pct" color="#a78bfa" />
          <div className="text-[11px] muted">Disk</div><Spark data={s.history} k="disk_pct" color="#34d399" />
        </div>
      </Card>
      <Card title="Programs">
        {procs.length === 0 ? <p className="text-xs muted">No readings yet.</p> : (
          <table className="w-full text-xs">
            <thead><tr className="muted"><th className="text-left">Program</th><th className="text-right">CPU</th><th className="text-right">RAM</th></tr></thead>
            <tbody>
              {procs.map(([k, p]) => (
                <tr key={k}><td className="py-0.5 font-semibold">{k}</td><td className="text-right">{p.cpu_pct === undefined ? "-" : `${p.cpu_pct.toFixed(1)}%`}</td><td className="text-right">{gb(p.rss)}</td></tr>
              ))}
            </tbody>
          </table>
        )}
      </Card>
      <Card title="Per-second archive">
        <p className={`text-sm font-semibold ${aTone}`}>{aText}</p>
        <p className="mt-1 text-xs muted">
          {s.archive.days} day(s){s.archive.first ? ` · ${s.archive.first} → ${s.archive.last}` : ""} · {gb(s.archive.bytes)}
        </p>
        <p className="mt-1 text-[11px] muted">Paused automatically when the server is short of RAM or CPU; oldest days deleted when the disk stays full. Trading is never touched.</p>
      </Card>
      {s.plan && (
        <Card title="Plan">
          <p className="text-xs">Looks like the <b>{s.plan.name}</b> Lightsail plan ({s.plan.ram_gb} GB RAM, {s.plan.vcpu} vCPU, {s.plan.disk_gb} GB disk).</p>
          {s.next_plan.ram && <p className="mt-1 text-xs muted">Next step up: {s.next_plan.ram.name} · {s.next_plan.ram.disk_gb} GB disk · about ${s.next_plan.ram.usd_month}/month (check the Lightsail console).</p>}
        </Card>
      )}
    </div>
  );
}

export function ServerBar() {
  const s = useSystem(30_000);
  const [open, setOpen] = useState(false);
  if (!s) return null;
  const n = s.now;
  const parts: [string, number | undefined][] = [["CPU", n.cpu_pct], ["RAM", n.mem_pct], ["Disk", n.disk_pct]];
  const worst = parts.map(([, p]) => level(p, s)).concat(level(n.steal_pct, s, 20, 40));
  const lv = worst.includes("crit") ? "crit" : worst.includes("warn") ? "warn" : "ok";
  return (
    <>
      <button
        onClick={() => setOpen(!open)}
        aria-expanded={open}
        className="pill gap-1.5 bg-[#131a33] px-2.5 py-1.5 text-[11px] text-[#c7d2fe] ring-1 ring-[#22305a]"
        title="Server health"
      >
        <span className="inline-block h-2 w-2 rounded-full" style={{ background: COLOR[lv] }} />
        {parts.map(([k, p]) => (
          <span key={k} className="whitespace-nowrap">
            <span className="muted">{k}</span> <span style={{ color: COLOR[level(p, s)] }}>{p === undefined ? "-" : `${p.toFixed(0)}%`}</span>
          </span>
        ))}
        {s.archive.paused && <span className="text-amber-300">⏸</span>}
      </button>
      {open && (
        <div className="fixed inset-x-0 top-14 z-40 mx-auto max-h-[80vh] max-w-2xl overflow-y-auto px-4 lg:top-16" onClick={(e) => e.target === e.currentTarget && setOpen(false)}>
          <div className="rounded-2xl border border-[#22305a] bg-[#0b1024] p-3 shadow-2xl">
            <div className="mb-2 flex items-center justify-between">
              <span className="text-sm font-extrabold">Server</span>
              <button className="btn min-h-[32px]" onClick={() => setOpen(false)}>Close</button>
            </div>
            <ServerPanel />
          </div>
        </div>
      )}
    </>
  );
}
