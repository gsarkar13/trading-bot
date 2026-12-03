"""Rule families for the strategy lab. Each class is one well-known intraday idea; the
catalog (`catalog.py`) turns them into ~100 strategies by varying timeframe and settings.

Conventions: LONG_CE = bullish (buy a call), LONG_PE = bearish (buy a put). A rule
returns an `Entry` with its stop on the index; the base adds the target (rr x risk),
skips risk < 5 points or > 3 x ATR, and allows one trade per direction per day.
"""

from __future__ import annotations

import datetime as dt
from collections import deque
from dataclasses import dataclass

from app.core.timeutil import to_ist
from app.data.bars import Bar
from app.indicators.core import is_hammer, is_shooting_star
from app.research.lab.base import Dir, Entry, LabStrategy
from app.research.lab.ind import (
    ADX,
    EMA,
    MACD,
    PSAR,
    RSI,
    SMA,
    Bollinger,
    Donchian,
    HeikinAshi,
    Stochastic,
    Supertrend,
)

T1030, T1100, T1015, T1000 = dt.time(10, 30), dt.time(11, 0), dt.time(10, 15), dt.time(10, 0)


def _bull(b: Bar) -> bool:
    return b.close > b.open


def _bear(b: Bar) -> bool:
    return b.close < b.open


# ------------------------------------------------------------------ range breakouts
class OpeningRange(LabStrategy):
    """Break of the first `or_min` minutes' range; stop at the range's other side (or its
    middle with `half_stop`). Optional VWAP / ADX filters. Breakout only until 13:00."""

    family = "Opening range breakout"

    def setup(self) -> None:
        self.or_min = int(self.p.model_extra.get("or_min", 15))  # type: ignore[union-attr]
        self.half = bool(self.p.model_extra.get("half_stop", False))  # type: ignore[union-attr]
        self.vwap_f = bool(self.p.model_extra.get("vwap", False))  # type: ignore[union-attr]
        self.adx_min = float(self.p.model_extra.get("adx_min", 0))  # type: ignore[union-attr]
        self.adx = ADX(14)

    def on_tf_bar(self, b: Bar) -> Entry | None:
        self.adx.update(b)
        d = self.day
        assert d is not None
        if d.minutes < self.or_min or self.time(b) > dt.time(13, 0):
            return None
        lo, hi = d.ranges[self.or_min]
        mid = (lo + hi) / 2
        if self.adx_min and (self.adx.adx is None or self.adx.adx < self.adx_min):
            return None
        vw = d.vwap
        if b.close > hi and (not self.vwap_f or (vw is not None and b.close > vw)):
            return Entry("LONG_CE", mid if self.half else lo, {"or_high": hi, "or_low": lo})
        if b.close < lo and (not self.vwap_f or (vw is not None and b.close < vw)):
            return Entry("LONG_PE", mid if self.half else hi, {"or_high": hi, "or_low": lo})
        return None


class FirstCandleBreak(LabStrategy):
    """Break of the first 5- or 15-minute candle of the day; stop at its other end."""

    family = "First candle breakout"

    def setup(self) -> None:
        self.which = int(self.p.model_extra.get("first", 5))  # type: ignore[union-attr]

    def on_tf_bar(self, b: Bar) -> Entry | None:
        d = self.day
        assert d is not None
        fc = d.first5 if self.which == 5 else d.first15
        if fc is None or self.time(b) > dt.time(12, 0):
            return None
        if b.close > fc.high:
            return Entry("LONG_CE", fc.low)
        if b.close < fc.low:
            return Entry("LONG_PE", fc.high)
        return None


class PrevDayBreak(LabStrategy):
    """Close beyond yesterday's high/low (+ `buf` x ATR); stop k x ATR back."""

    family = "Previous-day high/low breakout"

    def setup(self) -> None:
        self.buf = float(self.p.model_extra.get("buf", 0.25))  # type: ignore[union-attr]
        self.k = float(self.p.model_extra.get("k", 1.5))  # type: ignore[union-attr]
        self.prev_close: float | None = None

    def on_tf_bar(self, b: Bar) -> Entry | None:
        pc, self.prev_close = self.prev_close, b.close
        pd = self.prior
        if pd is None or pc is None:
            return None
        up, dn = pd.high + self.buf * self.a, pd.low - self.buf * self.a
        if b.close > up >= pc:
            return Entry("LONG_CE", b.close - self.k * self.a, {"pdh": pd.high})
        if b.close < dn <= pc:
            return Entry("LONG_PE", b.close + self.k * self.a, {"pdl": pd.low})
        return None


class PrevDaySweep(LabStrategy):
    """Liquidity sweep: price pokes beyond yesterday's high/low, then closes back inside
    (a failed breakout) - trade the reversal; stop beyond the sweep's extreme."""

    family = "Liquidity sweep reversal (PDH/PDL)"

    def on_tf_bar(self, b: Bar) -> Entry | None:
        pd = self.prior
        if pd is None:
            return None
        if b.high > pd.high and b.close < pd.high and _bear(b):
            return Entry("LONG_PE", b.high + 0.1 * self.a, {"swept": "PDH"})
        if b.low < pd.low and b.close > pd.low and _bull(b):
            return Entry("LONG_CE", b.low - 0.1 * self.a, {"swept": "PDL"})
        return None


