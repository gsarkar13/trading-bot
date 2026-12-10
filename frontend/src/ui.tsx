// Shared building blocks of the Algo Desk UI (D97): the app shell with a bottom bar on
// phones and a side rail on wide screens, and small coloured pieces used by every screen.
import type { ReactNode } from "react";

export const num = (v: string | number | null | undefined): number | null => {
  if (v === null || v === undefined || v === "") return null;
  const n = typeof v === "string" ? parseFloat(v) : v;
  return Number.isFinite(n) ? n : null;
};

/** ₹ with sign and Indian grouping: +₹4,320 / −₹410 */
export const rupees = (v: string | number | null | undefined, sign = true): string => {
  const n = num(v);
  if (n === null) return "-";
  const s = Math.abs(n).toLocaleString("en-IN", { maximumFractionDigits: 0 });
  if (!sign) return `₹${s}`;
  return `${n >= 0 ? "+" : "−"}₹${s}`;
};

export const tone = (v: string | number | null | undefined): string => {
  const n = num(v);
  return n === null ? "muted" : n >= 0 ? "up" : "down";
};

/** A stable colour pair per strategy id, so each strategy keeps its colour everywhere. */
const PALETTE: [string, string][] = [
  ["#4c1d95", "#e9d5ff"], ["#0c4a6e", "#bae6fd"], ["#713f12", "#fde68a"], ["#831843", "#fbcfe8"],
  ["#7c2d12", "#fed7aa"], ["#064e3b", "#a7f3d0"], ["#1e3a8a", "#bfdbfe"], ["#581c87", "#f5d0fe"],
  ["#134e4a", "#99f6e4"], ["#3f3f46", "#e4e4e7"],
];
export const stratColor = (id: string | null | undefined): [string, string] => {
  let h = 0;
  for (const c of id ?? "") h = (h * 31 + c.charCodeAt(0)) >>> 0;
  return PALETTE[h % PALETTE.length];
};

export const NAMES: Record<string, string> = {
  pivot_r1s1_15m: "Pivot R1/S1 · 15m",
  pivot_cpr_15m: "Narrow CPR · 15m",
  camarilla_breakout_5m: "Camarilla H4/L4 · 5m",
  ema9_21_15m: "EMA 9/21 · 15m",
  ema200_reversal_1m_avg3: "EMA200 reversal",
  supertrend_7_3_15m: "Supertrend (7,3)",
  "nr7_r1.5": "NR7 breakout",
  orb30_adx: "ORB 30 + ADX",
  pinbar_vwap_15m: "Hammer at VWAP",
  pdh_pdl_breakout: "PDH/PDL breakout",
  ema200_hammer_rvol_oi: "EMA200 hammer",
  test_pilot: "TEST PILOT",
};
/** The engine's signal outcome in plain words: "OPENED PAPER PAPER" -> "Opened · paper". */
export const outcome = (o: string): string => {
  const m = /^OPENED (\w+) (\w+)/.exec(o);
  if (m) return m[1] === "REAL" ? `Opened · REAL money (${m[2]})` : "Opened · paper";
  if (o.startsWith("TEST:")) return o.slice(5).trim();
  const [head, ...rest] = o.split(":");
  const why = rest.join(":").trim();
  if (head === "BLOCKED") return `Not taken: ${why}`;
  if (head.startsWith("SUPERSEDED")) return `Skipped: ${why || head.replace("SUPERSEDED", "another strategy took it").trim()}`;
  return o;
};

export const sname = (id: string | null | undefined) => (id ? NAMES[id] ?? id : "-");

export function StratChip({ id }: { id: string | null | undefined }) {
  const [bg, fg] = stratColor(id);
  return <span className="pill" style={{ background: bg, color: fg }}>{sname(id)}</span>;
}

export function Card({ title, right, children, className = "" }: { title?: ReactNode; right?: ReactNode; children: ReactNode; className?: string }) {
  return (
    <section className={`card space-y-2 ${className}`}>
      {(title || right) && (
        <div className="flex items-center justify-between gap-2">
          {title && <h2 className="text-sm font-extrabold">{title}</h2>}
          {right && <div className="text-xs muted">{right}</div>}
        </div>
      )}
      {children}
    </section>
  );
}

export function Tile({ label, value, sub, subTone = "muted" }: { label: string; value: ReactNode; sub?: ReactNode; subTone?: string }) {
  return (
    <div className="flex min-w-0 flex-col gap-0.5 rounded-xl bg-[#131a33] px-3 py-2">
      <span className="text-[11px] muted">{label}</span>
      <span className="truncate text-[15px] font-bold">{value}</span>
      {sub !== undefined && <span className={`truncate text-[11px] font-semibold ${subTone}`}>{sub}</span>}
    </div>
  );
}

export function Dot({ ok, warn = false, title }: { ok: boolean; warn?: boolean; title: string }) {
  const c = ok ? "#4ade80" : warn ? "#fbbf24" : "#f87171";
  return <span title={title} aria-label={title} className="inline-block h-2.5 w-2.5 rounded-full" style={{ background: c }} />;
}

/** Where the index stands between the strategy stop and the target, for a long-CE trade
 * (index up = good) or a long-PE trade (index down = good). */
