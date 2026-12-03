"""Incremental indicators for the strategy lab (one update per closed candle, O(1) or
O(window) each), so ~100 strategies over a year of 1-minute data stay fast.

EMA and ATR are the platform's own (`app.indicators.core`); the rest follow the usual
textbook definitions (Wilder smoothing for RSI/ADX, population std-dev for Bollinger).
"""

from __future__ import annotations

import math
from collections import deque

from app.data.bars import Bar
from app.indicators.core import ATR, EMA

__all__ = [
    "ADX",
    "ATR",
    "EMA",
    "MACD",
    "PSAR",
    "RSI",
    "SMA",
    "Bollinger",
    "Donchian",
    "HeikinAshi",
    "Stochastic",
    "Supertrend",
]


class SMA:
    def __init__(self, n: int) -> None:
        self.n, self.w, self.s = n, deque[float](), 0.0
        self.value: float | None = None

    def update(self, x: float) -> float | None:
        self.w.append(x)
        self.s += x
        if len(self.w) > self.n:
            self.s -= self.w.popleft()
        self.value = self.s / self.n if len(self.w) == self.n else None
        return self.value


class RSI:
    """Wilder RSI, seeded with the simple mean of the first n changes."""

    def __init__(self, n: int = 14) -> None:
        self.n = n
        self.prev: float | None = None
        self.au = self.ad = 0.0
        self.k = 0
        self.value: float | None = None

    def update(self, x: float) -> float | None:
        if self.prev is None:
            self.prev = x
            return None
        ch, self.prev = x - self.prev, x
        up, dn = max(ch, 0.0), max(-ch, 0.0)
        self.k += 1
        if self.k <= self.n:
            self.au += up / self.n
            self.ad += dn / self.n
            if self.k < self.n:
                return None
        else:
            self.au += (up - self.au) / self.n
            self.ad += (dn - self.ad) / self.n
        self.value = 100.0 if self.ad == 0 else 100 - 100 / (1 + self.au / self.ad)
        return self.value


class MACD:
    def __init__(self, fast: int = 12, slow: int = 26, signal: int = 9) -> None:
        self.f, self.s, self.sig = EMA(fast, 1), EMA(slow, 1), EMA(signal, 1)
        self.slow = slow
        self.n = 0
        self.line: float | None = None
        self.signal: float | None = None

    def update(self, x: float) -> tuple[float, float] | None:
        self.n += 1
        line = self.f.update(x) - self.s.update(x)
        if self.n < self.slow:
            return None
        self.line, self.signal = line, self.sig.update(line)
        return self.line, self.signal


class Bollinger:
    def __init__(self, n: int = 20, k: float = 2.0) -> None:
        self.n, self.k, self.w = n, k, deque[float]()
        self.mid = self.upper = self.lower = self.width = None  # type: float | None

    def update(self, x: float) -> bool:
        self.w.append(x)
        if len(self.w) > self.n:
            self.w.popleft()
        if len(self.w) < self.n:
            return False
        m = sum(self.w) / self.n
        sd = math.sqrt(sum((v - m) ** 2 for v in self.w) / self.n)
        self.mid, self.upper, self.lower = m, m + self.k * sd, m - self.k * sd
        self.width = (2 * self.k * sd) / m if m else None
        return True


class Donchian:
    """High/low of the last n candles. Read `high`/`low` BEFORE calling `update(b)` to
    get the channel of the n candles before `b` (what a breakout is measured against)."""

    def __init__(self, n: int) -> None:
        self.n, self.w = n, deque[Bar](maxlen=n)
        self.high = self.low = None  # type: float | None

    def update(self, b: Bar) -> None:
        self.w.append(b)
        if len(self.w) == self.n:
            self.high = max(x.high for x in self.w)
            self.low = min(x.low for x in self.w)


class Supertrend:
    def __init__(self, n: int = 10, mult: float = 3.0) -> None:
        self.atr = ATR(n, 1)
        self.mult = mult
        self.fu = self.fl = None  # type: float | None
        self.up = True
        self.value: float | None = None
        self.prev_close: float | None = None
        self.n = 0
        self.period = n

    def update(self, b: Bar) -> float | None:
        a = self.atr.update(b)
        self.n += 1
        hl2 = (b.high + b.low) / 2
        bu, bl = hl2 + self.mult * a, hl2 - self.mult * a
        pc = self.prev_close if self.prev_close is not None else b.close
        self.fu = bu if self.fu is None or bu < self.fu or pc > self.fu else self.fu
        self.fl = bl if self.fl is None or bl > self.fl or pc < self.fl else self.fl
        if self.up and b.close < self.fl:
            self.up = False
        elif not self.up and b.close > self.fu:
            self.up = True
        self.prev_close = b.close
        self.value = (self.fl if self.up else self.fu) if self.n >= self.period else None
        return self.value


