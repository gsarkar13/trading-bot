"""The trader's own multi-timeframe strategies STR_P01-P04 and P09 (D150), Lab only.

Read as written by the trader, with these platform rules (stated in D150):
  * completed candles only: every timeframe's value is that of its last COMPLETED candle,
    so a "first 1-minute close" trigger (P01, P09) can only turn true at a 15/30-minute
    close; no forming candles, no look-ahead
  * candles are session aligned (09:15 IST): 4H = 09:15-13:15 and 13:15-15:30, 1H =
    09:15-10:15 ... 15:15-15:30; a day's last candle completes the next morning
  * "Intraday VWAP" is the day's VWAP up to that minute (futures volume; before Dec 2025
    the options' volume stand-in, D145)
  * daily rules use the completed prior day (EMA on daily closes, warmed up over 21 days)
  * LONG = buy the call, SHORT = buy the put; stop = k x ATR(14) of the named timeframe
    from the entry; target = rr x that risk; the Lab's time guards, square-off and costs
"""

from __future__ import annotations

import datetime as dt
from collections import defaultdict, deque

from app.core.timeutil import to_ist
from app.data.bars import Bar
from app.indicators.core import EMA
from app.research.lab.base import Entry, LabStrategy
from app.research.lab.ind import ADX, MACD, SMA, Bollinger, Supertrend
from app.strategies.base import ExitDecision, MarketView, OpenPosition
from app.strategies.common import Aggregator


class _Daily:
    """EMAs of completed daily closes, fed from the Lab's prior-day candle."""

    def __init__(self, *periods: int) -> None:
        self.emas = {p: EMA(p, 1) for p in periods}
        self.last_ts: object = None

    def feed(self, prior: Bar | None) -> None:
        if prior is None or prior.ts == self.last_ts:
            return
        self.last_ts = prior.ts
        for e in self.emas.values():
            e.update(prior.close)

    def ema(self, p: int) -> float | None:
        e = self.emas[p]
        return e.value if e.ready else None


class _ST:
    """Supertrend with its direction now and on the previous candle."""

    def __init__(self, n: int = 10, mult: float = 3.0) -> None:
        self.st = Supertrend(n, mult)
        self.dir: int | None = None
        self.prev: int | None = None

    def update(self, b: Bar) -> None:
        self.st.update(b)
        if self.st.value is None:
            return
        self.prev, self.dir = self.dir, 1 if self.st.up else -1

    @property
    def flip(self) -> int:
        """+1 / -1 when this candle flipped the direction, else 0."""
        if self.dir is None or self.prev is None or self.dir == self.prev:
            return 0
        return self.dir


class StrP02(LabStrategy):
    """4H Supertrend(10,3) bias + 30m MACD crossover beyond zero + VWAP; both sides, or
    puts only with `sides="puts"` (D151)."""

    family = "STR_P02 4H Supertrend + 30m MACD + VWAP"

    def setup(self) -> None:  # tf = 30 (signal and stop)
        self.h4 = Aggregator(240)
        self.st4 = _ST(10, 3.0)
        self.macd = MACD(12, 26, 9)
        self.last: tuple[float, float] | None = None

    def on_1m(self, b: Bar) -> Entry | None:
        h = self.h4.add(b)
        if h is not None:
            self.st4.update(h)
        return None

    def on_tf_bar(self, b: Bar) -> Entry | None:
        prev, cur = self.last, self.macd.update(b.close)
        self.last = cur
        vw = self.day.vwap if self.day else None
        if prev is None or cur is None or self.st4.dir is None or vw is None:
            return None
        (pl, ps), (line, sig) = prev, cur
        k = float(getattr(self.p, "atr_mult", 1.0)) * self.a
        note = {"st4h": self.st4.dir, "macd": round(line, 2), "vwap": round(vw, 2)}
        calls = str(getattr(self.p, "sides", "both")) != "puts"
        if calls and self.st4.dir == 1 and line > sig and pl <= ps and line > 0 and b.close > vw:
            return Entry("LONG_CE", b.close - k, note)
        if self.st4.dir == -1 and line < sig and pl >= ps and line < 0 and b.close < vw:
            return Entry("LONG_PE", b.close + k, note)
        return None


