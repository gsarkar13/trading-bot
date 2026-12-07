import { useEffect, useMemo, useState } from "react";
import { get, post } from "./api";

interface Def { id: string; name: string; family: string; description: string; production: boolean; bucket: string }
interface Top {
  rank: number; id: string; bucket?: string; name: string; verdict: string; why: string[];
  oos_trades: number; oos_trades_per_day: number; oos_win_rate: number | null; oos_reward_risk: number | null;
  oos_profit_factor: number | null; oos_expectancy: number | null; oos_net: number; is_expectancy: number | null;
  all_net: number; all_trades: number;
}
interface Report {
  job: string; file: string; strategies: number; verdicts: Record<string, number>; top: Top[]; paper?: Top[];
  paper_combined?: {
    strategies: number; trades: number; days_traded: number; net: number; winning_days: number; losing_days: number;
    worst_day: number; max_drawdown: number; max_positions_at_once: number; max_premium_at_once: number;
    capital_needed: number; capital_configured: number;
  };
  finished: string; elapsed_s: number;
  meta: { from: string; to: string; trading_days: number; in_sample: string; out_of_sample: string };
}
interface Status {
  running: boolean; market_hours: boolean;
  pending: { job: string; ids: string[]; requested: string } | null;
  progress: { state?: string; job?: string; done?: number; total?: number; current?: string; elapsed_s?: number; error?: string; file?: string };
}

const VCOL: Record<string, string> = {
  Candidate: "bg-emerald-800", Marginal: "bg-amber-800", Unstable: "bg-orange-900",
  Collapsed: "bg-red-900", Reject: "bg-red-950", "Not enough trades": "bg-slate-700",
};
const pct = (x: number | null) => (x === null ? "-" : `${Math.round(x * 100)}%`);
const rs = (x: number | null | undefined) => (x === null || x === undefined ? "-" : `₹${Math.round(x).toLocaleString("en-IN")}`);

