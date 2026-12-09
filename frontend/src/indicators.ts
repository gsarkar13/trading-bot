// Indicators for the free charts (plan item A). They run in the browser, on the phone or
// laptop, so the 1 GB server does none of this work. Same definitions as the engine's
// Python versions where both exist (EMA seeded with the first value; Wilder ATR/RSI).

export interface OHLCV { time: number; open: number; high: number; low: number; close: number; volume: number }
export interface Pt { time: number; value: number }

export function ema(src: number[], n: number): (number | null)[] {
  const a = 2 / (n + 1);
  let v: number | null = null;
  return src.map((x, i) => {
    v = v === null ? x : a * x + (1 - a) * v;
    return i >= n - 1 ? v : null;
  });
}

export function sma(src: number[], n: number): (number | null)[] {
  let sum = 0;
  return src.map((x, i) => {
    sum += x;
    if (i >= n) sum -= src[i - n];
    return i >= n - 1 ? sum / n : null;
  });
}

/** Wilder smoothing (RMA), seeded with the simple mean of the first n values */
function rma(src: number[], n: number): (number | null)[] {
  let v: number | null = null;
  let sum = 0;
  return src.map((x, i) => {
    if (i < n) {
      sum += x;
      if (i === n - 1) v = sum / n;
      return i === n - 1 ? v : null;
    }
    v = (v as number) + (x - (v as number)) / n;
    return v;
  });
}

export function trueRange(b: OHLCV[]): number[] {
  return b.map((x, i) => (i === 0 ? x.high - x.low : Math.max(x.high - x.low, Math.abs(x.high - b[i - 1].close), Math.abs(x.low - b[i - 1].close))));
}

export function atr(b: OHLCV[], n = 14): (number | null)[] {
  return rma(trueRange(b), n);
}

export function rsi(src: number[], n = 14): (number | null)[] {
  const up = src.map((x, i) => (i === 0 ? 0 : Math.max(0, x - src[i - 1])));
  const dn = src.map((x, i) => (i === 0 ? 0 : Math.max(0, src[i - 1] - x)));
  const au = rma(up.slice(1), n), ad = rma(dn.slice(1), n);
  return [null, ...au.map((u, i) => (u === null || ad[i] === null ? null : ad[i] === 0 ? 100 : 100 - 100 / (1 + u / (ad[i] as number))))];
}

export function macd(src: number[], fast = 12, slow = 26, signal = 9) {
  const f = ema(src, fast), s = ema(src, slow);
  const line = f.map((x, i) => (x === null || s[i] === null ? null : x - (s[i] as number)));
  const start = line.findIndex((x) => x !== null);
  const sig: (number | null)[] = line.map(() => null);
  if (start >= 0) ema(line.slice(start) as number[], signal).forEach((v, i) => (sig[start + i] = v));
  const hist = line.map((x, i) => (x === null || sig[i] === null ? null : x - (sig[i] as number)));
  return { line, signal: sig, hist };
}

export function bollinger(src: number[], n = 20, k = 2) {
  const mid = sma(src, n);
  const sd = src.map((_, i) => {
    if (i < n - 1) return null;
    const w = src.slice(i - n + 1, i + 1), m = mid[i] as number;
    return Math.sqrt(w.reduce((a, x) => a + (x - m) ** 2, 0) / n);
  });
  return {
    mid,
    upper: mid.map((m, i) => (m === null || sd[i] === null ? null : m + k * (sd[i] as number))),
    lower: mid.map((m, i) => (m === null || sd[i] === null ? null : m - k * (sd[i] as number))),
  };
}

/** VWAP reset at each IST session; needs volume (index charts use the future's volume) */
export function vwap(b: OHLCV[]): (number | null)[] {
  let day = "", pv = 0, vol = 0;
  return b.map((x) => {
    const d = new Date(x.time * 1000).toLocaleDateString("en-CA", { timeZone: "Asia/Kolkata" });
    if (d !== day) { day = d; pv = 0; vol = 0; }
    pv += ((x.high + x.low + x.close) / 3) * x.volume;
    vol += x.volume;
    return vol > 0 ? pv / vol : null;
  });
}