class StrBBBreak(LabStrategy):
    """STR_P01 / STR_P09: 30m Bollinger(20,2) breakout + 30m ADX(14) >= 18 + 15m EMA 9>21
    + 15m volume >= 1.15 x its 20-candle average (+ 15m close above VWAP for P01); long
    only, on the False -> True turn. Stop = atr_mult x ATR(14) of the strategy's `tf`."""

    family = "STR_P01/P09 30m BB breakout + ADX + 15m EMA/volume"

    def setup(self) -> None:
        self.a30, self.a15 = Aggregator(30), Aggregator(15)
        self.bb, self.adx = Bollinger(20, 2.0), ADX(14)
        self.e9, self.e21 = EMA(9, 1), EMA(21, 1)
        self.vsma = SMA(20)
        self.c30: Bar | None = None
        self.c15: Bar | None = None
        self.v15_ok = False
        self.state = False
        self.fresh = False

    def on_1m(self, b: Bar) -> Entry | None:
        b30, b15 = self.a30.add(b), self.a15.add(b)
        if b30 is not None:
            self.bb.update(b30.close)
            self.adx.update(b30)
            self.c30 = b30
        if b15 is not None:
            self.e9.update(b15.close)
            self.e21.update(b15.close)
            avg = self.vsma.update(float(b15.volume))
            self.v15_ok = bool(avg) and b15.volume >= 1.15 * float(avg or 0)
            self.c15 = b15
            self.fresh = True
        return None

    def _now(self) -> bool:
        c30, c15, vw = self.c30, self.c15, self.day.vwap if self.day else None
        if c30 is None or c15 is None or self.bb.upper is None or self.adx.adx is None:
            return False
        if not (self.e9.count >= 21 and self.e21.count >= 21):
            return False
        ok = (
            c30.close > self.bb.upper
            and self.adx.adx >= 18.0
            and (self.e9.value or 0) > (self.e21.value or 0)
            and self.v15_ok
        )
        if ok and bool(getattr(self.p, "vwap", True)):
            ok = vw is not None and c15.close > vw
        return ok

    def on_tf_bar(self, b: Bar) -> Entry | None:
        if not self.fresh:  # conditions change only when a 15m (and 30m) candle closes
            return None
        self.fresh = False
        was, self.state = self.state, self._now()
        if not self.state or was:
            return None
        k = float(getattr(self.p, "atr_mult", 1.5)) * self.a
        note = {"adx30": round(self.adx.adx or 0, 1), "bb_up": round(self.bb.upper or 0, 2)}
        return Entry("LONG_CE", b.close - k, note)


class StrP03(LabStrategy):
    """Daily close > daily EMA(21), 30m Supertrend(10,3) flips up, 30m close > VWAP; long."""

    family = "STR_P03 Daily EMA21 + 30m Supertrend flip"

    def setup(self) -> None:  # tf = 30
        self.daily = _Daily(21)
        self.st = _ST(10, 3.0)

    def on_1m(self, b: Bar) -> Entry | None:
        self.daily.feed(self.prior)
        return None

    def on_tf_bar(self, b: Bar) -> Entry | None:
        self.st.update(b)
        e21, vw = self.daily.ema(21), self.day.vwap if self.day else None
        if self.prior is None or e21 is None or vw is None:
            return None
        if self.prior.close > e21 and self.st.flip == 1 and b.close > vw:
            k = float(getattr(self.p, "atr_mult", 1.0)) * self.a
            return Entry("LONG_CE", b.close - k, {"d_ema21": round(e21, 2)})
        return None


class StrP04(LabStrategy):
    """Daily EMA 9 vs 21 bias + 1H Supertrend(10,3) flip + 1H close vs VWAP; both sides;
    stop 1 x 30m ATR (the strategy's tf is 30; the 1H candle closes with a 30m one)."""

    family = "STR_P04 Daily EMA9/21 + 1H Supertrend flip"

    def setup(self) -> None:
        self.daily = _Daily(9, 21)
        self.h1 = Aggregator(60)
        self.st = _ST(10, 3.0)
        self.c60: Bar | None = None

    def on_1m(self, b: Bar) -> Entry | None:
        self.daily.feed(self.prior)
        h = self.h1.add(b)
        if h is not None:
            self.st.update(h)
            self.c60 = h
        return None

    def on_tf_bar(self, b: Bar) -> Entry | None:
        h, self.c60 = self.c60, None
        e9, e21 = self.daily.ema(9), self.daily.ema(21)
        vw = self.day.vwap if self.day else None
        if h is None or e9 is None or e21 is None or vw is None:
            return None
        if h.ts.date() != b.ts.date():  # yesterday's last hour completes this morning
            return None
        k = float(getattr(self.p, "atr_mult", 1.0)) * self.a
        note = {"d_ema9": round(e9, 2), "d_ema21": round(e21, 2)}
        if e9 > e21 and self.st.flip == 1 and h.close > vw:
            return Entry("LONG_CE", b.close - k, note)
        if e9 < e21 and self.st.flip == -1 and h.close < vw:
            return Entry("LONG_PE", b.close + k, note)
        return None


_NOISE_ENTRY_CPS = frozenset(
    dt.time(h, m)
    for h, m in (
        (9, 45),
        (10, 15),
        (10, 45),
        (11, 15),
        (11, 45),
        (12, 15),
        (12, 45),
        (13, 15),
        (13, 45),
        (14, 15),
    )
)
_NOISE_EXIT_CPS = _NOISE_ENTRY_CPS | frozenset({dt.time(14, 45)})


def _slot_of(ts: dt.datetime) -> int:
    t = to_ist(ts)
    return (t.hour * 60 + t.minute - (9 * 60 + 15)) // 3


