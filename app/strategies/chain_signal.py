"""Option-chain strategies (D130): the setups that beat the luck check in the chain study.

At each 15-minute slot (09:45 .. 14:30) the strategy reads the recorded option chain
(ATM +/- 5 strikes of the traded contract: next week's on an expiry day, D134) as it stood
at the slot, plus the chain 30 minutes earlier and at the open, computes the study's
features with the same code (`app.strategies.chain_features`) and the study's cut points,
and buys the ATM option when every required tag holds. At most one trade a day.

Stop: max(10 points, 1 x the 15-minute ATR) from the index price. Exits as in the study:
  fixedXR  target X x risk (the engine handles stop and target)
  swing    after +1R, the stop follows each completed 15-minute candle's low (high for PE)
  atr      the stop follows the best price since entry minus 2.5 x the 15-minute ATR
  vwap     after +1R, out when a 15-minute candle closes back through the day's average
  timeN    out N minutes after entry
On the expiry day (Day0) the engine trades next week's contract and the signals come from
that contract's chain, as in the study (D131/D134); a strategy trades that day only if its
`days` include Day0.
"""

from __future__ import annotations

import datetime as dt
import logging
from decimal import Decimal
from pathlib import Path
from typing import ClassVar

from pydantic import BaseModel

from app.config.schema import (
    ChainCwrite2LotBookParams,
    ChainCwrite2LotTrailParams,
    ChainScore2LotBookParams,
    ChainScore2LotTrailParams,
    ChainScoreParams,
    ChainSignalParams,
    ChainSkewCwriteCeOrParams,
    ChainSkewCwriteCeParams,
    ChainSkewResCeParams,
)
from app.core.timeutil import to_ist
from app.core.types import Segment
from app.strategies import chain_features as cf
from app.strategies.base import (
    DataNeeds,
    ExitDecision,
    MarketView,
    OpenPosition,
    Signal,
    StrategyPlugin,
    WarmupRequirement,
)
from app.strategies.registry import register

log = logging.getLogger(__name__)

OPEN_MOD = 555
OR_MINUTES = 30  # the opening range the D158 gate measures: 09:15-09:44 inclusive
TF = 15
SWING_BUFFER_ATR = 0.1
CHANDELIER_ATR = 2.5
LOOKBACK = dt.timedelta(minutes=30)


def _holidays() -> frozenset[dt.date]:
    from app.config.loader import REPO_ROOT
    from app.research.option_fill import holidays

    out = set()
    for h in holidays(REPO_ROOT / "config" / "calendar"):
        try:
            out.add(dt.date.fromisoformat(h))
        except ValueError:
            continue  # the YEAR:<y> markers
    return frozenset(out)


class _Candle:
    __slots__ = ("c", "h", "lo", "o")

    def __init__(self, o: float, h: float, lo: float, c: float) -> None:
        self.o, self.h, self.lo, self.c = o, h, lo, c


