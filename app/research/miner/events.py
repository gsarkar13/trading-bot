"""Every candle formation, and every close through a level, over the whole history, with
where it happened (levels it touched) and in what context (D126).

One pass over the 1-minute candles builds 5/15/30/60-minute candles (session-aligned,
completed candles only), their indicators, the day's levels and the higher timeframes'
EMAs. When a candle completes, its patterns become events; each event enters at the next
minute's open, so nothing looks ahead."""

from __future__ import annotations

import datetime as dt
from collections import deque
from dataclasses import dataclass, field

from app.research.miner.data import MinerData

TFS = (5, 15, 30, 60)
OPEN_MOD = 555  # 09:15
FIRST_ENTRY = 570  # 09:30
LAST_ENTRY = 885  # 14:45
SQUARE_OFF = 910  # 15:10
TOUCH_ATR = 0.2  # a level counts as touched within 0.2 x ATR
STOP_BUFFER_ATR = 0.1


@dataclass(slots=True)
class Candle:
    o: float
    h: float
    lo: float
    c: float
    v: float
    end: int  # index of its last minute

    @property
    def body(self) -> float:
        return abs(self.c - self.o)

    @property
    def rng(self) -> float:
        return self.h - self.lo


@dataclass(slots=True)
class Event:
    id: int
    tf: int
    pattern: str
    direction: int  # +1 = buy CE, -1 = buy PE
    day: int
    signal: int  # minute index of the pattern candle's last minute
    entry_idx: int
    entry: float
    stop: float
    atr: float
    locations: tuple[str, ...]
    context: tuple[str, ...]
    dte: int

    @property
    def risk(self) -> float:
        return abs(self.entry - self.stop)


@dataclass(slots=True)
class TfPoint:
    """A completed candle of the event's timeframe, for trailing exits."""

    end: int
    lo: float
    h: float
    c: float
    ema20: float
    vwap: float
    atr: float


# ------------------------------------------------------------------ indicators
class Ema:
    __slots__ = ("a", "n", "v")

    def __init__(self, n: int) -> None:
        self.a, self.v, self.n = 2 / (n + 1), None, 0  # type: float, float | None, int

    def up(self, x: float) -> float:
        self.v = x if self.v is None else self.a * x + (1 - self.a) * self.v
        self.n += 1
        return self.v


class Wilder:
    __slots__ = ("k", "n", "s", "v")

    def __init__(self, n: int) -> None:
        self.n, self.v, self.k, self.s = n, None, 0, 0.0  # type: int, float | None, int, float

    def up(self, x: float) -> float | None:
        if self.v is None:
            self.k += 1
            self.s += x
            if self.k == self.n:
                self.v = self.s / self.n
            return self.v
        self.v = (self.v * (self.n - 1) + x) / self.n
        return self.v


