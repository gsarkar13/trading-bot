"""The five paper strategies (D77): registration, config, warm-up, the EMA200 reversal
rule (patterns, EMA touch, volume), per-underlying state, and futures volume reaching
the strategies when the index candle closes first."""

from __future__ import annotations

import asyncio
import datetime as dt
from decimal import Decimal as D
from pathlib import Path
from typing import ClassVar

import pytest
from pydantic import BaseModel
from sqlalchemy import Engine

from app.adapters.base import TickData
from app.config.loader import load_config
from app.config.schema import (
    STRATEGY_PARAMS,
    Ema200PullbackParams,
    Ema200ReversalParams,
    PdhPdlParams,
    PdhPdlReversalParams,
    PdhPdlReversalPullbackParams,
    PlatformConfig,
    StrategyEntry,
)
from app.core.timeutil import to_ist
from app.core.types import InstrumentKey
from app.data.bars import Bar
from app.indicators.core import EMA
from app.research.lab.families import bearish_reversal, bullish_reversal
from app.services.engine_service import build_slots
from app.strategies import plugins  # noqa: F401  (registers every plugin)
from app.strategies.base import MarketView, Signal
from app.strategies.lab_live import (
    Ema200Reversal,
    Ema200ReversalPullback,
    LabLive,
    PdhPdlReversal,
    PdhPdlReversalPullback,
)
from app.strategies.registry import can_activate, get_plugin
from tests.engine_harness import Harness, ScriptedStrategy, ist

PICKS = (
    "pivot_r1s1_15m",
    "pivot_cpr_15m",
    "camarilla_breakout_5m",
    "ema9_21_15m",
    "ema200_reversal_1m_avg3",
    "supertrend_7_3_15m",
    "nr7_r1.5",
    "orb30_adx",
    "pinbar_vwap_15m",
    "vol_engulf_15m",  # D109: price action with volume, forward test
)
DROPPED = (
    "ema200_reversal",
    "ema200_reversal_1m",
    "ema200_reversal_1m_last1",
    "pdh_pdl_reversal_15m",
    "pdh_pdl_reversal_1m",
)
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
U = dt.UTC


def test_the_paper_strategies_are_registered_configured_and_can_be_switched_on() -> None:
    cfg = load_config()
    for sid in PICKS:
        cls = get_plugin(sid)
        assert cls is not None and issubclass(cls, LabLive)
        assert can_activate(sid) == (True, "ok") or can_activate(sid)[0]
        assert sid in STRATEGY_PARAMS
        p = cfg.strategy_params(sid)
        assert p.underlyings == ("NIFTY",)  # type: ignore[attr-defined]
    slots = {s.id: s for s in build_slots(cfg)}
    assert set(PICKS) <= set(slots)
    # 200 EMA on 30-minute candles, twice over: 12,000 one-minute candles
    assert slots["ema200_reversal_1m_avg3"].warm_1m == 12000
    assert slots["nr7_r1.5"].warm_1m == 9 * 375  # needs the last 7 daily ranges
    assert slots["pinbar_vwap_15m"].warm_1m == 1500  # the 50-EMA on 15m candles
    # dropped from paper (D79-D81): no plugin, so they cannot be switched on
    for sid in DROPPED:
        assert sid not in slots and get_plugin(sid) is None and not can_activate(sid)[0]
    # D157: removed from paper by the trader; its code stays for the Lab
    assert "vol_engulf_5m" not in slots and can_activate("vol_engulf_5m")[0] is False
    assert slots["ema9_21_15m"].warm_1m == 4 * 21 * 15
    assert slots["pivot_r1s1_15m"].warm_1m == 750
    assert Ema200Reversal.data_needs(Ema200ReversalParams()).needs_futures_volume


def test_unknown_params_are_rejected() -> None:
    with pytest.raises(ValueError):
        PlatformConfig(strategies=(StrategyEntry(id="pivot_r1s1_15m", params={"tff": 5}),))


# ------------------------------------------------------------------ patterns
T = dt.datetime(2026, 7, 1, 4, 0, tzinfo=U)


def c(o: float, h: float, lo: float, cl: float, k: int = 0) -> Bar:
    return Bar(T + dt.timedelta(minutes=15 * k), o, h, lo, cl)