class ADX:
    """Wilder ADX with +DI / -DI."""

    def __init__(self, n: int = 14) -> None:
        self.n = n
        self.prev: Bar | None = None
        self.tr = self.pdm = self.mdm = 0.0
        self.k = 0
        self.adx: float | None = None
        self.pdi = self.mdi = None  # type: float | None
        self._dx_sum = 0.0
        self._dx_k = 0

    def update(self, b: Bar) -> float | None:
        p, self.prev = self.prev, b
        if p is None:
            return None
        up, dn = b.high - p.high, p.low - b.low
        pdm = up if up > dn and up > 0 else 0.0
        mdm = dn if dn > up and dn > 0 else 0.0
        tr = max(b.high - b.low, abs(b.high - p.close), abs(b.low - p.close))
        self.k += 1
        if self.k <= self.n:
            self.tr += tr
            self.pdm += pdm
            self.mdm += mdm
            if self.k < self.n:
                return None
        else:
            self.tr += tr - self.tr / self.n
            self.pdm += pdm - self.pdm / self.n
            self.mdm += mdm - self.mdm / self.n
        if self.tr <= 0:
            return self.adx
        self.pdi, self.mdi = 100 * self.pdm / self.tr, 100 * self.mdm / self.tr
        s = self.pdi + self.mdi
        dx = 0.0 if s == 0 else 100 * abs(self.pdi - self.mdi) / s
        if self.adx is None:
            self._dx_sum += dx
            self._dx_k += 1
            if self._dx_k == self.n:
                self.adx = self._dx_sum / self.n
        else:
            self.adx = (self.adx * (self.n - 1) + dx) / self.n
        return self.adx


class Stochastic:
    def __init__(self, n: int = 14, d: int = 3) -> None:
        self.w = deque[Bar](maxlen=n)
        self.n = n
        self.dsma = SMA(d)
        self.k: float | None = None
        self.d: float | None = None

    def update(self, b: Bar) -> None:
        self.w.append(b)
        if len(self.w) < self.n:
            return
        hi, lo = max(x.high for x in self.w), min(x.low for x in self.w)
        self.k = 50.0 if hi == lo else 100 * (b.close - lo) / (hi - lo)
        self.d = self.dsma.update(self.k)


class PSAR:
    """Wilder's Parabolic SAR. The new SAR is clamped to the PREVIOUS two candles'
    lows (uptrend) / highs (downtrend); the trend flips when the current candle crosses it."""

    def __init__(self, step: float = 0.02, max_step: float = 0.2) -> None:
        self.step, self.max = step, max_step
        self.up = True
        self.sar: float | None = None
        self.ep = 0.0
        self.af = step
        self.p1: Bar | None = None  # previous candle
        self.p2: Bar | None = None  # the one before

    def update(self, b: Bar) -> float | None:
        p1, p2 = self.p1, self.p2
        self.p2, self.p1 = p1, b
        if p1 is None:
            return None
        if self.sar is None:
            self.up = b.close >= p1.close
            self.sar = min(p1.low, b.low) if self.up else max(p1.high, b.high)
            self.ep = b.high if self.up else b.low
            return self.sar
        sar = self.sar + self.af * (self.ep - self.sar)
        if self.up:
            sar = min(sar, p1.low, p2.low if p2 else p1.low)
            if b.low < sar:  # flip to a downtrend: SAR jumps to the old extreme
                self.up, sar, self.ep, self.af = False, self.ep, b.low, self.step
            elif b.high > self.ep:
                self.ep, self.af = b.high, min(self.max, self.af + self.step)
        else:
            sar = max(sar, p1.high, p2.high if p2 else p1.high)
            if b.high > sar:
                self.up, sar, self.ep, self.af = True, self.ep, b.high, self.step
            elif b.low < self.ep:
                self.ep, self.af = b.low, min(self.max, self.af + self.step)
        self.sar = sar
        return sar


class HeikinAshi:
    def __init__(self) -> None:
        self.o: float | None = None
        self.c: float | None = None
        self.bull: bool | None = None

    def update(self, b: Bar) -> None:
        c = (b.open + b.high + b.low + b.close) / 4
        o = (b.open + b.close) / 2 if self.o is None or self.c is None else (self.o + self.c) / 2
        self.o, self.c = o, c
        self.bull = c >= o