@dataclass
class TfState:
    tf: int
    ema20: Ema = field(default_factory=lambda: Ema(20))
    ema50: Ema = field(default_factory=lambda: Ema(50))
    ema200: Ema = field(default_factory=lambda: Ema(200))
    ema12: Ema = field(default_factory=lambda: Ema(12))
    ema26: Ema = field(default_factory=lambda: Ema(26))
    sig9: Ema = field(default_factory=lambda: Ema(9))
    atr: Wilder = field(default_factory=lambda: Wilder(14))
    up: Wilder = field(default_factory=lambda: Wilder(14))
    dn: Wilder = field(default_factory=lambda: Wilder(14))
    pdm: Wilder = field(default_factory=lambda: Wilder(14))
    mdm: Wilder = field(default_factory=lambda: Wilder(14))
    trs: Wilder = field(default_factory=lambda: Wilder(14))
    dx: Wilder = field(default_factory=lambda: Wilder(14))
    closes: deque[float] = field(default_factory=lambda: deque(maxlen=20))
    vols: deque[float] = field(default_factory=lambda: deque(maxlen=20))
    last: deque[Candle] = field(default_factory=lambda: deque(maxlen=5))
    cur: Candle | None = None
    bucket: int = -1
    count: int = 0
    rsi: float | None = None
    adx: float | None = None
    macd_hist: float | None = None
    swing_h: deque[float] = field(default_factory=lambda: deque(maxlen=2))
    swing_l: deque[float] = field(default_factory=lambda: deque(maxlen=2))

    def complete(self, k: Candle) -> None:
        prev = self.last[-1] if self.last else None
        if prev is not None:
            tr = max(k.h - k.lo, abs(k.h - prev.c), abs(k.lo - prev.c))
            ch = k.c - prev.c
            self.up.up(max(ch, 0.0))
            self.dn.up(max(-ch, 0.0))
            if self.up.v is not None and self.dn.v is not None:
                self.rsi = 100.0 if self.dn.v == 0 else 100 - 100 / (1 + self.up.v / self.dn.v)
            um, dm = k.h - prev.h, prev.lo - k.lo
            self.pdm.up(um if um > dm and um > 0 else 0.0)
            self.mdm.up(dm if dm > um and dm > 0 else 0.0)
            t = self.trs.up(tr)
            if t and self.pdm.v is not None and self.mdm.v is not None:
                pdi, mdi = 100 * self.pdm.v / t, 100 * self.mdm.v / t
                s = pdi + mdi
                self.adx = self.dx.up(100 * abs(pdi - mdi) / s if s else 0.0)
        else:
            tr = k.h - k.lo
        self.atr.up(tr)
        self.ema20.up(k.c)
        self.ema50.up(k.c)
        self.ema200.up(k.c)
        m = self.ema12.up(k.c) - self.ema26.up(k.c)
        self.macd_hist = m - self.sig9.up(m)
        self.closes.append(k.c)
        self.vols.append(k.v)
        self.last.append(k)
        self.count += 1
        if len(self.last) == 5:  # fractal swing: the middle of 5 candles
            mid = self.last[2]
            if all(mid.h > x.h for i, x in enumerate(self.last) if i != 2):
                self.swing_h.append(mid.h)
            if all(mid.lo < x.lo for i, x in enumerate(self.last) if i != 2):
                self.swing_l.append(mid.lo)

    def bollinger(self) -> tuple[float, float] | None:
        if len(self.closes) < 20:
            return None
        mu = sum(self.closes) / 20
        sd = (sum((x - mu) ** 2 for x in self.closes) / 20) ** 0.5
        return mu + 2 * sd, mu - 2 * sd

    def vol_ratio(self) -> float | None:
        if len(self.vols) < 20 or not self.last or self.last[-1].v <= 0:
            return None
        prior = list(self.vols)[:-1]
        avg = sum(prior) / len(prior)
        return self.last[-1].v / avg if avg > 0 else None


# ------------------------------------------------------------------ patterns
def patterns(last: deque[Candle], atr: float) -> list[tuple[str, int, list[Candle]]]:
    """Formations completed by the latest candle: (name, direction, candles involved)."""
    out: list[tuple[str, int, list[Candle]]] = []
    if not last or atr <= 0:
        return out
    b = last[-1]
    rng, body = b.rng, max(b.body, 0.05)
    upper, lower = b.h - max(b.o, b.c), min(b.o, b.c) - b.lo
    bull, bear = b.c > b.o, b.c < b.o
    if rng >= 0.5 * atr:
        if lower >= 2 * body and upper <= 0.25 * rng and b.c >= b.lo + rng * 2 / 3:
            out.append(("hammer", 1, [b]))
        if upper >= 2 * body and lower <= 0.25 * rng and b.c <= b.h - rng * 2 / 3:
            out.append(("shooting_star", -1, [b]))
    if b.body >= 0.8 * rng and rng >= atr:
        out.append(("marubozu_bull", 1, [b]) if bull else ("marubozu_bear", -1, [b]))
    if len(last) >= 2:
        p = last[-2]
        big = b.body >= p.body and b.body >= 0.3 * atr
        if p.c < p.o and bull and b.c >= p.o and b.o <= p.c and big:
            out.append(("engulfing_bull", 1, [p, b]))
        if p.c > p.o and bear and b.c <= p.o and b.o >= p.c and big:
            out.append(("engulfing_bear", -1, [p, b]))
        if b.h > p.h and b.lo < p.lo and b.body >= 0.5 * rng:
            if bull and b.c > p.h:
                out.append(("outside_bull", 1, [p, b]))
            if bear and b.c < p.lo:
                out.append(("outside_bear", -1, [p, b]))
        if p.rng >= 0.3 * atr and p.body <= 0.1 * p.rng:
            if bull and b.c > p.h:
                out.append(("doji_reversal_up", 1, [p, b]))
            if bear and b.c < p.lo:
                out.append(("doji_reversal_dn", -1, [p, b]))
        if abs(b.lo - p.lo) <= 0.1 * atr and p.c < p.o and bull:
            out.append(("tweezer_bottom", 1, [p, b]))
        if abs(b.h - p.h) <= 0.1 * atr and p.c > p.o and bear:
            out.append(("tweezer_top", -1, [p, b]))
    if len(last) >= 3:
        q, p = last[-3], last[-2]
        if p.h <= q.h and p.lo >= q.lo:  # p inside q
            if b.c > p.h and bull:
                out.append(("inside_break_up", 1, [q, p, b]))
            if b.c < p.lo and bear:
                out.append(("inside_break_dn", -1, [q, p, b]))
        star = q.body >= 0.5 * atr and p.body <= 0.3 * q.body
        if star and q.c < q.o and bull and b.c > (q.o + q.c) / 2:
            out.append(("morning_star", 1, [q, p, b]))
        if star and q.c > q.o and bear and b.c < (q.o + q.c) / 2:
            out.append(("evening_star", -1, [q, p, b]))
        three = [q, p, b]
        if all(x.c > x.o and x.body >= 0.3 * atr for x in three) and q.c < p.c < b.c:
            out.append(("three_soldiers", 1, three))
        if all(x.c < x.o and x.body >= 0.3 * atr for x in three) and q.c > p.c > b.c:
            out.append(("three_crows", -1, three))
    return out


