import { useEffect, useRef, useState } from "react";
import type { VolumeProfile } from "./indicators";
import {
  createChart, ColorType, LineStyle,
  type AutoscaleInfo, type IChartApi, type IPriceLine, type ISeriesApi, type SeriesMarker, type Time,
} from "lightweight-charts";

export interface Bar { time: number; open: number; high: number; low: number; close: number }
export interface Level { price: number; color: string; title: string; dashed?: boolean }
export interface Mark { time: number; color: string; text: string; up: boolean; shape?: "arrow" | "circle" | "square" }
export interface Line { name: string; color: string; dashed?: boolean; points: { time: number; value: number }[] }
export interface Hist { name: string; threshold?: number; points: { time: number; value: number; color?: string }[] }
/** A strip below the candles with its own scale (volume, RSI, MACD, ...) */
export interface Pane { id: string; lines?: Line[]; hist?: Hist; refs?: number[] }
export interface ChartData {
  bars: Bar[]; line?: { time: number; value: number }[]; lines?: Line[]; hist?: Hist | null;
  panes?: Pane[]; levels?: Level[]; marks?: Mark[];
  /** drawn as horizontal bars from the price axis (volume at each price) */
  profile?: VolumeProfile | null;
}

// IST labels, like the rest of the page (data is in UTC epoch seconds)
const hm = (t: number) => {
  const d = new Date(t * 1000);
  const s = d.toLocaleTimeString("en-IN", { timeZone: "Asia/Kolkata", hour: "2-digit", minute: "2-digit", hour12: false });
  // a session's first candle (and every daily candle) is labelled with its date
  return s === "09:15" ? d.toLocaleDateString("en-IN", { timeZone: "Asia/Kolkata", day: "2-digit", month: "short" }) : s;
};