class NRBreakout(LabStrategy):
    """Yesterday was the narrowest range of the last `n` days (NR4 / NR7): trade the
    break of yesterday's range today; stop at the other side."""

    family = "NR4/NR7 day breakout"

    def setup(self) -> None:
        self.n = int(self.p.model_extra.get("n", 7))  # type: ignore[union-attr]
        self.ranges: list[float] = []
        self.seen_prior: object = None
        self.ok = False

    def on_tf_bar(self, b: Bar) -> Entry | None:
        pd = self.prior
        if pd is None:
            return None
        if pd.ts != self.seen_prior:
            self.seen_prior = pd.ts
            self.ranges.append(pd.high - pd.low)
            self.ranges = self.ranges[-self.n :]
            self.ok = len(self.ranges) == self.n and self.ranges[-1] == min(self.ranges)
        if not self.ok:
            return None
        if b.close > pd.high:
            return Entry(
                "LONG_CE", pd.low if pd.high - pd.low < 2 * self.a else b.close - 1.5 * self.a
            )
        if b.close < pd.low:
            return Entry(
                "LONG_PE", pd.high if pd.high - pd.low < 2 * self.a else b.close + 1.5 * self.a
            )
        return None


class InsideBar(LabStrategy):
    """Inside bar (within the previous candle's range): trade the break of the mother
    candle in the direction of the 20-EMA; stop at the mother's other side."""

    family = "Inside bar breakout"

    def setup(self) -> None:
        self.ema = EMA(20, 1)
        self.mother: Bar | None = None
        self.inside = False
        self.last: Bar | None = None

    def on_tf_bar(self, b: Bar) -> Entry | None:
        e = self.ema.update(b.close)
        out = None
        if self.inside and self.mother is not None:
            m = self.mother
            if b.close > m.high and b.close > e:
                out = Entry("LONG_CE", m.low)
            elif b.close < m.low and b.close < e:
                out = Entry("LONG_PE", m.high)
            if b.close > m.high or b.close < m.low:
                self.inside = False
        if self.last is not None and b.high <= self.last.high and b.low >= self.last.low:
            self.mother, self.inside = self.last, True
        self.last = b
        return out


class Donch(LabStrategy):
    """Donchian channel breakout: close beyond the last `n` candles' high/low."""

    family = "Donchian channel breakout"

    def setup(self) -> None:
        self.dc = Donchian(int(self.p.model_extra.get("n", 20)))  # type: ignore[union-attr]

    def on_tf_bar(self, b: Bar) -> Entry | None:
        hi, lo = self.dc.high, self.dc.low
        self.dc.update(b)
        if hi is None or lo is None:
            return None
        if b.close > hi:
            return Entry("LONG_CE", b.close - 1.5 * self.a)
        if b.close < lo:
            return Entry("LONG_PE", b.close + 1.5 * self.a)
        return None


class Pivots(LabStrategy):
    """Classic floor pivots from yesterday. mode 'cpr': close beyond the CPR (TC/BC) on a
    narrow-CPR day; 'r1s1': break of R1 / S1; 'bounce': rejection at S1 / R1."""

    family = "Pivot / CPR"

    def setup(self) -> None:
        self.mode = str(self.p.model_extra.get("mode", "cpr"))  # type: ignore[union-attr]
        self.prev_close: float | None = None

    def on_tf_bar(self, b: Bar) -> Entry | None:
        pc, self.prev_close = self.prev_close, b.close
        pd = self.prior
        if pd is None or pc is None:
            return None
        p = (pd.high + pd.low + pd.close) / 3
        bc = (pd.high + pd.low) / 2
        tc = 2 * p - bc
        top, bot = max(tc, bc), min(tc, bc)
        r1, s1 = 2 * p - pd.low, 2 * p - pd.high
        if self.mode == "cpr":
            if (top - bot) / p > 0.0025:  # only narrow-CPR (trending-day) setups
                return None
            if b.close > top >= pc:
                return Entry("LONG_CE", bot - 0.25 * self.a, {"tc": round(top, 2)})
            if b.close < bot <= pc:
                return Entry("LONG_PE", top + 0.25 * self.a, {"bc": round(bot, 2)})
        elif self.mode == "r1s1":
            if b.close > r1 >= pc:
                return Entry("LONG_CE", p, {"r1": round(r1, 2)})
            if b.close < s1 <= pc:
                return Entry("LONG_PE", p, {"s1": round(s1, 2)})
        else:  # bounce
            if b.low <= s1 < b.close and _bull(b):
                return Entry("LONG_CE", b.low - 0.25 * self.a, {"s1": round(s1, 2)})
            if b.high >= r1 > b.close and _bear(b):
                return Entry("LONG_PE", b.high + 0.25 * self.a, {"r1": round(r1, 2)})
        return None


class Camarilla(LabStrategy):
    """Camarilla levels from yesterday: 'reversal' fades H3/L3, 'breakout' trades H4/L4."""

    family = "Camarilla pivots"

    def setup(self) -> None:
        self.mode = str(self.p.model_extra.get("mode", "reversal"))  # type: ignore[union-attr]

    def on_tf_bar(self, b: Bar) -> Entry | None:
        pd = self.prior
        if pd is None:
            return None
        rng = pd.high - pd.low
        h3, l3 = pd.close + rng * 1.1 / 4, pd.close - rng * 1.1 / 4
        h4, l4 = pd.close + rng * 1.1 / 2, pd.close - rng * 1.1 / 2
        if self.mode == "reversal":
            if b.high >= h3 > b.close and _bear(b):
                return Entry("LONG_PE", h4)
            if b.low <= l3 < b.close and _bull(b):
                return Entry("LONG_CE", l4)
        else:
            if b.close > h4 and b.open <= h4:
                return Entry("LONG_CE", h3)
            if b.close < l4 and b.open >= l4:
                return Entry("LONG_PE", l3)
        return None