# ------------------------------------------------------------------ the pass
@dataclass
class DayLevels:
    open: float = 0.0
    hi: float = 0.0
    lo: float = 0.0
    tw_sum: float = 0.0
    tw_n: int = 0
    or15: tuple[float, float] | None = None
    or30: tuple[float, float] | None = None
    fixed: dict[str, float] = field(default_factory=dict)

    @property
    def vwap(self) -> float:
        return self.tw_sum / self.tw_n if self.tw_n else self.open


def fixed_levels(prior: tuple[float, float, float] | None) -> dict[str, float]:
    if prior is None:
        return {}
    h, lo, c = prior
    p = (h + lo + c) / 3
    bc = (h + lo) / 2
    tc = 2 * p - bc
    r = h - lo
    return {
        "pdh": h,
        "pdl": lo,
        "pdc": c,
        "cpr_p": p,
        "cpr_bc": bc,
        "cpr_tc": tc,
        "cam_h3": c + 1.1 * r / 4,
        "cam_l3": c - 1.1 * r / 4,
        "cam_h4": c + 1.1 * r / 2,
        "cam_l4": c - 1.1 * r / 2,
    }


@dataclass
class Found:
    events: list[Event]
    trail: dict[int, dict[int, list[TfPoint]]]  # tf -> day -> completed candles