def test_bullish_patterns() -> None:
    atr = 20.0
    assert bullish_reversal([c(100, 102, 80, 101)], atr, 0.5) == ("hammer", 1)
    eng = [c(110, 111, 99, 100), c(99, 115, 98, 112)]
    assert bullish_reversal(eng, atr, 0.5) == ("bullish engulfing", 2)
    pier = [c(120, 121, 99, 100), c(99, 115, 97, 112)]  # closes above the middle, below open
    assert bullish_reversal(pier, atr, 0.5) == ("piercing line", 2)
    star = [c(130, 131, 99, 100), c(100, 103, 95, 101), c(101, 125, 100, 122)]
    assert bullish_reversal(star, atr, 0.5) == ("morning star", 3)
    assert bullish_reversal([c(100, 110, 99, 109)], atr, 0.5) is None  # plain bull candle


def test_bearish_patterns() -> None:
    atr = 20.0
    assert bearish_reversal([c(100, 120, 98, 99)], atr, 0.5) == ("shooting star", 1)
    eng = [c(100, 111, 99, 110), c(111, 112, 95, 98)]
    assert bearish_reversal(eng, atr, 0.5) == ("bearish engulfing", 2)
    dark = [c(100, 121, 99, 120), c(121, 122, 105, 108)]
    assert bearish_reversal(dark, atr, 0.5) == ("dark cloud cover", 2)
    star = [c(100, 131, 99, 130), c(130, 135, 127, 129), c(129, 130, 105, 108)]
    assert bearish_reversal(star, atr, 0.5) == ("evening star", 3)


# ------------------------------------------------------------------ the rule
def _minutes(t0: dt.datetime, o: float, h: float, lo: float, cl: float) -> list[Bar]:
    """15 one-minute candles that add up to the 15-minute candle (o, h, lo, cl)."""
    path = [o, lo, h] + [cl] * 12
    out, prev = [], o
    for i, px in enumerate(path):
        out.append(Bar(t0 + dt.timedelta(minutes=i), prev, max(prev, px), min(prev, px), px))
        prev = px
    return out


def _scenario(hammer_volume: int) -> list[tuple[Bar, int]]:
    """Two days of a steady 15-minute uptrend, then a pullback to the 20 EMA and a
    hammer off it. Returns (1-minute candle, futures volume of that minute)."""
    ema = EMA(20, 1)
    out: list[tuple[Bar, int]] = []
    px = 24000.0
    day = dt.date(2026, 7, 1)
    for d in range(3):
        t_day = dt.datetime.combine(day + dt.timedelta(days=d), dt.time(9, 15), IST)
        for k in range(25):
            t0 = t_day + dt.timedelta(minutes=15 * k)
            if d < 2 or k < 5:  # uptrend
                o, cl = px, px + 10
                h, lo, vol = cl + 4, o - 4, 1000
            elif ema.value is not None and px - ema.value > 45:  # pull back toward the EMA
                o, cl = px, px - 25
                h, lo, vol = o + 3, cl - 3, 1000
            else:  # the hammer: wick through the EMA, close back above it
                e = ema.value or px
                o, cl = e + 18, e + 22
                h, lo, vol = cl + 2, e - 30, hammer_volume
                out += [(b, vol) for b in _minutes(t0, o, h, lo, cl)]
                return out
            ema.update(cl)
            px = cl
            out += [(b, vol) for b in _minutes(t0, o, h, lo, cl)]
    raise AssertionError("scenario never reached the EMA")


def _run(plugin: Ema200Reversal, data: list[tuple[Bar, int]], u: str = "NIFTY") -> list[Signal]:
    sigs: list[Signal] = []
    for b, v in data:
        fut = Bar(b.ts, b.open, b.high, b.low, b.close, v)
        view = MarketView(u, b.ts + dt.timedelta(minutes=1), b, futures_bar=fut)
        sigs += plugin.on_candle("1m", view)
    return sigs


PARAMS = Ema200ReversalParams(ema_period=20, timeframes=(15,))


def test_hammer_on_the_ema_with_higher_volume_signals_a_ce() -> None:
    p = Ema200Reversal(PARAMS, "h")
    sigs = _run(p, _scenario(hammer_volume=3000))
    assert len(sigs) == 1
    s = sigs[0]
    assert s.strategy_id == "ema200_reversal" and s.direction == "LONG_CE"
    assert s.checklist["pattern"] == "hammer" and s.checklist["tf"] == 15
    assert s.checklist["volume"] == 15 * 3000 and s.checklist["prev_volumes"] == [15000] * 3
    assert s.stop_underlying < D(str(s.checklist["ema200"]))  # stop below the wick
    assert s.target_underlying is not None
    risk = s.reference_price - s.stop_underlying
    assert s.target_underlying == pytest.approx(s.reference_price + 2 * risk, abs=D("0.02"))


def test_same_hammer_without_higher_volume_does_not_signal() -> None:
    assert _run(Ema200Reversal(PARAMS, "h"), _scenario(hammer_volume=1000)) == []