# ------------------------------------------------------------------ gaps
class Gap(LabStrategy):
    """mode 'go': gap > `min_gap`% and the first 15-minute candle breaks in the gap's
    direction. mode 'fill': gap of `min_gap`-1%, first 15-minute candle reverses: trade
    toward yesterday's close (target = the close, or rr x risk if nearer)."""

    family = "Gap strategies"

    def setup(self) -> None:
        self.mode = str(self.p.model_extra.get("mode", "go"))  # type: ignore[union-attr]
        self.min_gap = float(self.p.model_extra.get("min_gap", 0.3))  # type: ignore[union-attr]

    def on_tf_bar(self, b: Bar) -> Entry | None:
        d, pd = self.day, self.prior
        if d is None or pd is None or d.first15 is None or self.time(b) > T1100:
            return None
        gap = (d.open - pd.close) / pd.close * 100
        f = d.first15
        if self.mode == "go" and abs(gap) >= self.min_gap:
            if gap > 0 and b.close > f.high:
                return Entry("LONG_CE", f.low, {"gap_pct": round(gap, 2)})
            if gap < 0 and b.close < f.low:
                return Entry("LONG_PE", f.high, {"gap_pct": round(gap, 2)})
        if self.mode == "fill" and self.min_gap <= abs(gap) <= 1.0:
            if gap > 0 and _bear(f) and b.close < f.low:
                return Entry("LONG_PE", f.high, {"gap_pct": round(gap, 2)})
            if gap < 0 and _bull(f) and b.close > f.high:
                return Entry("LONG_CE", f.low, {"gap_pct": round(gap, 2)})
        return None


class OpeningDrive(LabStrategy):
    """Strong one-way first 30 minutes (> `pct`%): buy the first pullback that resumes."""

    family = "Opening drive pullback"

    def setup(self) -> None:
        self.pct = float(self.p.model_extra.get("pct", 0.4))  # type: ignore[union-attr]
        self.pulled = False

    def on_tf_bar(self, b: Bar) -> Entry | None:
        d = self.day
        assert d is not None
        if d.minutes < 30 or self.time(b) > dt.time(12, 30):
            self.pulled = False if d.minutes < 30 else self.pulled
            return None
        lo, hi = d.ranges[30]
        move = (hi - lo) / d.open * 100
        if move < self.pct:
            return None
        up = d.ranges[30][1] - d.open > d.open - d.ranges[30][0]
        p1 = self.prev()
        if p1 is None:
            return None
        if up:
            if _bear(p1):
                self.pulled = True
            if self.pulled and _bull(b) and b.close > p1.high:
                return Entry("LONG_CE", min(b.low, p1.low))
        else:
            if _bull(p1):
                self.pulled = True
            if self.pulled and _bear(b) and b.close < p1.low:
                return Entry("LONG_PE", max(b.high, p1.high))
        return None


# ------------------------------------------------------------------ trend following
class MACross(LabStrategy):
    """Fast EMA crosses the slow EMA; optional VWAP filter; stop k x ATR."""

    family = "Moving-average crossover"

    def setup(self) -> None:
        x = self.p.model_extra or {}
        self.f, self.s = EMA(int(x.get("fast", 9)), 1), EMA(int(x.get("slow", 21)), 1)
        self.slow_n = int(x.get("slow", 21))
        self.vwap_f = bool(x.get("vwap", False))
        self.n = 0
        self.prev_diff: float | None = None

    def on_tf_bar(self, b: Bar) -> Entry | None:
        diff = self.f.update(b.close) - self.s.update(b.close)
        self.n += 1
        pd, self.prev_diff = self.prev_diff, diff
        if pd is None or self.n < self.slow_n * 2:
            return None
        vw = self.day.vwap if self.day else None
        if pd <= 0 < diff and (not self.vwap_f or (vw is not None and b.close > vw)):
            return Entry("LONG_CE", b.close - 1.5 * self.a)
        if pd >= 0 > diff and (not self.vwap_f or (vw is not None and b.close < vw)):
            return Entry("LONG_PE", b.close + 1.5 * self.a)
        return None


class SupertrendFlip(LabStrategy):
    """Supertrend changes direction; optional EMA200 filter; stop at the Supertrend line."""

    family = "Supertrend"

    def setup(self) -> None:
        x = self.p.model_extra or {}
        self.st = Supertrend(int(x.get("n", 10)), float(x.get("mult", 3)))
        self.trend = EMA(200, 1) if x.get("ema200") else None
        self.k = 0
        self.prev_up: bool | None = None

    def on_tf_bar(self, b: Bar) -> Entry | None:
        v = self.st.update(b)
        t = self.trend.update(b.close) if self.trend else None
        self.k += 1
        pu, self.prev_up = self.prev_up, self.st.up
        if v is None or pu is None or pu == self.st.up or (self.trend and self.k < 200):
            return None
        if self.st.up and (t is None or b.close > t):
            return Entry("LONG_CE", v)
        if not self.st.up and (t is None or b.close < t):
            return Entry("LONG_PE", v)
        return None