def find_events(data: MinerData, tfs: tuple[int, ...] = TFS) -> Found:
    m = data.m
    st = {tf: TfState(tf) for tf in tfs}
    events: list[Event] = []
    trail: dict[int, dict[int, list[TfPoint]]] = {tf: {} for tf in tfs}
    week_hl: tuple[float, float] | None = None  # previous week's high/low
    cur_week: tuple[int, int] | None = None
    this_week: list[float] = []
    lv = DayLevels()
    n = len(m)
    for di, d in enumerate(data.days):
        a, z = data.day_start[di], data.day_end[di]
        wk = d.isocalendar()[:2]
        if cur_week != wk:
            if this_week:
                week_hl = (this_week[0], this_week[1])
            cur_week, this_week = wk, []
        lv = DayLevels(open=m.o[a], hi=m.h[a], lo=m.lo[a], fixed=fixed_levels(data.prior[di]))
        if week_hl:
            lv.fixed["pwh"], lv.fixed["pwl"] = week_hl
        for s in st.values():
            s.cur, s.bucket = None, -1
        for i in range(a, z):
            mod = m.mod[i]
            lv.hi, lv.lo = max(lv.hi, m.h[i]), min(lv.lo, m.lo[i])
            lv.tw_sum += (m.h[i] + m.lo[i] + m.c[i]) / 3
            lv.tw_n += 1
            if mod == 569:
                lv.or15 = (lv.hi, lv.lo)
            if mod == 584:
                lv.or30 = (lv.hi, lv.lo)
            done: list[TfState] = []
            for s in st.values():
                bk = (mod - OPEN_MOD) // s.tf
                if s.cur is None or bk != s.bucket:
                    s.cur = Candle(m.o[i], m.h[i], m.lo[i], m.c[i], m.vol[i], i)
                    s.bucket = bk
                else:
                    k = s.cur
                    k.h, k.lo, k.c, k.v, k.end = (
                        max(k.h, m.h[i]),
                        min(k.lo, m.lo[i]),
                        m.c[i],
                        k.v + m.vol[i],
                        i,
                    )
                last_of_day = i + 1 >= z
                nxt = (m.mod[i + 1] - OPEN_MOD) // s.tf if not last_of_day else -1
                if last_of_day or nxt != bk:
                    s.complete(s.cur)
                    done.append(s)
                    atr = s.atr.v or 0.0
                    trail[s.tf].setdefault(di, []).append(
                        TfPoint(i, s.cur.lo, s.cur.h, s.cur.c, s.ema20.v or s.cur.c, lv.vwap, atr)
                    )
                    s.cur = None
            for s in done:
                if i + 1 >= n or i + 1 >= z:
                    continue
                if not FIRST_ENTRY <= m.mod[i + 1] <= LAST_ENTRY or s.count < 60:
                    continue
                atr = s.atr.v or 0.0
                if atr <= 0:
                    continue
                events.extend(_events_at(data, st, s, lv, di, i, atr, len(events)))
        this_week = (
            [max(this_week[0], lv.hi), min(this_week[1], lv.lo)] if this_week else [lv.hi, lv.lo]
        )
    return Found(events, trail)


def _levels(st: dict[int, TfState], s: TfState, lv: DayLevels, mod_next: int) -> dict[str, float]:
    out = dict(lv.fixed)
    out["day_open"] = lv.open
    out["vwap"] = lv.vwap
    if lv.or15 and mod_next >= 570:
        out["or15_h"], out["or15_l"] = lv.or15
    if lv.or30 and mod_next >= 585:
        out["or30_h"], out["or30_l"] = lv.or30
    for tf, x in st.items():
        if tf < s.tf:
            continue  # only this timeframe and higher ones
        if x.ema50.v is not None and x.ema50.n >= 50:
            out[f"ema50_{tf}m"] = x.ema50.v
        if x.ema200.v is not None and x.ema200.n >= 200:
            out[f"ema200_{tf}m"] = x.ema200.v
    if s.ema20.v is not None:
        out[f"ema20_{s.tf}m"] = s.ema20.v
    bb = s.bollinger()
    if bb:
        out["bb_up"], out["bb_lo"] = bb
    h60 = st.get(60)
    if h60:
        for j, v in enumerate(h60.swing_h):
            out[f"swing_h{j}"] = v
        for j, v in enumerate(h60.swing_l):
            out[f"swing_l{j}"] = v
    return out


GROUP = {"cpr_p": "cpr", "cpr_bc": "cpr", "cpr_tc": "cpr", "swing_h0": "swing_h"}
GROUP.update({"swing_h1": "swing_h", "swing_l0": "swing_l", "swing_l1": "swing_l"})