class ChainSignal(StrategyPlugin):
    segment: ClassVar[Segment] = Segment.OPTIONS
    params_model: ClassVar[type[BaseModel]] = ChainSignalParams

    def __init__(self, params: BaseModel, config_hash: str) -> None:
        super().__init__(params, config_hash)
        self.p: ChainSignalParams = params  # type: ignore[assignment]
        self._last_ts: dt.datetime | None = None
        self.day: dt.date | None = None
        self.cur: _Candle | None = None
        self.last15: _Candle | None = None  # the newest completed 15-minute candle
        self.done15 = False  # did the newest 1-minute bar complete a 15-minute candle
        self.prev_close: float | None = None
        self.atr: float | None = None
        self._tr: list[float] = []
        self.tw_sum, self.tw_n = 0.0, 0
        self.traded_today = False
        self.pos_key: dt.datetime | None = None
        self.best = 0.0
        self.active = False
        self._hol: frozenset[dt.date] | None = None
        # D158 opening-range gate (only read when min_opening_range_pct is set)
        self.or_open: float | None = None
        self.or_hi: float | None = None
        self.or_lo: float | None = None
        self.or_from_open = False  # did this day's bars start at the session open?

    # ---------------------------------------------------------------- plugin API
    @classmethod
    def data_needs(cls, params: BaseModel) -> DataNeeds:
        return DataNeeds(timeframes=("1m",), needs_option_chain=True)

    @classmethod
    def warmup(cls, params: BaseModel) -> WarmupRequirement:
        return WarmupRequirement(bars={"1m": 3 * 375})  # the 15-minute ATR needs 14 candles

    def _ingest(self, view: MarketView) -> None:
        """Once per 1-minute bar: the day's average price, 15-minute candles and ATR."""
        b = view.bar
        if self._last_ts is not None and b.ts <= self._last_ts:
            return
        self._last_ts = b.ts
        t = to_ist(b.ts)
        mod = t.hour * 60 + t.minute
        if t.date() != self.day:
            self.day, self.cur, self.traded_today = t.date(), None, False
            self.tw_sum, self.tw_n = 0.0, 0
            self.or_open, self.or_hi, self.or_lo = b.open, b.high, b.low
            # only a day whose bars start at the open has a real opening range: after a
            # mid-session restart the gate must not judge the day on a part of it
            self.or_from_open = mod <= OPEN_MOD
        self.tw_sum += (b.high + b.low + b.close) / 3
        self.tw_n += 1
        if mod <= OPEN_MOD + OR_MINUTES - 1 and self.or_hi is not None and self.or_lo is not None:
            self.or_hi, self.or_lo = max(self.or_hi, b.high), min(self.or_lo, b.low)  # 09:15-09:44
        if self.cur is None:
            self.cur = _Candle(b.open, b.high, b.low, b.close)
        else:
            k = self.cur
            k.h, k.lo, k.c = max(k.h, b.high), min(k.lo, b.low), b.close
        self.done15 = (mod - OPEN_MOD + 1) % TF == 0
        if self.done15:
            k = self.cur
            pc = self.prev_close
            tr = k.h - k.lo if pc is None else max(k.h - k.lo, abs(k.h - pc), abs(k.lo - pc))
            if self.atr is None:
                self._tr.append(tr)
                if len(self._tr) == 14:
                    self.atr = sum(self._tr) / 14
            else:
                self.atr = (self.atr * 13 + tr) / 14
            self.prev_close, self.last15, self.cur = k.c, k, None

    @property
    def twap(self) -> float | None:
        return self.tw_sum / self.tw_n if self.tw_n else None

    def _slot(self, now: dt.datetime) -> bool:
        t = to_ist(now)
        if not self.p.first <= t.time() <= self.p.last:
            return False
        first = t.replace(hour=self.p.first.hour, minute=self.p.first.minute, second=0)
        return int((t - first).total_seconds() // 60) % self.p.every_min == 0

    def opening_range_ok(self) -> bool:
        """D158: is the day's 09:15-09:44 range wide enough to trade?

        True when no gate is configured. False until the open is known, and False for the
        rest of a day whose bars began mid-session (a restart): such a day is skipped
        rather than judged on a part of its range."""
        need = self.p.min_opening_range_pct
        if need is None:
            return True
        if not self.or_from_open or not self.or_open or self.or_hi is None or self.or_lo is None:
            return False
        return (self.or_hi - self.or_lo) / self.or_open * 100 >= need

    def on_candle(self, timeframe: str, view: MarketView) -> list[Signal]:
        if timeframe != "1m" or view.underlying not in self.p.underlyings:
            return []
        self._ingest(view)
        if self.traded_today or self.atr is None or not self._slot(view.now):
            return []
        if not self.opening_range_ok():
            return []
        series = view.chain
        if series is None:
            return []
        age = float(self.p.max_chain_age_s)
        now = series.at(view.now, age)
        if now is None:
            return []
        if self._hol is None:
            self._hol = _holidays()
        today = to_ist(view.now).date()
        dtype = cf.chain_day_type(today, now, self._hol)
        if dtype not in self.p.days:  # Day0 (expiry day) only where the study allows it
            return []
        f = cf.features(now, series.at(view.now - LOOKBACK, age), series.opening(today))
        cuts = self._cuts()
        tags = {cf.tag(n, x, cuts[n]) for n, x in f.items() if n in cuts}
        extra = self._accept(tags, dtype, view)
        if extra is None:
            return []
        long = self.p.side == "CE"
        px = view.bar.close
        risk = max(self.p.min_risk_points, self.p.atr_mult * self.atr)
        stop = px - risk if long else px + risk
        target = None
        k = float(self.p.exit[5:-1]) if self.p.exit.startswith("fixed") else self.p.target_r
        if k is not None:
            target = px + k * risk if long else px - k * risk
        return [
            Signal(
                strategy_id=self.id,
                underlying=view.underlying,
                direction="LONG_CE" if long else "LONG_PE",
                at=view.now,
                reference_price=Decimal(str(round(px, 2))),
                stop_underlying=Decimal(str(round(stop, 2))),
                target_underlying=None if target is None else Decimal(str(round(target, 2))),
                checklist={
                    "chain_tags": sorted(tags),
                    **extra,
                    "day_type": dtype,
                    "exit": self.p.exit,
                    **{k: round(v, 4) for k, v in f.items()},
                },
                config_hash=self.config_hash,
            )
        ]

    def _cuts(self) -> dict[str, tuple[float, float]]:
        return self.p.cuts

    def _accept(self, tags: set[str], dtype: str, view: MarketView) -> dict[str, object] | None:
        """The setup's entry condition on the slot's chain tags: extra checklist items when
        it holds, None when it does not."""
        if not all(w in tags for w in self.p.when):
            return None
        return {"when": list(self.p.when)}

    def on_trade_opened(self, signal: Signal) -> None:
        self.traded_today = True

    def exit_logic(self, position: OpenPosition, view: MarketView) -> ExitDecision:
        self._ingest(view)
        long = position.direction == "LONG_CE"
        r = position.initial_risk
        if self.pos_key != position.opened_at:
            self.pos_key, self.best, self.active = (
                position.opened_at,
                position.entry_underlying,
                False,
            )
        b = view.bar
        self.best = max(self.best, b.high) if long else min(self.best, b.low)
        fav = (self.best - position.entry_underlying) * (1 if long else -1)
        ex = self.p.exit
        if ex.startswith("time"):
            if (view.now - position.opened_at).total_seconds() >= int(ex[4:]) * 60:
                return ExitDecision(action="EXIT_STOP", reason="time")
            return ExitDecision(action="HOLD")
        if r > 0 and fav >= r:
            self.active = True
        be = self.p.breakeven_at_r
        if be is not None and r > 0 and fav >= be * r:
            moved = self._trail(position, position.entry_underlying, long, "breakeven")
            if moved.action == "TRAIL":
                return moved
        if ex == "atr" and self.atr is not None and self.done15:
            lvl = (
                self.best - CHANDELIER_ATR * self.atr
                if long
                else self.best + CHANDELIER_ATR * self.atr
            )
            return self._trail(position, lvl, long, "chandelier")
        if not self.active or not self.done15 or self.last15 is None:
            return ExitDecision(action="HOLD")
        k = self.last15
        if ex == "swing" and self.atr is not None:
            lvl = k.lo - SWING_BUFFER_ATR * self.atr if long else k.h + SWING_BUFFER_ATR * self.atr
            return self._trail(position, lvl, long, "swing")
        if ex == "vwap" and self.twap is not None and (k.c - self.twap) * (1 if long else -1) < 0:
            return ExitDecision(action="EXIT_STOP", reason="back through the day's average")
        return ExitDecision(action="HOLD")

    @staticmethod
    def _trail(position: OpenPosition, lvl: float, long: bool, why: str) -> ExitDecision:
        better = lvl > position.stop if long else lvl < position.stop
        if not better:
            return ExitDecision(action="HOLD")
        return ExitDecision(
            action="TRAIL", new_stop_underlying=Decimal(str(round(lvl, 2))), reason=why
        )


@register
class ChainSkewResCe(ChainSignal):
    """Calls when put skew is high and the biggest call-OI wall is far above (D130)."""

    id: ClassVar[str] = "chain_skew_res_ce"
    params_model: ClassVar[type[BaseModel]] = ChainSkewResCeParams


@register
class ChainCwrite2LotBook(ChainSignal):
    """2-lot setup, lot 1 (D131): books at 2R."""

    id: ClassVar[str] = "chain_cwrite_2lot_book"
    params_model: ClassVar[type[BaseModel]] = ChainCwrite2LotBookParams


@register
class ChainCwrite2LotTrail(ChainSignal):
    """2-lot setup, lot 2 (D131): stop to entry at 2R, then rides the average-price exit."""

    id: ClassVar[str] = "chain_cwrite_2lot_trail"
    params_model: ClassVar[type[BaseModel]] = ChainCwrite2LotTrailParams


@register
class ChainSkewCwriteCe(ChainSignal):
    """Calls when put skew is high and little call OI is being written near the money."""

    id: ClassVar[str] = "chain_skew_cwrite_ce"
    params_model: ClassVar[type[BaseModel]] = ChainSkewCwriteCeParams


@register
class ChainSkewCwriteCeOr(ChainSkewCwriteCe):
    """D158: the same entry, but only on days whose 09:15-09:44 range is >= 0.45% of the
    open. Paper until it passes its own gate (it is not in modes.live_strategies, so it
    can't use real money); `chain_skew_cwrite_ce` is untouched. Not `paper_only`: that
    flag sends trades to the test pilot's TEST book, which keeps no record for a gate."""

    id: ClassVar[str] = "chain_skew_cwrite_ce_or"
    params_model: ClassVar[type[BaseModel]] = ChainSkewCwriteCeOrParams


class ChainScore(ChainSignal):
    """Combined chain score (D144): calls when the study's summed tag weights reach the
    discovery period's top `top`% (the only setup beating luck after real costs, D143).

    The model (weights, score cut-offs, chain-feature cuts) is the study's file, committed
    as `model_file`. Without a valid model the strategy never signals; the engine log says
    why once."""

    params_model: ClassVar[type[BaseModel]] = ChainScoreParams

    def __init__(self, params: BaseModel, config_hash: str) -> None:
        super().__init__(params, config_hash)
        self.sp: ChainScoreParams = params  # type: ignore[assignment]
        self._model: cf.ScoreModel | None = None
        self._model_tried = False

    def model(self) -> cf.ScoreModel | None:
        if not self._model_tried:
            self._model_tried = True
            from app.config.loader import REPO_ROOT

            path = Path(self.sp.model_file)
            if not path.is_absolute():
                path = REPO_ROOT / path
            try:
                self._model = cf.load_score_model(path)
            except (OSError, ValueError) as e:
                log.warning("%s: no chain score model, no signals (%s)", self.id, e)
        return self._model

    def _cuts(self) -> dict[str, tuple[float, float]]:
        m = self.model()
        return m.chain_cuts if m is not None else {}

    def _accept(self, tags: set[str], dtype: str, view: MarketView) -> dict[str, object] | None:
        m = self.model()
        if m is None:
            return None
        t = to_ist(view.now)
        every = {*tags, cf.slot_tag(t.hour * 60 + t.minute), cf.vix_tag(view.vix_prior_close)}
        every.add(dtype)
        side = self.sp.side
        cut = m.cuts.get(side, {}).get(self.sp.top)
        if cut is None:
            return None
        sc = cf.score_of(m.weights[side], every)
        if sc < cut:
            return None
        return {
            "score": round(sc, 3),
            "score_cut": round(cut, 3),
            "score_top_pct": self.sp.top,
            "score_tags": sorted(every),
            "vix_prior_close": view.vix_prior_close,
            "model_sha": m.sha,
        }


@register
class ChainScoreCe(ChainScore):
    """1 lot, rides the ATR trailing stop (the study's best 1-lot form, D148)."""

    id: ClassVar[str] = "chain_score_ce"
    params_model: ClassVar[type[BaseModel]] = ChainScoreParams


@register
class ChainScore2LotBook(ChainScore):
    """2-lot form, lot 1: books at 2R (with chain_score_2lot_trail = atr+half2R, D148)."""

    id: ClassVar[str] = "chain_score_2lot_book"
    params_model: ClassVar[type[BaseModel]] = ChainScore2LotBookParams


@register
class ChainScore2LotTrail(ChainScore):
    """2-lot form, lot 2: stop to entry at 2R, then rides the ATR trailing stop."""

    id: ClassVar[str] = "chain_score_2lot_trail"
    params_model: ClassVar[type[BaseModel]] = ChainScore2LotTrailParams