class MACDCross(LabStrategy):
    """MACD crosses its signal line; with `zero` only on the trend side of zero."""

    family = "MACD"

    def setup(self) -> None:
        self.m = MACD()
        self.zero = bool((self.p.model_extra or {}).get("zero", False))
        self.last_v: float | None = None

    def on_tf_bar(self, b: Bar) -> Entry | None:
        r = self.m.update(b.close)
        if r is None:
            return None
        line, sig = r
        h, ph = line - sig, self.last_v
        self.last_v = h
        if ph is None:
            return None
        if ph <= 0 < h and (not self.zero or line > 0):
            return Entry("LONG_CE", b.close - 1.5 * self.a)
        if ph >= 0 > h and (not self.zero or line < 0):
            return Entry("LONG_PE", b.close + 1.5 * self.a)
        return None


class ADXPullback(LabStrategy):
    """Strong trend (ADX > 25): price pulls back to the 20-EMA and closes back in the
    trend direction; stop beyond the pullback candle."""

    family = "ADX trend pullback"

    def setup(self) -> None:
        self.adx, self.ema = ADX(14), EMA(20, 1)

    def on_tf_bar(self, b: Bar) -> Entry | None:
        e = self.ema.update(b.close)
        adx = self.adx.update(b)
        if adx is None or adx < 25 or self.adx.pdi is None or self.adx.mdi is None:
            return None
        if self.adx.pdi > self.adx.mdi and b.low <= e < b.close and _bull(b):
            return Entry("LONG_CE", b.low - 0.25 * self.a)
        if self.adx.mdi > self.adx.pdi and b.high >= e > b.close and _bear(b):
            return Entry("LONG_PE", b.high + 0.25 * self.a)
        return None


class PSARFlip(LabStrategy):
    """Parabolic SAR flips, in the direction of the 50-EMA; stop at the SAR."""

    family = "Parabolic SAR"

    def setup(self) -> None:
        self.ps, self.ema = PSAR(), EMA(50, 1)
        self.prev_up: bool | None = None
        self.k = 0

    def on_tf_bar(self, b: Bar) -> Entry | None:
        e = self.ema.update(b.close)
        sar = self.ps.update(b)
        self.k += 1
        pu, self.prev_up = self.prev_up, self.ps.up
        if sar is None or pu is None or pu == self.ps.up or self.k < 50:
            return None
        # right after a flip the SAR is the old trend's extreme, often far away: use it
        # or 1.5 ATR, whichever is tighter
        if self.ps.up and b.close > e:
            return Entry("LONG_CE", max(sar, b.close - 1.5 * self.a))
        if not self.ps.up and b.close < e:
            return Entry("LONG_PE", min(sar, b.close + 1.5 * self.a))
        return None


class HeikinAshiFlip(LabStrategy):
    """Heikin-Ashi turns colour after `n` candles of the other colour, with the 20-EMA."""

    family = "Heikin-Ashi trend"

    def setup(self) -> None:
        self.ha, self.ema = HeikinAshi(), EMA(20, 1)
        self.run = 0
        self.prev_bull: bool | None = None

    def on_tf_bar(self, b: Bar) -> Entry | None:
        e = self.ema.update(b.close)
        self.ha.update(b)
        pb, cur = self.prev_bull, self.ha.bull
        out = None
        if pb is not None and cur != pb and self.run >= 3:
            if cur and b.close > e:
                out = Entry("LONG_CE", b.close - 1.5 * self.a)
            elif not cur and b.close < e:
                out = Entry("LONG_PE", b.close + 1.5 * self.a)
        self.run = self.run + 1 if cur == pb else 1
        self.prev_bull = cur
        return out


class ThreeCandle(LabStrategy):
    """Three consecutive strong candles in one direction, each closing beyond the last."""

    family = "Three-candle momentum"

    def on_tf_bar(self, b: Bar) -> Entry | None:
        p1, p2 = self.prev(1), self.prev(2)
        if p1 is None or p2 is None:
            return None
        bars = (p2, p1, b)
        if (
            all(_bull(x) for x in bars)
            and p2.close < p1.close < b.close
            and b.close - p2.open > self.a
        ):
            return Entry("LONG_CE", p2.low)
        if (
            all(_bear(x) for x in bars)
            and p2.close > p1.close > b.close
            and p2.open - b.close > self.a
        ):
            return Entry("LONG_PE", p2.high)
        return None


# ------------------------------------------------------------------ VWAP
class VWAPStrat(LabStrategy):
    """mode 'cross': close crosses VWAP in the 20-EMA's direction. mode 'pullback': in a
    trend (price and EMA20 on one side of VWAP), a dip to VWAP that closes back."""

    family = "VWAP"

    def setup(self) -> None:
        self.mode = str((self.p.model_extra or {}).get("mode", "cross"))
        self.ema = EMA(20, 1)
        self.prev_close: float | None = None

    def on_tf_bar(self, b: Bar) -> Entry | None:
        e = self.ema.update(b.close)
        pc, self.prev_close = self.prev_close, b.close
        vw = self.day.vwap if self.day else None
        if vw is None or pc is None or self.time(b) < T1000:
            return None
        if self.mode == "cross":
            if pc <= vw < b.close and b.close > e:
                return Entry("LONG_CE", b.close - 1.5 * self.a)
            if pc >= vw > b.close and b.close < e:
                return Entry("LONG_PE", b.close + 1.5 * self.a)
        else:
            if e > vw and b.low <= vw < b.close and _bull(b):
                return Entry("LONG_CE", b.low - 0.25 * self.a)
            if e < vw and b.high >= vw > b.close and _bear(b):
                return Entry("LONG_PE", b.high + 0.25 * self.a)
        return None