def _events_at(
    data: MinerData,
    st: dict[int, TfState],
    s: TfState,
    lv: DayLevels,
    di: int,
    i: int,
    atr: float,
    next_id: int,
) -> list[Event]:
    m = data.m
    b = s.last[-1]
    found = patterns(s.last, atr)
    levels = _levels(st, s, lv, m.mod[i + 1])
    tol = TOUCH_ATR * atr
    rnd = round(b.c / 100) * 100
    out: list[Event] = []
    # closes through a level: breakouts (one event per direction, all crossed levels)
    if b.body >= 0.4 * atr:
        crossed = sorted(
            {GROUP.get(k, k) for k, v in levels.items() if min(b.o, b.c) < v < max(b.o, b.c)}
        )
        if b.o < rnd < b.c or b.c < rnd < b.o:
            crossed.append("round100")
        if crossed:
            found.append(("break_up" if b.c > b.o else "break_dn", 1 if b.c > b.o else -1, [b]))
    ctx = _context(data, st, s, lv, di, b)
    for name, direction, ks in found:
        if name.startswith("break"):
            locs = tuple(
                sorted(
                    {
                        GROUP.get(k, k)
                        for k, v in levels.items()
                        if min(b.o, b.c) < v < max(b.o, b.c)
                    }
                    | ({"round100"} if min(b.o, b.c) < rnd < max(b.o, b.c) else set())
                )
            )
        elif direction > 0:
            low = min(k.lo for k in ks)
            locs = tuple(
                sorted(
                    {
                        GROUP.get(k, k)
                        for k, v in levels.items()
                        if low <= v + tol and b.c >= v - tol
                    }
                    | ({"round100"} if low <= rnd + tol and b.c >= rnd - tol else set())
                )
            )
        else:
            high = max(k.h for k in ks)
            locs = tuple(
                sorted(
                    {
                        GROUP.get(k, k)
                        for k, v in levels.items()
                        if high >= v - tol and b.c <= v + tol
                    }
                    | ({"round100"} if high >= rnd - tol and b.c <= rnd + tol else set())
                )
            )
        entry = m.o[i + 1]
        if direction > 0:
            stop = min(k.lo for k in ks) - STOP_BUFFER_ATR * atr
            risk = entry - stop
        else:
            stop = max(k.h for k in ks) + STOP_BUFFER_ATR * atr
            risk = stop - entry
        if risk < 5 or risk > 3 * atr:
            continue
        c2 = list(ctx)
        trend = st.get(60)
        if trend and trend.ema200.v is not None and trend.ema200.n >= 200:
            up = b.c > trend.ema200.v
            c2.append("with_trend" if up == (direction > 0) else "counter_trend")
        if s.macd_hist is not None:
            c2.append("macd_with" if (s.macd_hist > 0) == (direction > 0) else "macd_against")
        c2.append("vwap_with" if (b.c > lv.vwap) == (direction > 0) else "vwap_against")
        out.append(
            Event(
                next_id + len(out),
                s.tf,
                name,
                direction,
                di,
                i,
                i + 1,
                entry,
                stop,
                atr,
                locs,
                tuple(c2),
                data.dte[di],
            )
        )
    return out


def _context(
    data: MinerData, st: dict[int, TfState], s: TfState, lv: DayLevels, di: int, b: Candle
) -> list[str]:
    m = data.m
    out = []
    if s.adx is not None:
        out.append("adx_strong" if s.adx >= 25 else "adx_weak" if s.adx < 20 else "adx_mid")
    if s.rsi is not None:
        r = s.rsi
        out.append(
            "rsi_lt30"
            if r < 30
            else "rsi_30_50"
            if r < 50
            else "rsi_50_70"
            if r < 70
            else "rsi_gt70"
        )
    mod = m.mod[b.end + 1] if b.end + 1 < len(m) else m.mod[b.end]
    out.append("t_0930_1030" if mod < 630 else "t_1030_1230" if mod < 750 else "t_1230_1445")
    vr = s.vol_ratio()
    out.append(
        "vol_na"
        if vr is None
        else "vol_high"
        if vr >= 1.5
        else "vol_low"
        if vr < 0.8
        else "vol_norm"
    )
    v = data.vix_prev[di]
    out.append(
        "vix_na" if v is None else "vix_low" if v < 13 else "vix_mid" if v <= 18 else "vix_high"
    )
    pdc = lv.fixed.get("pdc")
    if pdc:
        g = (lv.open - pdc) / pdc
        out.append("gap_up" if g > 0.004 else "gap_dn" if g < -0.004 else "gap_flat")
    return out


def describe(e: Event, data: MinerData) -> dict[str, object]:
    return {
        "id": e.id,
        "day": data.days[e.day].isoformat(),
        "time": dt.time(data.m.mod[e.entry_idx] // 60, data.m.mod[e.entry_idx] % 60).isoformat(),
        "tf": e.tf,
        "pattern": e.pattern,
        "direction": "CE" if e.direction > 0 else "PE" if e.direction < 0 else "CE+PE",
        "entry": e.entry,
        "stop": round(e.stop, 2),
        "locations": list(e.locations),
        "context": list(e.context),
        "dte": e.dte,
    }