export function supertrend(b: OHLCV[], n = 10, mult = 3): { value: (number | null)[]; up: boolean[] } {
  const a = atr(b, n);
  const value: (number | null)[] = [], up: boolean[] = [];
  let fu = 0, fl = 0, dirUp = true;
  b.forEach((x, i) => {
    const v = a[i];
    if (v === null) { value.push(null); up.push(true); return; }
    const hl2 = (x.high + x.low) / 2;
    const bu = hl2 + mult * v, bl = hl2 - mult * v;
    const pc = i > 0 ? b[i - 1].close : x.close;
    fu = value[i - 1] === null || value[i - 1] === undefined || bu < fu || pc > fu ? bu : fu;
    fl = value[i - 1] === null || value[i - 1] === undefined || bl > fl || pc < fl ? bl : fl;
    if (dirUp && x.close < fl) dirUp = false;
    else if (!dirUp && x.close > fu) dirUp = true;
    value.push(dirUp ? fl : fu);
    up.push(dirUp);
  });
  return { value, up };
}

export const toPts = (b: OHLCV[], v: (number | null)[]): Pt[] =>
  b.flatMap((x, i) => (v[i] === null || v[i] === undefined || Number.isNaN(v[i]) ? [] : [{ time: x.time, value: Math.round((v[i] as number) * 100) / 100 }]));

export type IndicatorType = "EMA" | "SMA" | "VWAP" | "BB" | "ST" | "PDHL" | "VOL" | "VP" | "RSI" | "MACD" | "ATR";
export interface Indicator { type: IndicatorType; n?: number; k?: number }

export const CATALOG: { type: IndicatorType; label: string; n?: number; k?: number; pane: boolean }[] = [
  { type: "EMA", label: "EMA", n: 20, pane: false },
  { type: "SMA", label: "SMA", n: 50, pane: false },
  { type: "VWAP", label: "VWAP", pane: false },
  { type: "BB", label: "Bollinger", n: 20, k: 2, pane: false },
  { type: "ST", label: "Supertrend", n: 10, k: 3, pane: false },
  { type: "PDHL", label: "PDH/PDL", pane: false },
  { type: "VOL", label: "Volume", pane: true },
  { type: "VP", label: "Volume profile", pane: false },
  { type: "RSI", label: "RSI", n: 14, pane: true },
  { type: "MACD", label: "MACD 12/26/9", pane: true },
  { type: "ATR", label: "ATR", n: 14, pane: true },
];

export const label = (i: Indicator) =>
  `${CATALOG.find((c) => c.type === i.type)?.label.split(" ")[0] ?? i.type}${i.n !== undefined && i.type !== "MACD" ? ` ${i.n}` : ""}${i.k !== undefined ? `,${i.k}` : ""}`;

export interface ProfileBin { lo: number; hi: number; vol: number }
export interface VolumeProfile { bins: ProfileBin[]; poc: number; vah: number; val: number }

/** Volume by price over the bars shown: each candle's volume spread evenly over its
 *  high-low range (a candle without volume counts 1). POC = the busiest price; the value
 *  area grows from it, the larger neighbour first, until it holds 70% of the volume.
 *  Same rule as the lab's `volume_profile` (app/research/lab/price_action.py). */
export function volumeProfile(b: OHLCV[], bins = 40, area = 0.7): VolumeProfile | null {
  if (!b.length) return null;
  const lo = Math.min(...b.map((x) => x.low)), hi = Math.max(...b.map((x) => x.high));
  if (!(hi > lo)) return null;
  const step = (hi - lo) / bins;
  const vol = new Array<number>(bins).fill(0);
  for (const x of b) {
    const i0 = Math.min(bins - 1, Math.floor((x.low - lo) / step));
    const i1 = Math.min(bins - 1, Math.floor((x.high - lo) / step));
    const w = (x.volume || 1) / (i1 - i0 + 1);
    for (let i = i0; i <= i1; i++) vol[i] += w;
  }
  const total = vol.reduce((a, v) => a + v, 0);
  const poc = vol.reduce((bi, v, i) => (v > vol[bi] ? i : bi), 0);
  let a = poc, z = poc, got = vol[poc];
  while (got < area * total && (a > 0 || z < bins - 1)) {
    const down = a > 0 ? vol[a - 1] : -1, up = z < bins - 1 ? vol[z + 1] : -1;
    if (up >= down) { z++; got += up; } else { a--; got += down; }
  }
  const r = (v: number) => Math.round(v * 100) / 100;
  return {
    bins: vol.map((v, i) => ({ lo: lo + i * step, hi: lo + (i + 1) * step, vol: v })),
    poc: r(lo + (poc + 0.5) * step), vah: r(lo + (z + 1) * step), val: r(lo + a * step),
  };
}