export function StopTargetBar({ stop, target, spot, entry, long }: {
  stop: number | null; target: number | null; spot: number | null; entry: number | null; long: boolean;
}) {
  if (stop === null || spot === null || target === null || target === stop) return null;
  const f = Math.max(0, Math.min(1, (spot - stop) / (target - stop)));
  const e = entry === null ? 0.5 : Math.max(0, Math.min(1, (entry - stop) / (target - stop)));
  const good = f >= e;
  return (
    <div className="flex items-center gap-2 text-[11px] muted">
      <span>Stop {stop.toFixed(0)}</span>
      <div className="relative h-2 flex-1 overflow-hidden rounded-full bg-[#1f2a4d]" title={long ? "CE: index up is profit" : "PE: index down is profit"}>
        <div className="absolute left-0 top-0 h-2 rounded-full" style={{ width: `${f * 100}%`, background: good ? "#38bdf8" : "#fb923c" }} />
        <div className="absolute top-0 h-2 w-0.5 bg-white/60" style={{ left: `${e * 100}%` }} />
      </div>
      <span>Target {target.toFixed(0)}</span>
    </div>
  );
}

export function Toggle({ on, disabled, onChange, label }: { on: boolean; disabled?: boolean; onChange: (v: boolean) => void; label: string }) {
  return (
    <button
      type="button" role="switch" aria-checked={on} aria-label={label} disabled={disabled}
      onClick={() => onChange(!on)}
      className="relative inline-flex h-7 w-12 shrink-0 items-center rounded-full transition disabled:opacity-40"
      style={{ background: on ? "#10b981" : "#3b4a7a" }}
    >
      <span className="absolute h-5 w-5 rounded-full bg-white transition-all" style={{ left: on ? 24 : 4 }} />
    </button>
  );
}

// ------------------------------------------------------------------ shell
export interface NavItem<T extends string> { id: T; label: string; icon: ReactNode; badge?: number }

const I = (d: ReactNode) => (
  <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">{d}</svg>
);
export const ICONS = {
  today: I(<path d="M3 12l9-8 9 8v8a1 1 0 0 1-1 1h-5v-6H9v6H4a1 1 0 0 1-1-1z" />),
  trades: I(<path d="M4 6h16M4 12h16M4 18h10" />),
  strategies: I(<path d="M4 20V10M10 20V4M16 20v-7M22 20H2" />),
  charts: I(<><path d="M3 17l5-5 4 4 8-8" /><path d="M15 8h5v5" /></>),
  lab: I(<><path d="M9 3h6M10 3v6l-5 9a2 2 0 0 0 2 3h10a2 2 0 0 0 2-3l-5-9V3" /></>),
  more: I(<><circle cx="5" cy="12" r="1.5" /><circle cx="12" cy="12" r="1.5" /><circle cx="19" cy="12" r="1.5" /></>),
};

export function Shell<T extends string>({ items, tab, setTab, header, children }: {
  items: NavItem<T>[]; tab: T; setTab: (t: T) => void; header: ReactNode; children: ReactNode;
}) {
  const btn = (n: NavItem<T>, wide: boolean) => (
    <button
      key={n.id}
      onClick={() => { setTab(n.id); window.scrollTo({ top: 0 }); }}
      aria-current={tab === n.id ? "page" : undefined}
      className={
        wide
          ? `flex items-center gap-3 rounded-xl px-3 py-2.5 text-sm font-semibold ${tab === n.id ? "bg-[#1e2a4a] text-sky-300" : "muted hover:bg-[#131a33]"}`
          : `relative flex flex-col items-center gap-0.5 py-1.5 text-[11px] font-semibold ${tab === n.id ? "text-sky-400" : "muted"}`
      }
    >
      {n.icon}
      <span>{n.label}</span>
      {!!n.badge && (
        <span className={`rounded-full bg-emerald-500 px-1.5 text-[10px] font-extrabold text-[#022c22] ${wide ? "ml-auto" : "absolute right-3 top-0"}`}>{n.badge}</span>
      )}
    </button>
  );
  return (
    <div className="min-h-screen lg:flex">
      <aside className="sticky top-0 hidden h-screen w-56 shrink-0 flex-col gap-1 border-r border-[#1f2a4d] bg-[#0f1630] p-3 lg:flex">
        <div className="px-3 pb-3 pt-1 text-lg font-extrabold">Algo Desk</div>
        {items.map((n) => btn(n, true))}
      </aside>
      <div className="mx-auto w-full max-w-5xl flex-1 px-3 pb-24 pt-3 sm:px-4 lg:pb-8">
        {header}
        <main className="mt-3 space-y-3">{children}</main>
      </div>
      <nav className="fixed inset-x-0 bottom-0 z-20 grid border-t border-[#1f2a4d] bg-[#0f1630]/95 pb-[env(safe-area-inset-bottom)] backdrop-blur lg:hidden"
        style={{ gridTemplateColumns: `repeat(${items.length}, minmax(0, 1fr))` }}>
        {items.map((n) => btn(n, false))}
      </nav>
    </div>
  );
}

/** The trade number used in Telegram messages: the trade id's last 5 characters (D111). */
export const tradeRef = (uid?: string | null) => (uid ? `#${uid.slice(-5).toUpperCase()}` : "");