function TopTable({ rows }: { rows: Top[] }) {
  return (
    <div className="overflow-x-auto">
          <table className="tbl whitespace-nowrap">
            <thead><tr>
              <th>#</th><th>verdict</th><th>strategy</th><th>why</th><th className="text-right">unseen trades</th><th className="text-right">/day</th>
              <th className="text-right">win</th><th className="text-right">win:loss</th><th className="text-right">PF</th>
              <th className="text-right">₹/trade</th><th className="text-right">unseen net</th><th className="text-right">older ₹/trade</th><th className="text-right">total net</th>
            </tr></thead>
            <tbody>
              {rows.map((t) => (
                <tr key={t.id}>
                  <td>{t.id === "pdh_pdl_breakout" && t.bucket !== "paper" ? "base" : t.rank}</td>
                  <td><span className={`pill ${VCOL[t.verdict] ?? ""}`}>{t.verdict}</span></td>
                  <td className="font-medium">{t.name}</td>
                  <td className="max-w-md whitespace-normal text-slate-300">{t.why.join("; ")}</td>
                  <td className="text-right">{t.oos_trades}</td>
                  <td className="text-right">{t.oos_trades_per_day}</td>
                  <td className="text-right">{pct(t.oos_win_rate)}</td>
                  <td className="text-right">{t.oos_reward_risk ?? "-"}</td>
                  <td className="text-right">{t.oos_profit_factor ?? "-"}</td>
                  <td className="text-right">{rs(t.oos_expectancy)}</td>
                  <td className="text-right">{rs(t.oos_net)}</td>
                  <td className="text-right">{rs(t.is_expectancy)}</td>
                  <td className="text-right">{rs(t.all_net)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
  );
}

function ReportCard({ r, open }: { r: Report; open: boolean }) {
  const [show, setShow] = useState(open);
  return (
    <div className="card space-y-2 text-xs">
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-sm font-semibold">{r.meta.from} → {r.meta.to}</span>
        <span className="text-slate-400">{r.meta.trading_days} days · {r.strategies} strategies · {Math.round(r.elapsed_s / 60)} min</span>
        {Object.entries(r.verdicts).map(([v, n]) => <span key={v} className={`pill ${VCOL[v] ?? "bg-slate-700"}`}>{v} {n}</span>)}
        <a className="btn ml-auto text-xs" href={`/api/lab/file/${r.file}`}>Download spreadsheet</a>
        <button className="btn text-xs" onClick={() => setShow(!show)}>{show ? "hide" : "top strategies"}</button>
      </div>
      <div className="text-slate-500">older period (studied): {r.meta.in_sample} · unseen period (ranked on): {r.meta.out_of_sample}</div>
      {r.paper && r.paper.length > 0 && (
        <div>
          <div className="mb-1 font-semibold text-violet-300">Paper strategies (with the PDH/PDL baseline they must beat)</div>
          <TopTable rows={r.paper} />
          {r.paper_combined && r.paper_combined.trades > 0 && (
            <div className="mt-1 text-slate-300">
              <b>All {r.paper_combined.strategies} together</b> (1 lot each): {r.paper_combined.trades} trades on {r.paper_combined.days_traded} days,
              net <b>{rs(r.paper_combined.net)}</b>, winning/losing days {r.paper_combined.winning_days}/{r.paper_combined.losing_days},
              worst day {rs(r.paper_combined.worst_day)}, worst drawdown {rs(r.paper_combined.max_drawdown)},
              up to {r.paper_combined.max_positions_at_once} positions and {rs(r.paper_combined.max_premium_at_once)} premium at once.
              Capital needed ≈ <b>{rs(r.paper_combined.capital_needed)}</b> (configured {rs(r.paper_combined.capital_configured)}).
            </div>
          )}
        </div>
      )}
      {show && (
        <div>
          <div className="mb-1 font-semibold">Top strategies (all selected)</div>
          <TopTable rows={r.top} />
        </div>
      )}
    </div>
  );
}

/** The Backtest Lab (runs in the always-on lab service). Read-only: it never trades. */
export function Lab() {
  const [defs, setDefs] = useState<Def[]>([]);
  const [sel, setSel] = useState<Set<string>>(new Set());
  const [q, setQ] = useState("");
  const [from, setFrom] = useState("");
  const [to, setTo] = useState("");
  const [st, setSt] = useState<Status | null>(null);
  const [reports, setReports] = useState<Report[]>([]);
  const [msg, setMsg] = useState<string | null>(null);
  const [myJob, setMyJob] = useState<string | null>(null); // the run started from this page

  useEffect(() => {
    get<Def[]>("/api/lab/catalog").then((d) => { setDefs(d); setSel(new Set(d.map((x) => x.id))); }).catch((e: Error) => setMsg(e.message));
    const load = () => {
      get<Status>("/api/lab/status").then(setSt).catch(() => undefined);
      get<Report[]>("/api/lab/reports").then(setReports).catch(() => undefined);
    };
    load();
    const t = setInterval(load, 4000);
    return () => clearInterval(t);
  }, []);

  const paper = useMemo(() => defs.filter((d) => d.bucket === "paper"), [defs]);
  const families = useMemo(() => {
    const m = new Map<string, Def[]>();
    for (const d of defs) {
      if (d.bucket === "paper") continue;
      if (q && !`${d.name} ${d.family} ${d.id}`.toLowerCase().includes(q.toLowerCase())) continue;
      m.set(d.family, [...(m.get(d.family) ?? []), d]);
    }
    return [...m.entries()];
  }, [defs, q]);

  const toggle = (ids: string[], on: boolean) => {
    const s = new Set(sel);
    for (const i of ids) (on ? s.add(i) : s.delete(i));
    setSel(s);
  };
  const run = () =>
    post<{ state: string; note?: string; job: string }>("/api/lab/run", { ids: [...sel], date_from: from || null, date_to: to || null })
      .then((r) => {
        setMyJob(r.job);
        setMsg(r.state === "queued" ? `Queued: ${r.note}` : "Started. Progress shows below; the report appears when it finishes.");
      })
      .catch((e: Error) => setMsg(e.message));

  // replace the "Started"/"Queued" note once that run has finished or failed
  useEffect(() => {
    const p = st?.progress;
    if (!myJob || !p || st?.running) return;
    if (p.state === "done" && p.job === myJob) {
      setMsg(`Finished in ${Math.max(1, Math.round((p.elapsed_s ?? 0) / 60))} min: the new report is at the top of Reports below.`);
      setMyJob(null);
    } else if (p.state === "failed" && (p.job === myJob || !p.job)) {
      setMsg(null); // the failure itself is shown in red below
      setMyJob(null);
    }
  }, [st, myJob]);

  const p = st?.progress ?? {};
  const busy = st?.running || !!st?.pending;
  return (
    <div className="space-y-3">
      <div className="card space-y-2 text-xs">
        <h2 className="text-sm font-semibold">Backtest Lab: NIFTY options, intraday</h2>
        <p className="text-slate-400">
          Tick the strategies (all are selected), choose a period (empty = all stored history), press Run. Each strategy runs through the
          platform's own backtester: same entry/exit rules, time limits, risk limits and charges as live, with option P&amp;L modelled from
          the NIFTY move (expired option prices aren't available). Ranking uses only the <b>unseen</b> (out-of-sample) period, fixed in advance, so a
          strategy can't rank high just by fitting older data. Testing ~100 strategies means a few will look good by luck: treat the top
          ones as candidates for paper trading, not as proven.
        </p>
        <div className="flex flex-wrap items-center gap-2">
          <label>from <input className="inp text-xs" type="date" value={from} onChange={(e) => setFrom(e.target.value)} /></label>
          <label>to <input className="inp text-xs" type="date" value={to} onChange={(e) => setTo(e.target.value)} /></label>
          <button className="btn" disabled={busy || sel.size === 0} onClick={run}>Run {sel.size} strateg{sel.size === 1 ? "y" : "ies"}</button>
          {st?.market_hours && <span className="text-amber-400">market hours: a run is queued and starts at 15:45</span>}
          {msg && <span className="text-sky-300">{msg}</span>}
        </div>
        {st?.running && p.total ? (
          <div>
            <div className="h-2 overflow-hidden rounded bg-slate-800">
              <div className="h-full bg-sky-600" style={{ width: `${((p.done ?? 0) / p.total) * 100}%` }} />
            </div>
            <div className="mt-1 text-slate-400">{p.done}/{p.total} · {p.current} · {Math.round((p.elapsed_s ?? 0) / 60)} min</div>
          </div>
        ) : null}
        {st?.pending && <div className="text-amber-300">queued ({st.pending.ids.length} strategies), requested {st.pending.requested.slice(11, 16)}</div>}
        {p.state === "failed" && <div className="text-red-400">last run failed: {p.error}</div>}
      </div>

      <div className="card space-y-2 text-xs">
        <div className="flex flex-wrap items-center gap-2">
          <span className="font-semibold">Strategies ({sel.size}/{defs.length} selected)</span>
          <button className="btn text-xs" onClick={() => setSel(new Set(defs.filter((d) => d.bucket === "paper").map((d) => d.id)))}>Paper only</button>
          <button className="btn text-xs" onClick={() => setSel(new Set(defs.filter((d) => d.bucket === "paper" || d.bucket === "sideways").map((d) => d.id)))} title="each paper strategy with and without the sideways filter (15-minute ADX >= 20)">Paper ± sideways filter</button>
          <button className="btn text-xs" onClick={() => setSel(new Set(defs.filter((d) => d.bucket !== "paper").map((d) => d.id)))}>Research only</button>
          <button className="btn text-xs" onClick={() => setSel(new Set(defs.map((d) => d.id)))}>all</button>
          <button className="btn text-xs" onClick={() => setSel(new Set())}>none</button>
          <input className="inp ml-auto text-xs" placeholder="search…" value={q} onChange={(e) => setQ(e.target.value)} />
        </div>
        <div className="rounded border border-violet-800 p-2">
          <label className="flex items-center gap-2 font-semibold text-violet-300">
            <input type="checkbox" checked={paper.length > 0 && paper.every((d) => sel.has(d.id))} onChange={(e) => toggle(paper.map((d) => d.id), e.target.checked)} />
            Paper: the strategies on paper trading <span className="font-normal text-slate-500">({paper.length})</span>
          </label>
          <div className="grid md:grid-cols-2 xl:grid-cols-3">
            {paper.map((d) => (
              <label key={d.id} className="ml-5 flex items-start gap-2 py-0.5" title={d.description}>
                <input type="checkbox" className="mt-0.5" checked={sel.has(d.id)} onChange={(e) => toggle([d.id], e.target.checked)} />
                <span>{d.name}</span>
              </label>
            ))}
          </div>
        </div>
        <div className="font-semibold">Research ({defs.length - paper.length})</div>
        <div className="grid gap-2 md:grid-cols-2 xl:grid-cols-3">
          {families.map(([fam, ds]) => {
            const all = ds.every((d) => sel.has(d.id));
            return (
              <div key={fam} className="rounded border border-slate-800 p-2">
                <label className="flex items-center gap-2 font-medium">
                  <input type="checkbox" checked={all} onChange={(e) => toggle(ds.map((d) => d.id), e.target.checked)} />
                  {fam} <span className="text-slate-500">({ds.length})</span>
                </label>
                {ds.map((d) => (
                  <label key={d.id} className="ml-5 flex items-start gap-2 py-0.5" title={d.description}>
                    <input type="checkbox" className="mt-0.5" checked={sel.has(d.id)} onChange={(e) => toggle([d.id], e.target.checked)} />
                    <span>{d.name}{d.production && <span className="ml-1 text-violet-300">(live)</span>}</span>
                  </label>
                ))}
              </div>
            );
          })}
        </div>
      </div>

      <h2 className="text-sm font-semibold">Reports</h2>
      {reports.length === 0 && <p className="text-xs text-slate-500">No reports yet. Run a backtest above.</p>}
      {reports.map((r, i) => <ReportCard key={r.file} r={r} open={i === 0} />)}
    </div>
  );
}