# ------------------------------------------------------------------ oscillators
class RSIStrat(LabStrategy):
    """mode 'reversal': RSI(14) leaves 30/70. 'momentum': RSI crosses 50 with the 50-EMA.
    'rsi2': RSI(2) < 10 / > 90 against a 200-EMA trend (buy the dip in an uptrend)."""

    family = "RSI"

    def setup(self) -> None:
        self.mode = str((self.p.model_extra or {}).get("mode", "reversal"))
        self.r = RSI(2 if self.mode == "rsi2" else 14)
        self.ema = EMA(200 if self.mode == "rsi2" else 50, 1)
        self.last_v: float | None = None
        self.k = 0

    def on_tf_bar(self, b: Bar) -> Entry | None:
        e = self.ema.update(b.close)
        r = self.r.update(b.close)
        self.k += 1
        pr, self.last_v = self.last_v, r
        if r is None or pr is None:
            return None
        if self.mode == "reversal":
            if pr < 30 <= r:
                return Entry("LONG_CE", b.close - 1.5 * self.a)
            if pr > 70 >= r:
                return Entry("LONG_PE", b.close + 1.5 * self.a)
        elif self.mode == "momentum":
            if pr < 50 <= r and b.close > e:
                return Entry("LONG_CE", b.close - 1.5 * self.a)
            if pr > 50 >= r and b.close < e:
                return Entry("LONG_PE", b.close + 1.5 * self.a)
        else:
            if self.k < 200:
                return None
            if r < 10 and b.close > e:
                return Entry("LONG_CE", b.close - 1.5 * self.a)
            if r > 90 and b.close < e:
                return Entry("LONG_PE", b.close + 1.5 * self.a)
        return None


class StochStrat(LabStrategy):
    """%K crosses %D out of oversold (<20) / overbought (>80), with the 50-EMA."""

    family = "Stochastic"

    def setup(self) -> None:
        self.s, self.ema = Stochastic(14, 3), EMA(50, 1)
        self.last_v: tuple[float, float] | None = None

    def on_tf_bar(self, b: Bar) -> Entry | None:
        e = self.ema.update(b.close)
        self.s.update(b)
        k, d = self.s.k, self.s.d
        p, self.last_v = self.last_v, (None if k is None or d is None else (k, d))
        if k is None or d is None or p is None:
            return None
        if p[0] <= p[1] and k > d and p[0] < 20 and b.close > e:
            return Entry("LONG_CE", b.close - 1.5 * self.a)
        if p[0] >= p[1] and k < d and p[0] > 80 and b.close < e:
            return Entry("LONG_PE", b.close + 1.5 * self.a)
        return None


class BollStrat(LabStrategy):
    """mode 'squeeze': band width at its lowest of the last 50 candles, then a close
    outside the band. mode 'revert': close back inside after closing outside."""

    family = "Bollinger bands"

    def setup(self) -> None:
        self.mode = str((self.p.model_extra or {}).get("mode", "squeeze"))
        self.bb = Bollinger(20, 2)
        self.widths: list[float] = []
        self.prev_out: str | None = None

    def on_tf_bar(self, b: Bar) -> Entry | None:
        if not self.bb.update(b.close):
            return None
        up, lo, mid, w = self.bb.upper, self.bb.lower, self.bb.mid, self.bb.width
        assert up is not None and lo is not None and mid is not None and w is not None
        self.widths = [*self.widths, w][-50:]
        out = None
        if self.mode == "squeeze":
            squeezed = len(self.widths) == 50 and min(self.widths[-6:-1]) <= min(self.widths[:-5])
            if squeezed and b.close > up:
                out = Entry("LONG_CE", mid)
            elif squeezed and b.close < lo:
                out = Entry("LONG_PE", mid)
        else:
            if self.prev_out == "below" and b.close > lo:
                out = Entry("LONG_CE", b.low - 0.5 * self.a)
            elif self.prev_out == "above" and b.close < up:
                out = Entry("LONG_PE", b.high + 0.5 * self.a)
        self.prev_out = "above" if b.close > up else "below" if b.close < lo else None
        return out


class Keltner(LabStrategy):
    """Close outside the Keltner channel (EMA20 +- 2 x ATR); stop at the middle line."""

    family = "Keltner channel breakout"

    def setup(self) -> None:
        self.ema = EMA(20, 1)
        self.k = 0

    def on_tf_bar(self, b: Bar) -> Entry | None:
        e = self.ema.update(b.close)
        self.k += 1
        if self.k < 20:
            return None
        if b.close > e + 2 * self.a:
            return Entry("LONG_CE", e)
        if b.close < e - 2 * self.a:
            return Entry("LONG_PE", e)
        return None