def test_average_rule_and_no_futures_volume() -> None:
    avg = Ema200ReversalParams(ema_period=20, timeframes=(15,), vol_rule="above_average")
    assert len(_run(Ema200Reversal(avg, "h"), _scenario(hammer_volume=1200))) == 1
    blind = [(b, 0) for b, _ in _scenario(hammer_volume=3000)]
    assert _run(Ema200Reversal(PARAMS, "h"), blind) == []  # cannot confirm volume


def test_only_configured_underlyings_and_separate_state() -> None:
    p = Ema200Reversal(PARAMS, "h")
    assert _run(p, _scenario(3000), u="BANKNIFTY") == []
    assert "BANKNIFTY" not in p.rules
    both = Ema200Reversal(PARAMS.model_copy(update={"underlyings": ("NIFTY", "BANKNIFTY")}), "h")
    data = _scenario(3000)
    sigs: list[Signal] = []
    for b, v in data:  # interleaved, as the engine feeds them
        fut = Bar(b.ts, b.open, b.high, b.low, b.close, v)
        for u, shift in (("NIFTY", 0.0), ("BANKNIFTY", 30000.0)):
            bb = Bar(b.ts, b.open + shift, b.high + shift, b.low + shift, b.close + shift)
            sigs += both.on_candle("1m", MarketView(u, b.ts, bb, futures_bar=fut))
    assert sorted(s.underlying for s in sigs) == ["BANKNIFTY", "NIFTY"]


def test_one_trade_per_direction_per_day_across_15m_and_30m() -> None:
    p = Ema200Reversal(PARAMS.model_copy(update={"timeframes": (15, 30)}), "h")
    assert len(p._rules("NIFTY")) == 2
    s = _run(p, _scenario(3000))[0]
    p.on_trade_opened(s)
    assert all("LONG_CE" in r.taken for r in p.rules["NIFTY"])


# ------------------------------------------------------------------ engine
class _Seen(ScriptedStrategy):
    id: ClassVar[str] = "pdh_pdl_breakout"

    def __init__(self, params: BaseModel, config_hash: str) -> None:
        super().__init__(params, config_hash)
        self.views: list[MarketView] = []

    def on_candle(self, timeframe: str, view: MarketView) -> list[Signal]:
        self.views.append(view)
        return []


def test_engine_gives_the_futures_volume_when_the_index_closes_first(
    migrated_engine: Engine, tmp_path: Path
) -> None:
    seen = _Seen(PdhPdlParams(), "h")
    h = Harness(migrated_engine, tmp_path, strategy=seen)
    fut = InstrumentKey(kind="FUTC", underlying="NIFTY")

    async def go() -> None:
        for sec, cum in ((0, 10_000), (58, 10_700)):
            t = ist(10, 0, sec)
            h.at(t)
            await h.index(24000.0, t)
            await h.engine.on_tick(
                TickData(key=fut, exchange_ts=t, received_ts=t, ltp=D("24050"), cum_volume=cum)
            )
        h.at(ist(10, 1, 2.5))
        await h.engine.on_timer()  # the timer closes the index candle before the future's

    asyncio.run(go())
    assert len(seen.views) == 1
    fb = seen.views[0].futures_bar
    assert fb is not None and fb.volume == 700


# ------------------------------------------------------------------ dashboard chart
@pytest.mark.parametrize("sid", PICKS)
def test_strategy_chart_draws_each_paper_strategy(sid: str) -> None:
    from app.api.strategy_chart import strategy_chart

    params = (
        STRATEGY_PARAMS[sid](timeframes=(15,), ema_period=20)
        if sid.startswith("ema200_reversal")
        else (STRATEGY_PARAMS[sid]())
    )
    data = [b for b, _ in _scenario(3000)]
    out = strategy_chart(sid, params, data, {}, data[0].ts, 15)
    names = {ln["name"] for ln in out["lines"]}
    assert out["bars"] and names and all(ln["points"] for ln in out["lines"]), names
    assert out["now"]["ready"] is True


# ------------------------------------------------------------------ 1-minute pullback entry
PB = Ema200PullbackParams(ema_period=20, timeframes=(15,))


def _after(data: list[tuple[Bar, int]], moves: list[tuple[float, float]]) -> list[tuple[Bar, int]]:
    """1-minute candles after the setup: (open offset, close offset) from the setup close."""
    last = data[-1][0]
    out = []
    for i, (o, cl) in enumerate(moves, start=1):
        a, b = last.close + o, last.close + cl
        out.append(
            (Bar(last.ts + dt.timedelta(minutes=i), a, max(a, b) + 1, min(a, b) - 1, b), 500)
        )
    return out