/** One candlestick chart that reloads itself every `everyMs`. Read-only. */
export function PriceChart({ title, load, everyMs, height = 280, deps }: {
  title: string;
  load: () => Promise<ChartData>;
  everyMs: number;
  height?: number;
  deps: unknown[];
}) {
  const box = useRef<HTMLDivElement>(null);
  const cv = useRef<HTMLCanvasElement>(null);
  const [err, setErr] = useState<string | null>(null);
  const [last, setLast] = useState<number | null>(null);

  useEffect(() => {
    if (!box.current) return;
    const chart: IChartApi = createChart(box.current, {
      height,
      layout: { background: { type: ColorType.Solid, color: "#131a33" }, textColor: "#cbd5e1" },
      grid: { vertLines: { color: "#1f2a4d" }, horzLines: { color: "#1f2a4d" } },
      timeScale: { timeVisible: true, secondsVisible: false, rightOffset: 4, tickMarkFormatter: (t: number) => hm(t) },
      localization: { timeFormatter: (t: number) => hm(t) },
    });
    let levelPrices: number[] = [];
    // keep stop / target lines on screen even when the price is far from them
    const candles: ISeriesApi<"Candlestick"> = chart.addCandlestickSeries({
      autoscaleInfoProvider: (orig: () => AutoscaleInfo | null) => {
        const r = orig();
        if (!r || !r.priceRange || !levelPrices.length) return r;
        return {
          priceRange: {
            minValue: Math.min(r.priceRange.minValue, ...levelPrices),
            maxValue: Math.max(r.priceRange.maxValue, ...levelPrices),
          },
          margins: r.margins,
        };
      },
    });
    const line = chart.addLineSeries({ color: "#38bdf8", lineWidth: 1, priceLineVisible: false, lastValueVisible: false });
    const extra: ISeriesApi<"Line">[] = [];
    const paneSeries = new Map<string, { lines: ISeriesApi<"Line">[]; hist: ISeriesApi<"Histogram"> | null; refs: IPriceLine[] }>();
    let lines: IPriceLine[] = [];
    let alive = true;
    let first = true;
    let profile: VolumeProfile | null = null;
    // the volume profile: horizontal bars growing left from the price axis, value area
    // brighter, POC amber; redrawn whenever the price scale can have moved
    const draw = () => {
      const c = cv.current, el = box.current;
      if (!c || !el || !alive) return;
      const w = el.clientWidth, dpr = window.devicePixelRatio || 1;
      c.width = w * dpr; c.height = height * dpr;
      c.style.width = `${w}px`; c.style.height = `${height}px`;
      const g = c.getContext("2d");
      if (!g) return;
      g.setTransform(dpr, 0, 0, dpr, 0, 0);
      g.clearRect(0, 0, w, height);
      if (!profile || !profile.bins.length) return;
      const right = w - chart.priceScale("right").width();
      const maxW = right * 0.22;
      const vmax = Math.max(...profile.bins.map((b) => b.vol)) || 1;
      for (const b of profile.bins) {
        const y1 = candles.priceToCoordinate(b.hi), y2 = candles.priceToCoordinate(b.lo);
        if (y1 === null || y2 === null) continue;
        const mid = (b.lo + b.hi) / 2, bw = (b.vol / vmax) * maxW;
        const poc = Math.abs(mid - profile.poc) <= (b.hi - b.lo) / 2;
        g.fillStyle = poc ? "#f59e0bcc" : mid >= profile.val && mid <= profile.vah ? "#38bdf866" : "#64748b40";
        g.fillRect(right - bw, Math.min(y1, y2), bw, Math.max(1, Math.abs(y2 - y1) - 1));
      }
    };
    // the chart lays itself out a frame or two after new data: draw then, and again later
    const redraw = () => {
      requestAnimationFrame(draw);
      setTimeout(draw, 120);
    };
    chart.timeScale().subscribeVisibleLogicalRangeChange(redraw);
    chart.subscribeCrosshairMove(redraw);
    const run = () =>
      load()
        .then((d) => {
          if (!alive) return;
          setErr(null);
          candles.setData(d.bars as never);
          line.setData((d.line ?? []) as never);
          (d.lines ?? []).forEach((l, i) => {
            if (!extra[i]) extra[i] = chart.addLineSeries({ lineWidth: 1, priceLineVisible: false, lastValueVisible: false, crosshairMarkerVisible: false });
            extra[i].applyOptions({ color: l.color, lineStyle: l.dashed ? LineStyle.Dashed : LineStyle.Solid });
            extra[i].setData(l.points as never);
          });
          for (let i = (d.lines ?? []).length; i < extra.length; i++) extra[i].setData([]);
          const panes: Pane[] = [...(d.panes ?? []), ...(d.hist ? [{ id: "hist", hist: d.hist, refs: d.hist.threshold !== undefined ? [d.hist.threshold] : [] }] : [])];
          const H = panes.length ? Math.min(0.5, 0.17 * panes.length) : 0;
          candles.priceScale().applyOptions({ scaleMargins: { top: 0.05, bottom: panes.length ? H + 0.03 : 0.1 } });
          panes.forEach((p, i) => {
            let ps = paneSeries.get(p.id);
            if (!ps) { ps = { lines: [], hist: null, refs: [] }; paneSeries.set(p.id, ps); }
            if (p.hist) {
              if (!ps.hist) ps.hist = chart.addHistogramSeries({ priceScaleId: p.id, priceLineVisible: false, lastValueVisible: true });
              ps.hist.setData(p.hist.points as never);
            } else ps.hist?.setData([]);
            (p.lines ?? []).forEach((l, j) => {
              if (!ps.lines[j]) ps.lines[j] = chart.addLineSeries({ priceScaleId: p.id, lineWidth: 1, priceLineVisible: false, lastValueVisible: true, crosshairMarkerVisible: false });
              ps.lines[j].applyOptions({ color: l.color, lineStyle: l.dashed ? LineStyle.Dashed : LineStyle.Solid });
              ps.lines[j].setData(l.points as never);
            });
            for (let j = (p.lines ?? []).length; j < ps.lines.length; j++) ps.lines[j].setData([]);
            const step = H / panes.length;
            chart.priceScale(p.id).applyOptions({ scaleMargins: { top: 1 - H + i * step + 0.01, bottom: Math.max(0, H - (i + 1) * step) } });
            const owner = ps.hist ?? ps.lines[0];
            for (const r of ps.refs) owner?.removePriceLine(r);
            ps.refs = owner ? (p.refs ?? []).map((v) => owner.createPriceLine({ price: v, color: "#64748b", lineStyle: LineStyle.Dotted, lineWidth: 1, title: "", axisLabelVisible: false })) : [];
          });
          for (const [id, ps] of paneSeries)
            if (!panes.some((p) => p.id === id)) { ps.lines.forEach((x) => x.setData([])); ps.hist?.setData([]); }
          for (const l of lines) candles.removePriceLine(l);
          levelPrices = (d.levels ?? []).filter((l) => !l.dashed || l.title.startsWith("SL")).map((l) => l.price);
          lines = (d.levels ?? []).map((l) =>
            candles.createPriceLine({
              price: l.price, color: l.color, title: l.title, lineWidth: 1,
              lineStyle: l.dashed ? LineStyle.Dashed : LineStyle.Solid, axisLabelVisible: true,
            }),
          );
          // markers must sit on a candle's time: snap each to its minute
          const ms: SeriesMarker<Time>[] = (d.marks ?? [])
            .map((m) => ({
              time: (Math.floor(m.time / 60) * 60) as Time,
              position: m.up ? ("belowBar" as const) : ("aboveBar" as const),
              color: m.color,
              shape: m.shape === "circle" ? ("circle" as const) : m.shape === "square" ? ("square" as const) : m.up ? ("arrowUp" as const) : ("arrowDown" as const),
              text: m.text,
            }))
            .sort((a, b) => (a.time as number) - (b.time as number));
          candles.setMarkers(ms);
          if (first && d.bars.length) {
            chart.timeScale().fitContent();
            first = false;
          }
          const lb = d.bars[d.bars.length - 1];
          setLast(lb ? lb.close : null);
          profile = d.profile ?? null;
          redraw();
        })
        .catch((e: Error) => alive && setErr(e.message));
    run();
    const t = setInterval(run, everyMs);
    const ro = new ResizeObserver(() => {
      chart.applyOptions({ width: box.current?.clientWidth ?? 300 });
      redraw();
    });
    ro.observe(box.current);
    return () => {
      alive = false;
      clearInterval(t);
      ro.disconnect();
      chart.timeScale().unsubscribeVisibleLogicalRangeChange(redraw);
      chart.unsubscribeCrosshairMove(redraw);
      chart.remove();
    };
  }, deps);

  return (
    <div className="card">
      <div className="mb-2 flex flex-wrap items-center gap-2 text-xs">
        <span className="font-medium">{title}</span>
        {last !== null && <span className="text-slate-400">last {last.toFixed(2)}</span>}
        {err && <span className="text-red-400">{err}</span>}
      </div>
      <div className="relative w-full">
        <div ref={box} className="w-full" />
        <canvas ref={cv} className="pointer-events-none absolute left-0 top-0 z-10" />
      </div>
    </div>
  );
}