# ------------------------------------------------------------------ candle patterns
class Engulfing(LabStrategy):
    """Bullish / bearish engulfing candle touching the 20-EMA (or VWAP with `at`=vwap),
    in the direction of the 50-EMA; stop beyond the pattern."""

    family = "Engulfing at support/resistance"

    def setup(self) -> None:
        self.at = str((self.p.model_extra or {}).get("at", "ema"))
        self.e20, self.e50 = EMA(20, 1), EMA(50, 1)
        self.last: Bar | None = None

    def on_tf_bar(self, b: Bar) -> Entry | None:
        e20, e50 = self.e20.update(b.close), self.e50.update(b.close)
        p, self.last = self.last, b
        lvl = (self.day.vwap if self.day else None) if self.at == "vwap" else e20
        if p is None or lvl is None:
            return None
        if (
            _bear(p)
            and _bull(b)
            and b.close > p.open
            and b.open <= p.close  # opens at/below the prior close (usually equal)
            and b.low <= lvl
            and b.close > e50
        ):
            return Entry("LONG_CE", min(b.low, p.low) - 0.1 * self.a)
        if (
            _bull(p)
            and _bear(b)
            and b.close < p.open
            and b.open >= p.close
            and b.high >= lvl
            and b.close < e50
        ):
            return Entry("LONG_PE", max(b.high, p.high) + 0.1 * self.a)
        return None


class PinBar(LabStrategy):
    """Hammer / shooting star at VWAP or the 20-EMA, in the 50-EMA's direction."""

    family = "Hammer / shooting star"

    def setup(self) -> None:
        self.at = str((self.p.model_extra or {}).get("at", "vwap"))
        self.e20, self.e50 = EMA(20, 1), EMA(50, 1)

    def on_tf_bar(self, b: Bar) -> Entry | None:
        e20, e50 = self.e20.update(b.close), self.e50.update(b.close)
        lvl = (self.day.vwap if self.day else None) if self.at == "vwap" else e20
        if lvl is None or self.a <= 0:
            return None
        kw = {"min_range_atr": 0.8, "wick_to_body_min": 2.0, "opposite_wick_max": 0.25}
        if b.close > e50 and b.low <= lvl < b.close and is_hammer(b, self.a, **kw):
            return Entry("LONG_CE", b.low - 0.1 * self.a)
        if b.close < e50 and b.high >= lvl > b.close and is_shooting_star(b, self.a, **kw):
            return Entry("LONG_PE", b.high + 0.1 * self.a)
        return None


class SMAPullback(LabStrategy):
    """Price above the 50-SMA (uptrend): close back above the 20-SMA after dipping below
    it; mirror for downtrends. A classic 'buy the dip in a trend'."""

    family = "Moving-average pullback"

    def setup(self) -> None:
        self.s20, self.s50 = SMA(20), SMA(50)
        self.last_v: tuple[float, float] | None = None

    def on_tf_bar(self, b: Bar) -> Entry | None:
        s20, s50 = self.s20.update(b.close), self.s50.update(b.close)
        p, self.last_v = self.last_v, (None if s20 is None else (b.close, s20))
        if s20 is None or s50 is None or p is None:
            return None
        if s20 > s50 and p[0] < p[1] and b.close > s20:
            return Entry("LONG_CE", b.close - 1.5 * self.a)
        if s20 < s50 and p[0] > p[1] and b.close < s20:
            return Entry("LONG_PE", b.close + 1.5 * self.a)
        return None


# ------------------------------------------------------------------ EMA200 reversal
def _body(b: Bar) -> float:
    return abs(b.close - b.open)


def bullish_reversal(c: list[Bar], atr: float, min_range_atr: float) -> tuple[str, int] | None:
    """The bullish reversal pattern ending at the last candle of `c`, if any, and how
    many candles it spans. Checked in order: hammer, engulfing, morning star, piercing."""
    b = c[-1]
    p = c[-2] if len(c) >= 2 else None
    q = c[-3] if len(c) >= 3 else None
    kw = {"min_range_atr": min_range_atr, "wick_to_body_min": 2.0, "opposite_wick_max": 0.25}
    if is_hammer(b, atr, **kw):
        return "hammer", 1
    if p is not None and _bear(p) and _bull(b):
        if b.close > p.open and b.open <= p.close:
            return "bullish engulfing", 2
        mid = (p.open + p.close) / 2
        if b.open <= p.close and mid < b.close <= p.open and _body(p) >= 0.3 * atr:
            return "piercing line", 2
    if (
        q is not None
        and p is not None
        and _bear(q)
        and _bull(b)
        and _body(q) >= 0.3 * atr
        and _body(p) <= 0.35 * _body(q)
        and b.close > (q.open + q.close) / 2
    ):
        return "morning star", 3
    return None


