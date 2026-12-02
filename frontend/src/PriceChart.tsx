import { useEffect, useRef, useState } from "react";
import {
  createChart, ColorType, LineStyle,
  type AutoscaleInfo, type IChartApi, type IPriceLine, type ISeriesApi, type SeriesMarker, type Time,
} from "lightweight-charts";

export interface Bar { time: number; open: number; high: number; low: number; close: number }
export interface Level { price: number; color: string; title: string; dashed?: boolean }
export interface Mark { time: number; color: string; text: string; up: boolean; shape?: "arrow" | "circle" | "square" }
export interface Line { name: string; color: string; dashed?: boolean; points: { time: number; value: number }[] }
export interface Hist { name: string; threshold?: number; points: { time: number; value: number; color?: string }[] }
export interface ChartData {
  bars: Bar[]; line?: { time: number; value: number }[]; lines?: Line[]; hist?: Hist | null;
  levels?: Level[]; marks?: Mark[];
}

// IST labels, like the rest of the page (data is in UTC epoch seconds)
const hm = (t: number) =>
  new Date(t * 1000).toLocaleTimeString("en-IN", { timeZone: "Asia/Kolkata", hour: "2-digit", minute: "2-digit", hour12: false });

/** One candlestick chart that reloads itself every `everyMs`. Read-only. */
export function PriceChart({ title, load, everyMs, height = 280, deps }: {
  title: string;
  load: () => Promise<ChartData>;
  everyMs: number;
  height?: number;
  deps: unknown[];
}) {
  const box = useRef<HTMLDivElement>(null);
  const [err, setErr] = useState<string | null>(null);
  const [last, setLast] = useState<number | null>(null);

  useEffect(() => {
    if (!box.current) return;
    const chart: IChartApi = createChart(box.current, {
      height,
      layout: { background: { type: ColorType.Solid, color: "#0f172a" }, textColor: "#cbd5e1" },
      grid: { vertLines: { color: "#1e293b" }, horzLines: { color: "#1e293b" } },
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
    let hist: ISeriesApi<"Histogram"> | null = null;
    let histLine: IPriceLine | null = null;
    let lines: IPriceLine[] = [];
    let alive = true;
    let first = true;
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
          if (d.hist) {
            if (!hist) {
              hist = chart.addHistogramSeries({ priceScaleId: "hist", priceLineVisible: false, lastValueVisible: true });
              chart.priceScale("hist").applyOptions({ scaleMargins: { top: 0.78, bottom: 0 } });
              candles.priceScale().applyOptions({ scaleMargins: { top: 0.05, bottom: 0.25 } });
            }
            hist.setData(d.hist.points as never);
            if (histLine) hist.removePriceLine(histLine);
            histLine = d.hist.threshold !== undefined
              ? hist.createPriceLine({ price: d.hist.threshold, color: "#22c55e", lineStyle: LineStyle.Dotted, lineWidth: 1, title: `${d.hist.name} ${d.hist.threshold}`, axisLabelVisible: false })
              : null;
          }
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
        })
        .catch((e: Error) => alive && setErr(e.message));
    run();
    const t = setInterval(run, everyMs);
    const ro = new ResizeObserver(() => chart.applyOptions({ width: box.current?.clientWidth ?? 300 }));
    ro.observe(box.current);
    return () => {
      alive = false;
      clearInterval(t);
      ro.disconnect();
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
      <div ref={box} className="w-full" />
    </div>
  );
}