def test_pullback_entry_waits_for_the_pullback_and_keeps_the_original_target() -> None:
    setup = _scenario(3000)
    hammer = [b for b, _ in setup[-15:]]
    close, low = hammer[-1].close, min(b.low for b in hammer)
    # immediate version: entry at the hammer's close
    [imm] = _run(Ema200Reversal(PARAMS, "h"), setup)
    p = Ema200ReversalPullback(PB, "h")
    assert _run(p, setup) == []  # no entry on the setup candle
    # 1m: drop 20 points (more than 30% of the 52-point close-to-low distance), then a
    # 1-minute candle that closes up, still below the hammer's close
    sigs = _run(p, _after(setup, [(0, -20), (-20, -12)]))
    assert len(sigs) == 1
    s = sigs[0]
    assert s.strategy_id == "ema200_reversal_1m" and s.direction == "LONG_CE"
    assert s.reference_price == D(str(round(close - 12, 2)))
    assert s.stop_underlying == imm.stop_underlying  # same stop: beyond the hammer
    assert s.target_underlying == imm.target_underlying  # the ORIGINAL target
    assert s.reference_price - s.stop_underlying < imm.reference_price - imm.stop_underlying
    assert s.checklist["entry"] == "1m pullback" and low < float(s.reference_price)


@pytest.mark.parametrize(
    ("moves", "why"),
    [
        ([(0, -5), (-5, -2), (-2, 3)], "pullback too shallow"),
        ([(0, -20), (-20, -60), (-60, -12)], "hammer low broken"),
        ([(0, -20)] + [(-20, -21)] * 20 + [(-21, -12)], "expired after the next candle"),
        ([(0, -3), (-3, 150), (150, -20), (-20, -12)], "ran to the target first"),
    ],
)
def test_pullback_setup_cancelled(moves: list[tuple[float, float]], why: str) -> None:
    setup = _scenario(3000)
    p = Ema200ReversalPullback(PB, "h")
    assert _run(p, setup + _after(setup, moves)) == [], why


def test_lab_buckets_and_spreadsheet_sheet() -> None:
    from app.research.lab.catalog import full_catalog

    cat = full_catalog(load_config())
    paper = [d.id for d in cat if d.bucket == "paper"]
    assert sorted(paper) == sorted(PICKS)
    assert (
        sum(d.bucket == "research" for d in cat) == 128
    )  # +14 (D108), 2 to paper (D109), 1 back (D157), +2 (D182)
    assert {"ema200_pb_15m", "ema200_pb_30m", "ema200_rev_15m", "ema200_rev_30m"} <= {
        d.id for d in cat
    }


# ------------------------------------------------------------------ the three volume rules
def _vols(data: list[tuple[Bar, int]], prev3: list[int], setup: int) -> list[tuple[Bar, int]]:
    """Per-minute futures volume of the 3 candles before the setup and of the setup."""
    out = list(data)
    for k, v in enumerate([*prev3, setup]):
        for j in range(len(out) - 60 + 15 * k, len(out) - 45 + 15 * k):
            out[j] = (out[j][0], v)
    return out


@pytest.mark.parametrize(
    ("setup_vol", "expected"),
    [
        # previous 3 candles: 1000, 2000, 1000 per minute (average 1333)
        (2100, {"ema200_reversal_1m", "ema200_reversal_1m_last1", "ema200_reversal_1m_avg3"}),
        (1400, {"ema200_reversal_1m_last1", "ema200_reversal_1m_avg3"}),
        (1100, {"ema200_reversal_1m_last1"}),
        (900, set()),
    ],
)
def test_volume_rules_of_the_three_pullback_versions(setup_vol: int, expected: set[str]) -> None:
    fired = set()
    versions = {
        "ema200_reversal_1m": Ema200PullbackParams(vol_lookback=3, vol_rule="above_each"),
        "ema200_reversal_1m_last1": Ema200PullbackParams(vol_lookback=1),
        "ema200_reversal_1m_avg3": Ema200PullbackParams(vol_rule="above_average"),
    }
    for sid, p in versions.items():
        params = p.model_copy(update={"ema_period": 20, "timeframes": (15,)})
        setup = _vols(_scenario(3000), [1000, 2000, 1000], setup_vol)
        sigs = _run(
            Ema200ReversalPullback(params, "h"), setup + _after(setup, [(0, -20), (-20, -12)])
        )
        if sigs:
            fired.add(sid)
    assert fired == expected