class NoiseAreaB(LabStrategy):
    """Noise-Area Momentum (D182): 30-min checkpoint breakout of prior 14-day sigma(t)
    noise bands U(t)/L(t) with hard stop clip(1.5*ATR3, 20, 40) and 2-checkpoint MFE
    time-stop (adapted from Zarattini/Aziz/Barbon + NotebookLM spec)."""

    family = "Noise-Area Momentum (3m)"
    one_per_direction_per_day = False
    max_atr_risk_mult = None
    use_default_target = False

    def setup(self) -> None:
        self._slot_rets: dict[int, deque[float]] = defaultdict(lambda: deque(maxlen=14))
        self._today_rets: dict[int, float] = {}
        self._cur_date: dt.date | None = None
        self._last_seen_ts: dt.datetime | None = None
        self._pos_key: dt.datetime | None = None
        self._pos_mfe: float = 0.0
        self._pos_cps: int = 0
        self._last_cp_ts: dt.datetime | None = None

    def _sigma(self, slot: int) -> float | None:
        h = self._slot_rets.get(slot)
        if not h or len(h) < 10:
            return None
        return sum(h) / len(h)

    def _bands(self, slot: int) -> tuple[float, float] | None:
        sig = self._sigma(slot)
        if sig is None or self.day is None or self.prior is None:
            return None
        u_t = max(self.day.open, self.prior.close) * (1.0 + sig)
        l_t = min(self.day.open, self.prior.close) * (1.0 - sig)
        return u_t, l_t

    def _live_vwap(self, view: MarketView) -> float | None:
        if self.day is None:
            return None
        if self._last_seen_ts == view.bar.ts:
            return self.day.vwap
        b = view.bar
        fut = view.futures_bar
        vol = fut.volume if fut is not None else view.option_volume or 0
        w = float(vol) if vol else 1.0
        tp = (b.high + b.low + b.close) / 3.0
        tot_v = self.day.vol + w
        return (self.day.pv + tp * w) / tot_v if tot_v > 0 else None

    def on_1m(self, b: Bar) -> Entry | None:
        d = to_ist(b.ts).date()
        if self._cur_date is not None and d != self._cur_date:
            for sl, val in self._today_rets.items():
                self._slot_rets[sl].append(val)
            self._today_rets = {}
        self._cur_date = d
        self._last_seen_ts = b.ts
        return None

    def on_tf_bar(self, b: Bar) -> Entry | None:
        slot = _slot_of(b.ts)
        if self.day is not None and self.day.open > 0:
            self._today_rets[slot] = abs(b.close / self.day.open - 1.0)
        if self.time(b) not in _NOISE_ENTRY_CPS:
            return None
        bands = self._bands(slot)
        if bands is None:
            return None
        u_t, l_t = bands
        use_vwap = bool(getattr(self.p, "use_vwap", True))
        vw = self.day.vwap if self.day else None
        if use_vwap and vw is None:
            return None
        r = max(20.0, min(40.0, 1.5 * self.a))
        note = {"u_t": round(u_t, 2), "l_t": round(l_t, 2), "atr3": round(self.a, 2)}
        if b.close > u_t and (not use_vwap or (vw is not None and b.close > vw)):
            return Entry("LONG_CE", b.close - r, note)
        if b.close < l_t and (not use_vwap or (vw is not None and b.close < vw)):
            return Entry("LONG_PE", b.close + r, note)
        return None

    def exit_logic(self, position: OpenPosition, view: MarketView) -> ExitDecision:
        if self._pos_key != position.opened_at:
            self._pos_key = position.opened_at
            self._pos_mfe = 0.0
            self._pos_cps = 0
            self._last_cp_ts = None
        long = position.direction == "LONG_CE"
        b = view.bar
        fav = (b.high - position.entry_underlying) if long else (position.entry_underlying - b.low)
        if fav > self._pos_mfe:
            self._pos_mfe = fav
        t_close = to_ist(view.now).time()
        if t_close not in _NOISE_EXIT_CPS or self._last_cp_ts == b.ts:
            return ExitDecision(action="HOLD")
        self._last_cp_ts = b.ts
        self._pos_cps += 1
        # Slot of the 3m bar ending at view.now (started 3 min earlier)
        slot = _slot_of(view.now - dt.timedelta(minutes=3))
        bands = self._bands(slot)
        use_vwap = bool(getattr(self.p, "use_vwap", True))
        vw = self._live_vwap(view) if use_vwap else None
        if bands is not None:
            u_t, l_t = bands
            if long:
                lvl = max(u_t, vw) if (use_vwap and vw is not None) else u_t
                if b.close < lvl:
                    return ExitDecision(action="EXIT_STOP", reason="noise_band_trail")
            else:
                lvl = min(l_t, vw) if (use_vwap and vw is not None) else l_t
                if b.close > lvl:
                    return ExitDecision(action="EXIT_STOP", reason="noise_band_trail")
        if self._pos_cps >= 2 and self._pos_mfe < 0.75 * position.initial_risk:
            return ExitDecision(action="EXIT_STOP", reason="time_stop_2cp")
        return ExitDecision(action="HOLD")
