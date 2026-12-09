"""Per-strategy charts for the dashboard (plan item B).

The overlays are computed by replaying the strategy's OWN indicator classes over the
stored 1-minute candles, with the strategy's own parameters, so the chart shows what the
strategy sees: for EMA200 hammer the 1m EMA200 with its touch band, the 15m EMA200
trend, ATR, futures RVOL against the threshold and every hammer / shooting star in the
trend's direction; for PDH/PDL the previous day's high/low and the breakout levels
(level +- buffer); for the five paper strategies (D77) their levels: pivot P/R1/S1,
CPR top/bottom, Camarilla H3/H4/L3/L4, the 9/21 EMAs, the 200 EMA on 15m and 30m, or
yesterday's high/low (PDH/PDL reversal).
Signals and trades are drawn from the database. Pure and read-only.

Display timeframes above 1 minute show resampled candles; each overlay takes the value
at the bucket's last minute, and markers move to the bucket's start.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterable
from typing import Any

from pydantic import BaseModel

from app.config.schema import (
    CamarillaBreakoutParams,
    Ema200HammerParams,
    Ema200ReversalParams,
    EmaCrossParams,
    NarrowCprParams,
    Nr7Params,
    OrbAdxParams,
    PdhPdlParams,
    PdhPdlReversalParams,
    PinBarVwapParams,
    PivotR1S1Params,
    SupertrendParams,
    VolEngulfParams,
)
from app.core.timeutil import to_ist
from app.data.bars import Bar
from app.data.resample import bucket_start, resample
from app.indicators.core import ATR, EMA, RVOLSma, RVOLTimeOfDay, is_hammer, is_shooting_star
from app.strategies.common import Aggregator, TrendFilter15

Point = dict[str, Any]


def _t(ts: dt.datetime) -> int:
    return int(ts.timestamp())


def _ema_hammer(p: Ema200HammerParams, bars: list[Bar], fut_vol: dict[int, int]) -> dict[str, Any]:
    trend = TrendFilter15(
        p.trend.ema_period,
        p.warmup_multiple,
        p.trend.strict_hammer,
        p.trend.strict_n_bars,
        p.min_range_atr,
        p.tol_value if p.tol_mode == "atr" else 0.0,
        p.tol_value if p.tol_mode == "points" else 0.0,
    )
    ema, atr = EMA(p.ema_period_1m, p.warmup_multiple), ATR(p.atr_period)
    rv: RVOLSma | RVOLTimeOfDay = (
        RVOLSma(p.rvol_lookback) if p.rvol_mode == "sma20" else RVOLTimeOfDay(p.rvol_lookback)
    )
    kw = {
        "min_range_atr": p.min_range_atr,
        "wick_to_body_min": p.lower_wick_to_body_min,
        "opposite_wick_max": p.opposite_wick_to_range_max,
    }
    rows: list[dict[str, Any]] = []
    for b in bars:
        vol = fut_vol.get(_t(b.ts)) if p.rvol_source == "futures" else None
        vbar = None if vol is None else Bar(b.ts, b.open, b.high, b.low, b.close, vol)
        r = None
        if vol is not None and vbar is not None:
            r = rv.value_for(vol) if isinstance(rv, RVOLSma) else rv.value_for(vbar)
        trend.add_1m(b)
        tr = trend.direction()
        e, a = ema.update(b.close), atr.update(b)
        if vol is not None and vbar is not None:
            if isinstance(rv, RVOLSma):
                rv.add(vol)
            else:
                rv.add(vbar)
        tol = p.tol_value * a if p.tol_mode == "atr" else p.tol_value
        ready = ema.ready and atr.ready and trend.ready and rv.ready
        pattern = touch = False
        if tr == "bull":
            touch = b.low <= e + tol and b.close > e
            pattern = is_hammer(b, a, **kw)
        elif tr == "bear":
            touch = b.high >= e - tol and b.close < e
            pattern = is_shooting_star(b, a, **kw)
        rows.append(
            {
                "ts": b.ts,
                "ema": e if ema.ready else None,
                "ema15": trend.ema.value if trend.ready else None,
                "atr": a if atr.ready else None,
                "tol": tol,
                "rvol": r,
                "trend": tr,
                "touch": touch,
                "pattern": pattern,
                "setup": bool(
                    ready and touch and pattern and r is not None and r >= p.rvol_threshold
                ),
                "ready": ready,
            }
        )
    return {"rows": rows}


def _pdh_pdl(p: PdhPdlParams, bars: list[Bar]) -> dict[str, Any]:
    atr = ATR(p.atr_period)
    by_day: dict[dt.date, tuple[float, float]] = {}
    for b in bars:
        d = to_ist(b.ts).date()
        h, lo = by_day.get(d, (b.high, b.low))
        by_day[d] = (max(h, b.high), min(lo, b.low))
    days = sorted(by_day)
    prior = {d: by_day[days[i - 1]] for i, d in enumerate(days) if i > 0}
    rows: list[dict[str, Any]] = []
    for b in bars:
        a = atr.update(b)
        pd = prior.get(to_ist(b.ts).date())
        buf = p.buffer_value * a if p.buffer_mode == "atr" else p.buffer_value
        rows.append(
            {
                "ts": b.ts,
                "pdh": pd[0] if pd else None,
                "pdl": pd[1] if pd else None,
                "up": pd[0] + buf if pd and atr.ready else None,
                "dn": pd[1] - buf if pd and atr.ready else None,
                "atr": a if atr.ready else None,
                "buffer": buf if atr.ready else None,
                "ready": bool(pd and atr.ready),
            }
        )
    return {"rows": rows}


LAB_PARAMS = (
    PivotR1S1Params,
    NarrowCprParams,
    CamarillaBreakoutParams,
    EmaCrossParams,
    Ema200ReversalParams,
    PdhPdlReversalParams,
    SupertrendParams,
    Nr7Params,
    OrbAdxParams,
    PinBarVwapParams,
    VolEngulfParams,
)


def _lab_levels(
    params: BaseModel, bars: list[Bar], fut_vol: dict[int, int] | None = None
) -> dict[str, Any]:
    """Levels of the paper strategies, as their rules compute them (yesterday's daily
    candle; EMAs / Supertrend on completed candles of the strategy's timeframe; the day's
    opening range; VWAP weighted by the future's volume)."""
    from app.research.lab.ind import Supertrend as SupertrendInd

    fut_vol = fut_vol or {}
    by_day: dict[dt.date, list[float]] = {}
    for b in bars:
        d = to_ist(b.ts).date()
        v = by_day.get(d)
        if v is None:
            by_day[d] = [b.high, b.low, b.close]
        else:
            v[0], v[1], v[2] = max(v[0], b.high), min(v[1], b.low), b.close
    days = sorted(by_day)
    prior = {d: by_day[days[i - 1]] for i, d in enumerate(days) if i > 0}
    emas: list[tuple[str, Aggregator, EMA, int]] = []
    if isinstance(params, EmaCrossParams):
        emas = [
            (f"ema{params.fast}", Aggregator(params.tf), EMA(params.fast, 1), params.slow * 2),
            (f"ema{params.slow}", Aggregator(params.tf), EMA(params.slow, 1), params.slow * 2),
        ]
    elif isinstance(params, PinBarVwapParams):
        emas = [("ema50", Aggregator(params.tf), EMA(50, 1), 50)]
    elif isinstance(params, Ema200ReversalParams):
        emas = [
            (
                f"ema{params.ema_period}_{tf}m",
                Aggregator(tf),
                EMA(params.ema_period, 1),
                params.ema_period,
            )
            for tf in sorted(set(params.timeframes))
        ]
    vals: dict[str, float | None] = {k: None for k, *_ in emas}
    st_agg = st_ind = None
    if isinstance(params, SupertrendParams):
        st_agg, st_ind = Aggregator(params.tf), SupertrendInd(params.period, params.mult)
        vals["supertrend"] = None
    narrowest = {
        d: by_day[days[i - 1]][0] - by_day[days[i - 1]][1]
        <= min(by_day[x][0] - by_day[x][1] for x in days[max(0, i - params.days) : i])
        for i, d in enumerate(days)
        if isinstance(params, Nr7Params) and i >= params.days
    }
    day_hl: dict[dt.date, list[float]] = {}
    vw: dict[dt.date, list[float]] = {}
    rows: list[dict[str, Any]] = []
    for b in bars:
        row: dict[str, Any] = {"ts": b.ts}
        today = to_ist(b.ts).date()
        pd = prior.get(today)
        or_min = (
            params.or_minutes
            if isinstance(params, OrbAdxParams)
            else 15
            if isinstance(params, VolEngulfParams)  # its levels: PDH/PDL, VWAP, 15-min range
            else None
        )
        if or_min is not None:
            hl = day_hl.setdefault(today, [b.high, b.low, 0])
            if hl[2] < or_min:
                hl[0], hl[1], hl[2] = max(hl[0], b.high), min(hl[1], b.low), hl[2] + 1
            if hl[2] >= or_min:
                row |= {"or_high": hl[0], "or_low": hl[1]}
        if isinstance(params, (PinBarVwapParams, VolEngulfParams)):
            v = vw.setdefault(today, [0.0, 0.0])
            w = float(fut_vol.get(int(b.ts.timestamp()), 0)) or 1.0
            v[0] += (b.high + b.low + b.close) / 3 * w
            v[1] += w
            row["vwap"] = v[0] / v[1]
        if st_agg is not None and st_ind is not None:
            done = st_agg.add(b)
            if done is not None:
                vals["supertrend"] = st_ind.update(done)
        if pd is not None:
            h, lo, c = pd
            p = (h + lo + c) / 3
            if isinstance(params, PivotR1S1Params):
                row |= {"pivot": p, "r1": 2 * p - lo, "s1": 2 * p - h}
            elif isinstance(params, NarrowCprParams):
                bc = (h + lo) / 2
                tc = 2 * p - bc
                top, bot = max(tc, bc), min(tc, bc)
                row |= {
                    "cpr_top": top,
                    "cpr_bottom": bot,
                    "cpr_width_pct": round((top - bot) / p * 100, 3),
                    "narrow": (top - bot) / p <= 0.0025,
                }
            elif isinstance(params, (PdhPdlReversalParams, VolEngulfParams)):
                row |= {"pdh": h, "pdl": lo}
            elif isinstance(params, Nr7Params):
                row |= {"pdh": h, "pdl": lo, "nr7_day": narrowest.get(today, False)}
            elif isinstance(params, CamarillaBreakoutParams):
                r = (h - lo) * 1.1
                row |= {"h4": c + r / 2, "h3": c + r / 4, "l3": c - r / 4, "l4": c - r / 2}
        for k, agg, ema, need in emas:
            done = agg.add(b)
            if done is not None:
                ema.update(done.close)
                vals[k] = ema.value if ema.count > need else None
        row |= vals
        row["ready"] = pd is not None and all(v is not None for v in vals.values())
        rows.append(row)
    return {"rows": rows}


def strategy_chart(
    sid: str,
    params: BaseModel,
    bars_1m: list[Bar],
    fut_vol: dict[int, int],
    show_from: dt.datetime,
    tf: int,
    signals: Iterable[dict[str, Any]] = (),
    trades: Iterable[dict[str, Any]] = (),
) -> dict[str, Any]:
    if isinstance(params, Ema200HammerParams):
        calc = _ema_hammer(params, bars_1m, fut_vol)
    elif isinstance(params, PdhPdlParams):
        calc = _pdh_pdl(params, bars_1m)
    elif isinstance(params, LAB_PARAMS):
        calc = _lab_levels(params, bars_1m, fut_vol)
    else:
        raise ValueError(f"no chart for strategy {sid}")
    shown = [b for b in bars_1m if b.ts >= show_from]
    rows = [r for r in calc["rows"] if r["ts"] >= show_from]
    # display buckets: each overlay takes the value at the bucket's LAST minute
    last_in_bucket: dict[int, dict[str, Any]] = {}
    for r in rows:
        last_in_bucket[_t(bucket_start(r["ts"], tf))] = r
    candles = [
        {"time": _t(b.ts), "open": b.open, "high": b.high, "low": b.low, "close": b.close}
        for b, _ in resample(shown, tf)
    ]

    def series(field: str, digits: int = 2) -> list[Point]:
        return [
            {"time": t, "value": round(r[field], digits)}
            for t, r in sorted(last_in_bucket.items())
            if r.get(field) is not None
        ]

    lines: list[dict[str, Any]] = []
    hist: dict[str, Any] | None = None
    marks: list[dict[str, Any]] = []
    if isinstance(params, Ema200HammerParams):
        p = params
        lines = [
            {"name": f"EMA{p.ema_period_1m} (1m)", "color": "#38bdf8", "points": series("ema")},
            {
                "name": "touch band",
                "color": "#38bdf866",
                "dashed": True,
                "points": [
                    {"time": t, "value": round(r["ema"] + r["tol"], 2)}
                    for t, r in sorted(last_in_bucket.items())
                    if r["ema"] is not None
                ],
            },
            {
                "name": "",
                "color": "#38bdf866",
                "dashed": True,
                "points": [
                    {"time": t, "value": round(r["ema"] - r["tol"], 2)}
                    for t, r in sorted(last_in_bucket.items())
                    if r["ema"] is not None
                ],
            },
            {
                "name": f"EMA{p.trend.ema_period} (15m) trend",
                "color": "#f59e0b",
                "points": series("ema15"),
            },
        ]
        hist = {
            "name": f"RVOL ({p.rvol_source})",
            "threshold": p.rvol_threshold,
            "points": [
                {
                    "time": t,
                    "value": round(r["rvol"], 2),
                    "color": "#22c55e99" if r["rvol"] >= p.rvol_threshold else "#64748b99",
                }
                for t, r in sorted(last_in_bucket.items())
                if r["rvol"] is not None
            ],
        }
        for r in rows:
            if r["pattern"] and r["trend"]:
                bull = r["trend"] == "bull"
                marks.append(
                    {
                        "time": _t(bucket_start(r["ts"], tf)),
                        "color": "#22c55e" if r["setup"] else "#94a3b8",
                        # label only the candles that met every condition; others are dots
                        "text": (("hammer" if bull else "star") + " ✓") if r["setup"] else "",
                        "up": bull,
                        "shape": "circle",
                    }
                )
    elif isinstance(params, LAB_PARAMS):
        colors = {
            "pivot": "#94a3b8",
            "r1": "#22c55e",
            "s1": "#ef4444",
            "cpr_top": "#22c55e",
            "cpr_bottom": "#ef4444",
            "pdh": "#ef4444",
            "pdl": "#22c55e",
            "or_high": "#22c55e",
            "or_low": "#ef4444",
            "h4": "#22c55e",
            "h3": "#86efac",
            "l3": "#fca5a5",
            "l4": "#ef4444",
        }
        keys = [k for k in (calc["rows"][-1] if calc["rows"] else {}) if k not in ("ts", "ready")]
        palette = ["#38bdf8", "#f59e0b", "#a78bfa"]
        lines = [
            {
                "name": k.upper().replace("_", " "),
                "color": colors.get(k, palette[i % len(palette)]),
                "dashed": k in colors,
                "points": series(k),
            }
            for i, k in enumerate(
                k for k in keys if k not in ("cpr_width_pct", "narrow", "nr7_day")
            )
        ]
    else:
        lines = [
            {"name": "PDH", "color": "#22c55e", "dashed": True, "points": series("pdh")},
            {"name": "PDL", "color": "#ef4444", "dashed": True, "points": series("pdl")},
            {"name": "buy CE above", "color": "#22c55e", "points": series("up")},
            {"name": "buy PE below", "color": "#ef4444", "points": series("dn")},
        ]
    for s in signals:
        marks.append(
            {
                "time": _t(bucket_start(s["at"], tf)),
                "color": "#38bdf8" if str(s["outcome"]).startswith("OPENED") else "#a78bfa",
                "text": f"{'CE' if s['direction'] == 'LONG_CE' else 'PE'} {str(s['outcome'])[:14]}",
                "up": s["direction"] == "LONG_CE",
                "shape": "arrow",
            }
        )
    for tr in trades:
        if tr.get("exit_at") is not None:
            net = tr.get("net")
            marks.append(
                {
                    "time": _t(bucket_start(tr["exit_at"], tf)),
                    "color": "#f59e0b",
                    "text": "exit" + ("" if net is None else f" {net:+.0f}"),
                    "up": False,
                    "shape": "square",
                }
            )
    last = calc["rows"][-1] if calc["rows"] else {}
    now = {k: (round(v, 2) if isinstance(v, float) else v) for k, v in last.items() if k != "ts"}
    return {
        "bars": candles,
        "lines": lines,
        "hist": hist,
        "marks": sorted(marks, key=lambda m: m["time"]),
        "now": now,
    }