def bearish_reversal(c: list[Bar], atr: float, min_range_atr: float) -> tuple[str, int] | None:
    """Mirror of `bullish_reversal`: shooting star, engulfing, evening star, dark cloud."""
    b = c[-1]
    p = c[-2] if len(c) >= 2 else None
    q = c[-3] if len(c) >= 3 else None
    kw = {"min_range_atr": min_range_atr, "wick_to_body_min": 2.0, "opposite_wick_max": 0.25}
    if is_shooting_star(b, atr, **kw):
        return "shooting star", 1
    if p is not None and _bull(p) and _bear(b):
        if b.close < p.open and b.open >= p.close:
            return "bearish engulfing", 2
        mid = (p.open + p.close) / 2
        if b.open >= p.close and p.open <= b.close < mid and _body(p) >= 0.3 * atr:
            return "dark cloud cover", 2
    if (
        q is not None
        and p is not None
        and _bull(q)
        and _bear(b)
        and _body(q) >= 0.3 * atr
        and _body(p) <= 0.35 * _body(q)
        and b.close < (q.open + q.close) / 2
    ):
        return "evening star", 3
    return None


class Ema200Reversal(LabStrategy):
    """Trader's rule (2026-12-03). On this timeframe's candles: price comes down to the
    200 EMA from above, a pattern candle touches it (low within `touch_tol_atr` x ATR of
    the EMA) and a bullish reversal pattern closes back above it -> CE; mirror -> PE.
    The signal candle's futures volume must be higher than each of the previous
    `vol_lookback` candles' (or than their average, `vol_rule`=above_average).
    Stop just beyond the pattern; target rr x risk."""

    family = "EMA200 reversal candle"

    def setup(self) -> None:
        x = self.p.model_extra or {}
        self.period = int(x.get("ema_period", 200))
        self.ema = EMA(self.period, 1)
        self.tol_k = float(x.get("touch_tol_atr", 0.25))
        self.vol_n = int(x.get("vol_lookback", 3))
        self.vol_rule = str(x.get("vol_rule", "above_each"))
        self.min_range = float(x.get("min_range_atr", 0.5))
        self.hist: deque[tuple[Bar, float]] = deque(maxlen=max(4, self.vol_n + 1))
        self.last_info: dict[str, object] = {}

    def _volume_ok(self, b: Bar, before: list[Bar]) -> bool:
        if b.volume <= 0 or len(before) < self.vol_n or any(x.volume <= 0 for x in before):
            return False  # no futures volume: cannot confirm
        if self.vol_rule == "above_average":
            return b.volume > sum(x.volume for x in before) / len(before)
        return all(b.volume > x.volume for x in before)

    def on_tf_bar(self, b: Bar) -> Entry | None:
        return self.detect(b)

    def detect(self, b: Bar) -> Entry | None:
        """The setup on a completed candle of this timeframe (or None)."""
        e = self.ema.update(b.close)
        prev = list(self.hist)
        self.hist.append((b, e))
        self.last_info = {"ema": round(e, 2)}
        if self.ema.count <= self.period or self.a <= 0 or len(prev) < 4:
            return None
        if self.day is None or to_ist(b.ts).date() != self.day.date:
            return None  # yesterday's last (partial) 30m candle, completed this morning
        tol = self.tol_k * self.a
        candles = [x for x, _ in prev[-2:]] + [b]
        before = [x for x, _ in prev[-self.vol_n :]]
        vol_ok = self._volume_ok(b, before)
        self.last_info.update(volume=b.volume, volume_ok=vol_ok)
        directions: tuple[Dir, ...] = ("LONG_CE", "LONG_PE")
        for direction in directions:
            bull = direction == "LONG_CE"
            hit = (bullish_reversal if bull else bearish_reversal)(candles, self.a, self.min_range)
            if hit is None:
                continue
            name, n = hit
            pat = candles[-n:]
            # the candle before the pattern closed on the far side of the EMA:
            # price came DOWN to it (bullish) or UP to it (bearish)
            c0, e0 = prev[-n]
            if bull:
                touched = min(x.low for x in pat) <= e + tol and b.close > e and c0.close > e0
                stop = min(x.low for x in pat) - 0.1 * self.a
            else:
                touched = max(x.high for x in pat) >= e - tol and b.close < e and c0.close < e0
                stop = max(x.high for x in pat) + 0.1 * self.a
            self.last_info.update(pattern=name, touched=touched)
            if not touched or not vol_ok:
                continue
            vols = [x.volume for x in before]
            return Entry(
                direction,
                stop,
                {
                    "pattern": name,
                    "ema200": round(e, 2),
                    "volume": b.volume,
                    "prev_volumes": vols,
                    "pattern_low": round(min(x.low for x in pat), 2),
                    "pattern_high": round(max(x.high for x in pat), 2),
                },
            )
        return None


@dataclass
class _Pending:
    """A confirmed 15m/30m setup waiting for its 1-minute entry."""

    entry: Entry  # the setup as the immediate-entry rule would have taken it
    extreme: float  # the pattern's low (CE) / high (PE): broken = setup cancelled
    setup_close: float
    target: float  # the original target: setup close + rr x the original risk
    pull_level: float  # the pullback must reach this before an entry counts
    expires: dt.datetime  # end of the next candle of the setup's timeframe
    pulled: bool = False