# ------------------------------------------------------------------ PDH/PDL reversal
def _pdh_days(setup_vol: int, open_above: bool = False) -> tuple[list[tuple[Bar, int]], Bar]:
    """Day 1: a range 24000-24200. Day 2: opens inside it, rises to the PDH and prints a
    shooting star that pokes through the PDH and closes back below it. Returns the
    1-minute candles (with futures volume per minute) and day 1's daily candle."""
    d1 = dt.datetime.combine(dt.date(2026, 7, 1), dt.time(9, 15), IST)
    out: list[tuple[Bar, int]] = []
    for k in range(25):
        c = 24100 + (20 if k % 2 else -20)
        o = 24100 - (c - 24100)
        h, lo = max(o, c) + 10, min(o, c) - 10
        if k == 12:
            h = 24200.0
        if k == 13:
            lo = 23990.0
        out += [(b, 1000) for b in _minutes(d1 + dt.timedelta(minutes=15 * k), o, h, lo, c)]
    day1 = [b for b, _ in out]
    prior = Bar(
        day1[0].ts,
        day1[0].open,
        max(b.high for b in day1),
        min(b.low for b in day1),
        day1[-1].close,
    )
    pdh = prior.high
    d2 = d1 + dt.timedelta(days=1)
    px, k = 24060.0, 0
    if open_above:
        out += [(b, 1000) for b in _minutes(d2, pdh + 40, pdh + 45, px - 5, px)]
        k = 1
    while px + 20 < pdh - 30:
        o, c = px, px + 20
        out += [(b, 1000) for b in _minutes(d2 + dt.timedelta(minutes=15 * k), o, c + 3, o - 3, c)]
        px, k = c, k + 1
    star = _minutes(d2 + dt.timedelta(minutes=15 * k), pdh - 25, pdh + 15, pdh - 32, pdh - 30)
    out += [(b, setup_vol) for b in star]
    return out, prior


def _run_days(plugin: LabLive, data: list[tuple[Bar, int]], prior: Bar) -> list[Signal]:
    sigs: list[Signal] = []
    for b, v in data:
        fut = Bar(b.ts, b.open, b.high, b.low, b.close, v)
        pd = prior if to_ist(b.ts).date() > to_ist(prior.ts).date() else None
        view = MarketView("NIFTY", b.ts + dt.timedelta(minutes=1), b, futures_bar=fut, prior_day=pd)
        sigs += plugin.on_candle("1m", view)
    return sigs


def test_pdh_reversal_shooting_star_through_the_pdh_signals_a_pe() -> None:
    data, prior = _pdh_days(3000)
    [s] = _run_days(PdhPdlReversal(PdhPdlReversalParams(), "h"), data, prior)
    assert s.strategy_id == "pdh_pdl_reversal_15m" and s.direction == "LONG_PE"
    assert s.checklist["level"] == "PDH" and s.checklist["poked_through"] is True
    assert s.checklist["pattern"] == "shooting star"
    assert s.stop_underlying > D(str(prior.high + 15))  # beyond the wick
    assert s.reference_price == D(str(round(prior.high - 30, 2)))


def test_pdh_reversal_needs_volume_and_a_day_that_came_from_inside() -> None:
    data, prior = _pdh_days(1100)  # not above the average of the last 3 (1000 x 15 each)
    assert len(_run_days(PdhPdlReversal(PdhPdlReversalParams(), "h"), data, prior)) == 1
    data, prior = _pdh_days(900)
    assert _run_days(PdhPdlReversal(PdhPdlReversalParams(), "h"), data, prior) == []
    data, prior = _pdh_days(3000, open_above=True)  # gap above the PDH: not a reversal
    assert _run_days(PdhPdlReversal(PdhPdlReversalParams(), "h"), data, prior) == []


def test_pdh_reversal_pullback_entry() -> None:
    data, prior = _pdh_days(3000)
    [imm] = _run_days(PdhPdlReversal(PdhPdlReversalParams(), "h"), data, prior)
    p = PdhPdlReversalPullback(PdhPdlReversalPullbackParams(), "h")
    assert _run_days(p, data, prior) == []  # no entry on the setup candle
    # 1m: up 15 (beyond 30% of the 45 points to the star's high), then a down candle
    more = _after(data, [(0, 15), (15, 8)])
    [s] = _run_days(p, more, prior)
    assert s.strategy_id == "pdh_pdl_reversal_1m" and s.direction == "LONG_PE"
    assert s.stop_underlying == imm.stop_underlying
    assert s.target_underlying == imm.target_underlying
    assert s.reference_price == imm.reference_price + 8  # sold 8 points higher: less risk