class PullbackEntry(LabStrategy):
    """Mixin for the reversal rules (`detect`): the setup only gives the direction."""

    pull_pct: float
    pending: _Pending | None

    def setup(self) -> None:
        super().setup()
        x = self.p.model_extra or {}
        self.pull_pct = float(x.get("pullback_pct", 0.3))
        self.pending = None

    def on_tf_bar(self, b: Bar) -> Entry | None:
        e = self.detect(b)
        if e is not None and e.direction not in self.taken:
            bull = e.direction == "LONG_CE"
            ext = float(e.note["pattern_low" if bull else "pattern_high"])
            risk = abs(b.close - e.stop)
            self.pending = _Pending(
                e,
                ext,
                b.close,
                b.close + self.rr * risk if bull else b.close - self.rr * risk,
                b.close - self.pull_pct * (b.close - ext),
                b.ts + dt.timedelta(minutes=2 * self.tf),
            )
        return None  # never enter on the setup candle itself

    def on_1m(self, b: Bar) -> Entry | None:
        pd = self.pending
        if pd is None:
            return None
        if b.ts >= pd.expires or self.day is None or to_ist(b.ts).date() != self.day.date:
            self.pending = None
            return None
        bull = pd.entry.direction == "LONG_CE"
        broken = b.low <= pd.extreme if bull else b.high >= pd.extreme
        ran = b.high >= pd.target if bull else b.low <= pd.target
        if broken or ran:
            self.pending = None
            return None
        if (b.low <= pd.pull_level) if bull else (b.high >= pd.pull_level):
            pd.pulled = True
        inside = b.close < pd.setup_close if bull else b.close > pd.setup_close
        turned = b.close > b.open if bull else b.close < b.open
        if not (pd.pulled and inside and turned):
            return None
        self.pending = None
        return Entry(
            pd.entry.direction,
            pd.entry.stop,
            {
                **pd.entry.note,
                "entry": "1m pullback",
                "setup_close": round(pd.setup_close, 2),
                "pullback_to": round(pd.pull_level, 2),
            },
            target=pd.target,
        )


class Ema200ReversalPullback(PullbackEntry, Ema200Reversal):
    """Trader's refinement (2026-12-03) of `Ema200Reversal`: the 15m/30m setup only
    gives the direction. Do not enter at its close; wait for price to pull back at least
    `pullback_pct` of the way from the setup's close toward the pattern's extreme, then
    enter on the first 1-minute candle that closes in the trade's direction while still
    inside the setup candle's range (below its close for a CE). Same stop as the setup
    (beyond the pattern), so the risk is smaller; target = the ORIGINAL target (setup
    close + rr x the original risk), so a win pays more R. The setup is cancelled if the
    pattern's extreme breaks, if price reaches the target first, or when the next candle
    of the setup's timeframe ends without an entry."""

    family = "EMA200 reversal, 1-minute pullback entry"


class PrevDayReversal(Ema200Reversal):
    """Reversal at yesterday's high / low (trader's request, 2026-12-03). On this
    timeframe's candles, a bullish reversal pattern (hammer, engulfing, morning star,
    piercing) whose low reaches yesterday's low (within `touch_tol_atr` x ATR, or pokes
    below it) and that closes back ABOVE it -> CE; the mirror at yesterday's high -> PE.
    Price must come from inside yesterday's range (today opened above the PDL for a CE,
    below the PDH for a PE), so a gap day reclaiming the level is not a "reversal".
    The pattern's candles are all from today. The setup candle's futures volume must beat
    the previous candles' (`vol_rule`, default the average of 3). Stop beyond the
    pattern; target rr x risk."""

    family = "PDH/PDL reversal candle"

    def detect(self, b: Bar) -> Entry | None:
        prev = list(self.hist)
        self.hist.append((b, 0.0))
        pdy, day = self.prior, self.day
        if pdy is None or day is None or self.a <= 0 or len(prev) < 4:
            return None
        today = day.date
        if to_ist(b.ts).date() != today:
            return None
        tol = self.tol_k * self.a
        candles = [x for x, _ in prev[-2:] if to_ist(x.ts).date() == today] + [b]
        before = [x for x, _ in prev[-self.vol_n :]]
        vol_ok = self._volume_ok(b, before)
        self.last_info = {"pdh": pdy.high, "pdl": pdy.low, "volume": b.volume, "volume_ok": vol_ok}
        directions: tuple[Dir, ...] = ("LONG_CE", "LONG_PE")
        for direction in directions:
            bull = direction == "LONG_CE"
            hit = (bullish_reversal if bull else bearish_reversal)(candles, self.a, self.min_range)
            if hit is None:
                continue
            name, n = hit
            pat = candles[-n:]
            lo, hi = min(x.low for x in pat), max(x.high for x in pat)
            if bull:
                level, label = pdy.low, "PDL"
                touched = lo <= level + tol and b.close > level and day.open > level
                stop = lo - 0.1 * self.a
            else:
                level, label = pdy.high, "PDH"
                touched = hi >= level - tol and b.close < level and day.open < level
                stop = hi + 0.1 * self.a
            self.last_info.update(pattern=name, touched=touched)
            if not touched or not vol_ok:
                continue
            return Entry(
                direction,
                stop,
                {
                    "pattern": name,
                    "level": label,
                    "level_price": round(level, 2),
                    "poked_through": (lo < level) if bull else (hi > level),
                    "volume": b.volume,
                    "prev_volumes": [x.volume for x in before],
                    "pattern_low": round(lo, 2),
                    "pattern_high": round(hi, 2),
                },
            )
        return None


class PrevDayReversalPullback(PullbackEntry, PrevDayReversal):
    """`PrevDayReversal` entered on a 1-minute pullback into the setup candle, exactly as
    `Ema200ReversalPullback`: same stop, original target, same cancel rules."""

    family = "PDH/PDL reversal, 1-minute pullback entry"
