"""Backtest engine (section 16.4).

One run = several *books* over the same data. Each book has its own plugin instance and
its own position limits, and takes every signal its filter accepts (unconstrained books,
proposal P1), so the baseline's record never depends on what another strategy did.

Fill rules (stated in every report):
  * A signal on a candle's close enters at the NEXT candle's open (index price).
  * Long-CE trades are long the index; long-PE trades are short the index (in points).
  * In a candle, a stop is checked before the target (conservative). If the candle opens
    beyond the stop, the exit is at the open (gap); else at the stop level.
  * Entries only between 09:30 and 14:45 IST; open trades are squared off at the open of
    the 15:10 candle. One open trade per underlying; max concurrent trades, max trades per
    day and the cooldown come from config.risk.
  * No entry right after a missing minute, or without a same-minute futures candle
    (invariant 6: fail closed).

Result layers:
  1. underlying: R multiple, MFE/MAE, "2R before 1R" first touch, by time and weekday
  2. MODELED option P&L: Black-Scholes repricing with IV from India VIX (scaled), real
     expiry calendar, spread + slippage, dated charges and lot sizes; IV sensitivity
  3. REAL option P&L: only where recorded option candles exist
"""

from __future__ import annotations

import datetime as dt
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from app.config.schema import PlatformConfig
from app.core.timeutil import IST, to_ist
from app.data.bars import Bar
from app.engine.sizing import size_lots
from app.research.contracts import ExpiryCalendar, Spec
from app.research.costs import ChargesTable
from app.research.dataset import Dataset, UnderlyingData
from app.research.options import bs_price, pick_strike, years_to_expiry
from app.strategies.base import MarketView, OpenPosition, Signal, StrategyPlugin
from app.strategies.chain_features import ChainSeries
from app.strategies.oi import OIPulseTracker

M = dt.timedelta(minutes=1)


@dataclass
class BookSpec:
    name: str
    strategy_id: str
    make_plugin: Callable[[], StrategyPlugin]
    accept: Callable[[Signal], bool] = lambda s: True
    description: str = ""


@dataclass
class Leg:
    """A priced option leg for one IV scale (layer 2) or from real candles (layer 3)."""

    strike: float
    expiry: dt.date
    option_type: str
    lot_size: int
    entry_premium: float
    exit_premium: float
    iv: float | None
    lots_sized: int
    skip_reason: str | None
    net_1lot: float
    charges_1lot: float
    net_sized: float
    charges_sized: float


@dataclass
class Trade:
    book: str
    strategy_id: str
    underlying: str
    direction: str
    signal_at: dt.datetime
    entry_at: dt.datetime
    entry: float
    stop: float
    target: float | None
    risk_pts: float
    checklist: dict[str, Any]
    config_hash: str
    exit_at: dt.datetime | None = None
    exit: float | None = None
    exit_reason: str = ""
    mfe_pts: float = 0.0
    mae_pts: float = 0.0
    first_touch: str = "none"  # "2R", "stop" or "none" (by 15:10)
    fwd_mfe_r: float = 0.0
    fwd_mae_r: float = 0.0
    modeled: dict[float, Leg] = field(default_factory=dict)
    real: Leg | None = None

    @property
    def long(self) -> bool:
        return self.direction in ("LONG_CE", "LONG")

    @property
    def points(self) -> float:
        assert self.exit is not None
        return (self.exit - self.entry) if self.long else (self.entry - self.exit)

    @property
    def r_multiple(self) -> float:
        return self.points / self.risk_pts if self.risk_pts > 0 else 0.0


@dataclass
class BookResult:
    spec: BookSpec
    trades: list[Trade]
    signals: int
    rejected: Counter[str]


def _ist_time(ts: dt.datetime) -> dt.time:
    return to_ist(ts).time()


def roll_reset_days(days: list[dt.date], cal: ExpiryCalendar, roll_days: int) -> set[dt.date]:
    if not days:
        return set()
    out: set[dt.date] = set()
    idx = {d: i for i, d in enumerate(days)}
    for e in cal.monthly_expiries_between(days[0], days[-1]):
        if e not in idx:
            continue
        i = idx[e]
        if roll_days > 0 and i - roll_days + 1 >= 0:
            out.add(days[i - roll_days + 1])  # first day with fewer than N days left
        if i + 1 < len(days):
            out.add(days[i + 1])  # continuous series has switched
    return out


def build_views(
    u: UnderlyingData,
    cal: ExpiryCalendar,
    oi_window_min: float,
    oi_k: int,
    max_chain_age_s: float,
    roll_days: int = 3,
    vix_prior: Callable[[dt.date], float | None] | None = None,
    history_chain: Any = None,
    option_volume: dict[int, float] | None = None,
) -> list[tuple[MarketView, bool]]:
    """(view, gap_before) per 1-minute bar, identical for every book.

    Volume lookbacks restart (F3) on two kinds of day, so RVOL never spans a contract
    change: the day the live system rolls to the next future (`roll_days` trading days
    before a monthly expiry, section 7.3) and the day after the expiry, when Fyers'
    continuous series switches contract (DECISIONS.md D41).

    D145 (5-year backtests): `history_chain` (`app.research.history_chain.HistoryChains`)
    serves the chain and the OI pulse from the option history instead of the recorded
    snapshots, as the studies read it; `option_volume` (epoch second -> traded volume of
    the near-the-money options) stands in on days without futures candles (before Dec
    2025). The source is chosen per DAY (options when fewer than half its minutes have a
    futures candle; that day's few futures candles are then left out), so no day mixes
    the two; the volume lookback restarts where the source changes, and a minute the
    option history lacks stays unknown (None), not 0.
    """
    tracker = OIPulseTracker(oi_window_min, oi_k, max_chain_age_s)
    for p in u.chain_points:
        tracker.add(p)
    # D134: the chain strategies read the traded contract's chain (next week's on an expiry
    # day), as live and as the study does
    chain: Any = ChainSeries(list(u.chain_points)) if u.chain_points else None
    if history_chain is not None:
        chain = history_chain
    day_tracker: OIPulseTracker | None = None
    vol_src: str | None = None
    options_days: set[dt.date] = set()
    if option_volume is not None:
        n_bars: Counter[dt.date] = Counter()
        n_fut: Counter[dt.date] = Counter()
        for x in u.bars:
            xd = to_ist(x.ts).date()
            n_bars[xd] += 1
            if x.ts in u.futures:
                n_fut[xd] += 1
        options_days = {xd for xd, n in n_bars.items() if n_fut[xd] < 0.5 * n}
    reset_days = roll_reset_days(u.trading_days, cal, roll_days)
    out: list[tuple[MarketView, bool]] = []
    prev: Bar | None = None
    prev_day: dt.date | None = None
    vix: float | None = None
    for b in u.bars:
        d = to_ist(b.ts).date()
        new_session = d != prev_day
        if new_session and vix_prior is not None:
            vix = vix_prior(d)  # D144: yesterday's India VIX close, as live
        reset = new_session and d in reset_days
        on_options = d in options_days
        fut = None if on_options else u.futures.get(b.ts)
        if new_session and history_chain is not None:
            day_tracker = OIPulseTracker(oi_window_min, oi_k, max_chain_age_s)
            for p in history_chain.points(d):
                day_tracker.add(p)
        if new_session and option_volume is not None:
            src = "options" if on_options else "futures"
            reset = reset or (vol_src is not None and src != vol_src)
            vol_src = src
        gap = not new_session and prev is not None and b.ts - prev.ts != M
        now = b.ts + M
        if day_tracker is not None:
            pulse = day_tracker.pulse_at(now)
        else:
            pulse = tracker.pulse_at(now) if u.chain_points else None
        out.append(
            (
                MarketView(
                    underlying=u.underlying,
                    now=now,
                    bar=b,
                    futures_bar=fut,
                    option_volume=_option_volume(option_volume, b.ts) if on_options else None,
                    prior_day=u.prior_day(d),
                    oi_pulse=pulse,
                    volume_series_reset=reset,
                    new_session=new_session,
                    chain=chain,
                    vix_prior_close=vix,
                ),
                gap,
            )
        )
        prev, prev_day = b, d
    return out


def _option_volume(volume: dict[int, float] | None, ts: dt.datetime) -> int | None:
    """The options' traded volume that minute; None (unknown) when the history lacks it."""
    if volume is None:
        return None
    v = volume.get(int(ts.timestamp()))
    return None if v is None else int(v)


def _dhan_store(cfg: PlatformConfig) -> Any:
    from app.research import dhan_options as dh

    mode = cfg.research.dhan_options
    if mode == "off" or not dh.DB_PATH.exists():
        return None
    if mode == "auto" and not dh.trusted():
        return None
    return dh.open_store()


class Pricer:
    def __init__(
        self,
        cfg: PlatformConfig,
        ds: Dataset,
        specs: dict[str, Spec],
        cals: dict[str, ExpiryCalendar],
        charges: ChargesTable,
        dhan: Any = None,
        day0: Any = None,
        half_spread: float | None = None,
    ) -> None:
        self.cfg, self.ds, self.specs, self.cals, self.charges = cfg, ds, specs, cals, charges
        self.notes: Counter[str] = Counter()
        # free 5-year NIFTY option candles (D117), when trusted: real prices for layer 3
        self.dhan = dhan if dhan is not None else _dhan_store(cfg)
        # D145: next week's real candles on expiry days (`options_day0.db`); with it, an
        # expiry day it does not hold is not traded (as in the studies, D134)
        self.day0 = day0
        self.day0_days: set[dt.date] = set()
        if day0 is not None:
            from app.research.day0_options import stored_days

            self.day0_days = {dt.date.fromisoformat(x) for x in stored_days(day0.path)}
        self.half_spread = half_spread  # D143: the measured spread instead of the config

    def day0_blocked(self, u: str, d: dt.date) -> bool:
        """With the Day0 store: an expiry day without next week's real candles."""
        if self.day0 is None or self.dhan is None or u != "NIFTY":
            return False
        if self.cfg.contracts.nifty_expiry_day != "next_weekly":
            return False
        first = self.dhan.first_day()
        if first is None or d < first or d not in set(self.dhan.expiries()):
            return False
        return d not in self.day0_days

    def skip_expiry_day(self, u: str, d: dt.date) -> bool:
        """`contracts.nifty_expiry_day: skip` = no entries in a weekly underlying on the day
        its nearest weekly expires (section 9.1)."""
        if self.cfg.contracts.nifty_expiry_day != "skip" or not self.specs[u].weekly:
            return False
        rec = self.ds.recorded_expiries.get((u, d))
        if rec:
            return d in rec
        return self.cals[u].next_weekly(d) == d

    def _expiry(self, u: str, d: dt.date) -> dt.date:
        rec = self.ds.recorded_expiries.get((u, d))
        policy = self.cfg.contracts.nifty_expiry_day
        if rec:
            future = [e for e in rec if e >= d]
            if not self.specs[u].weekly:  # BANKNIFTY: monthly only
                months = sorted(
                    {
                        e
                        for e in future
                        if e == max(x for x in future if (x.year, x.month) == (e.year, e.month))
                    }
                )
                future = months
            if future:
                e = future[0]
                if e == d and policy == "next_weekly" and len(future) > 1:
                    e = future[1]
                self.notes["expiry_from_recorded_master"] += 1
                return e
        if u == "NIFTY" and self.dhan is not None:
            off: dt.date | None = self.dhan.expiry_for(d, policy == "next_weekly")
            if off is not None:
                self.notes["expiry_from_official_list"] += 1
                return off
        self.notes["expiry_from_rule"] += 1
        return self.cals[u].trading_expiry(d, policy)

    def legs(self, t: Trade) -> None:
        rc, risk = self.cfg.research, self.cfg.risk
        u, d = t.underlying, to_ist(t.entry_at).date()
        spec = self.specs[u]
        call = t.direction == "LONG_CE"
        lot, lot_verified = spec.lot_size(d)
        if not lot_verified:
            self.notes["lot_size_unverified"] += 1
        exp = self._expiry(u, d)
        vix = self.ds.vix_at(t.entry_at)
        cm = rc.costs[u]
        iv_mult = cm.iv_vs_vix
        if vix is None and self.dhan is not None and u == "NIFTY":
            # no India VIX that day (before Nov 2022): the option history's own ATM IV (D125)
            atm = self.dhan.atm_iv(t.entry_at)
            if atm is not None:
                vix, iv_mult = atm * 100, 1.0
                self.notes["iv_from_option_history"] += 1
        half = cm.half_spread_points if self.half_spread is None else self.half_spread
        extra = half + rc.slippage_ticks_per_side * rc.option_tick
        assert t.exit is not None and t.exit_at is not None
        r = rc.risk_free_rate
        te, tx = years_to_expiry(t.entry_at, exp), years_to_expiry(t.exit_at, exp)
        for scale in rc.iv_sensitivity:
            if vix is None:
                self.notes["no_vix"] += 1
                continue
            iv = vix / 100 * iv_mult * scale
            k = pick_strike(
                t.entry,
                spec.strike_interval,
                self.cfg.contracts.strike_mode,
                call,
                t=te,
                vol=iv,
                r=r,
                delta_target=self.cfg.contracts.delta_target,
            )
            p_in = bs_price(t.entry, k, te, iv, r, call)
            p_stop = bs_price(t.stop, k, te, iv, r, call)
            p_out = bs_price(t.exit, k, tx, iv, r, call)
            entry_prem = p_in + extra
            exit_prem = max(rc.option_tick, p_out - extra)
            t.modeled[scale] = self._price(
                d,
                k,
                exp,
                "CE" if call else "PE",
                lot,
                entry_prem,
                exit_prem,
                iv,
                stop_dist=max(0.0, p_in - p_stop) + 2 * extra,
                risk_inr=float(risk.risk_per_trade_inr),
            )
        key = f"OPT|{u}|{exp.isoformat()}|"
        real = None
        base = t.modeled.get(1.0)
        if base is not None:
            strike_s = f"{Decimal(str(base.strike)).normalize():f}"
            bars = self.ds.option_bars.get(f"{key}{strike_s}|{'CE' if call else 'PE'}")
            if not bars and self.dhan is not None and u == "NIFTY":
                bars = self.dhan.contract(exp, base.strike, "CE" if call else "PE")
                if bars and t.entry_at in bars:
                    self.notes["option_prices_from_dhan_history"] += 1
            if (not bars or t.entry_at not in bars) and self.day0 is not None and u == "NIFTY":
                b0 = self.day0.contract(exp, base.strike, "CE" if call else "PE")
                if b0 and t.entry_at in b0:
                    bars = b0
                    self.notes["option_prices_from_day0_store"] += 1
            if bars and t.entry_at in bars:
                eb = bars[t.entry_at]
                xb = bars.get(t.exit_at) or bars.get(t.exit_at - M)
                if xb is not None:
                    real = self._price(
                        d,
                        base.strike,
                        exp,
                        base.option_type,
                        lot,
                        eb.open + extra,
                        max(rc.option_tick, (xb.open if t.exit_at in bars else xb.close) - extra),
                        None,
                        stop_dist=0.0,
                        risk_inr=0.0,
                    )
        t.real = real

    def _price(
        self,
        d: dt.date,
        strike: float,
        exp: dt.date,
        ot: str,
        lot: int,
        entry_prem: float,
        exit_prem: float,
        iv: float | None,
        *,
        stop_dist: float,
        risk_inr: float,
    ) -> Leg:
        risk, broker = self.cfg.risk, self.cfg.research.execution_broker

        def pnl(lots: int) -> tuple[float, float]:
            if lots <= 0:
                return 0.0, 0.0
            q = lots * lot
            ch = self.charges.option_round_trip(
                d,
                broker,
                Decimal(str(round(entry_prem * q, 2))),
                Decimal(str(round(exit_prem * q, 2))),
            )
            c = float(ch["total"])
            return (exit_prem - entry_prem) * q - c, c

        lots, skip = 1, None
        if risk_inr > 0:
            r = size_lots(
                risk_inr=risk_inr,
                stop_dist=stop_dist,
                premium=entry_prem,
                lot=lot,
                capital=float(risk.capital_inr),
                max_premium_pct=risk.max_premium_pct_of_capital,
                max_lots=risk.max_lots,
                backstop_multiple=self.cfg.contracts.backstop_delta_multiple,
                max_backstop_loss_multiple=risk.max_backstop_loss_multiple_of_risk,
            )
            lots, skip = r.lots, r.skip_reason
        net1, ch1 = pnl(1)
        net_s, ch_s = pnl(lots)
        return Leg(
            strike,
            exp,
            ot,
            lot,
            round(entry_prem, 2),
            round(exit_prem, 2),
            iv,
            lots,
            skip,
            net1,
            ch1,
            net_s,
            ch_s,
        )


def simulate(
    cfg: PlatformConfig,
    ds: Dataset,
    books: list[BookSpec],
    views: dict[str, list[tuple[MarketView, bool]]],
    pricer: Pricer,
    date_from: dt.date,
    date_to: dt.date,
    reject_log: list[tuple[str, dt.datetime, str]] | None = None,
) -> list[BookResult]:
    """`reject_log`, if given, receives (book, signal time, reason) for every signal that
    did not become a trade (the twin test explains differences with it)."""
    tg = cfg.time_guards

    def reject(book: str, at: dt.datetime, why: str, counter: Counter[str]) -> None:
        counter[why] += 1
        if reject_log is not None:
            reject_log.append((book, at, why))

    timeline: list[tuple[dt.datetime, str, int]] = sorted(
        (v.bar.ts, u, i)
        for u, vs in views.items()
        for i, (v, _) in enumerate(vs)
        if date_from <= to_ist(v.bar.ts).date() <= date_to
    )
    results = []
    for spec in books:
        plugin = spec.make_plugin()
        trades: list[Trade] = []
        open_: dict[str, Trade] = {}
        pending: dict[str, Signal] = {}
        rejected: Counter[str] = Counter()
        signals = 0
        trades_today: Counter[dt.date] = Counter()
        last_exit: dt.datetime | None = None
        # Warm-up: feed bars before date_from so indicators are ready on day one.
        for vs in views.values():
            for v, _ in vs:
                if to_ist(v.bar.ts).date() < date_from:
                    plugin.on_candle("1m", v)
        for ts, u, i in timeline:
            view, gap = views[u][i]
            bar, t = view.bar, _ist_time(view.bar.ts)
            d = to_ist(ts).date()
            # 0) the previous day's data ended before 15:10: close at its last price
            tr0 = open_.get(u)
            if tr0 is not None and view.new_session and i > 0:
                last = views[u][i - 1][0].bar
                _close(tr0, last.ts + M, last.close, "EOD_DATA")
                del open_[u]
                last_exit = tr0.exit_at
                pricer.legs(tr0)
                trades.append(tr0)
            # 1) pending entry at this candle's open
            sig = pending.pop(u, None)
            if sig is not None:
                reason = _entry_block(sig, view, t, d, open_, trades_today, last_exit, cfg)
                if reason is None and pricer.skip_expiry_day(u, d):
                    reason = "EXPIRY_DAY_SKIP"
                if reason is None and pricer.day0_blocked(u, d):
                    reason = "DAY0_NO_NEXT_WEEK_PRICES"
                if reason:
                    reject(spec.name, sig.at, reason, rejected)
                else:
                    entry = bar.open
                    stop = float(sig.stop_underlying)
                    long = sig.direction in ("LONG_CE", "LONG")
                    if (long and entry <= stop) or (not long and entry >= stop):
                        reject(spec.name, sig.at, "GAPPED_THROUGH_STOP", rejected)
                    else:
                        tr = Trade(
                            spec.name,
                            spec.strategy_id,
                            u,
                            sig.direction,
                            sig.at,
                            bar.ts,
                            entry,
                            stop,
                            target_from_entry(sig, entry),
                            abs(entry - stop),
                            dict(sig.checklist),
                            sig.config_hash,
                        )
                        if view.futures_bar is None and view.option_volume is not None:
                            tr.checklist["volume_source"] = "options (stand-in, D145)"
                        _forward(tr, views[u], i, cfg.research.forward_window_min, tg.square_off)
                        open_[u] = tr
                        trades_today[d] += 1
                        plugin.on_trade_opened(sig)
            # 2) manage the open trade on this candle
            cur = open_.get(u)
            if cur is not None:
                tr = cur
                done = _manage(tr, bar, t, tg.square_off)
                if done:
                    del open_[u]
                    last_exit = tr.exit_at
                    pricer.legs(tr)
                    trades.append(tr)
                else:
                    dec = plugin.exit_logic(
                        OpenPosition(
                            tr.direction, tr.entry, tr.stop, tr.target, tr.risk_pts, tr.entry_at
                        ),
                        view,
                    )
                    if dec.action == "TRAIL" and dec.new_stop_underlying is not None:
                        tr.stop = float(dec.new_stop_underlying)
                    elif dec.action in ("EXIT_TARGET", "EXIT_STOP"):
                        _close(tr, bar.ts + M, bar.close, dec.reason or dec.action)
                        del open_[u]
                        last_exit = tr.exit_at
                        pricer.legs(tr)
                        trades.append(tr)
            # 3) new signals at this candle's close
            for s in plugin.on_candle("1m", view):
                signals += 1
                if not spec.accept(s):
                    reject(spec.name, s.at, "FILTERED_BY_BOOK", rejected)
                    continue
                if gap:
                    reject(spec.name, s.at, "DATA_GAP", rejected)
                    continue
                if (
                    view.futures_bar is None
                    and view.option_volume is None
                    and s.strategy_id == "ema200_hammer_rvol_oi"
                ):
                    reject(spec.name, s.at, "NO_FUTURES_CANDLE", rejected)
                    continue
                if u in pending:
                    reject(spec.name, pending[u].at, "REPLACED_BY_LATER_SIGNAL", rejected)
                pending[u] = s
        for u, tr in list(open_.items()):  # data ended with a trade open
            last = views[u][-1][0].bar
            _close(tr, last.ts + M, last.close, "END_OF_DATA")
            pricer.legs(tr)
            trades.append(tr)
        results.append(BookResult(spec, trades, signals, rejected))
    return results


def _entry_block(
    sig: Signal,
    view: MarketView,
    t: dt.time,
    d: dt.date,
    open_: dict[str, Trade],
    trades_today: Counter[dt.date],
    last_exit: dt.datetime | None,
    cfg: PlatformConfig,
) -> str | None:
    tg, risk = cfg.time_guards, cfg.risk
    if view.bar.ts != sig.at:
        return "NEXT_CANDLE_MISSING"
    if to_ist(sig.at - M).date() != d:
        return "SIGNAL_FROM_PREVIOUS_DAY"
    if tg.no_entry_start <= t < tg.no_entry_end:
        return "TIME_GUARD_OPEN"
    if t > tg.last_entry:
        return "TIME_GUARD_LATE"
    if view.underlying in open_:
        return "POSITION_OPEN"
    if len(open_) >= risk.max_concurrent_positions:
        return "MAX_CONCURRENT"
    if trades_today[d] >= risk.max_trades_per_day:
        return "MAX_TRADES_PER_DAY"
    if last_exit is not None and (view.bar.ts - last_exit) < dt.timedelta(
        minutes=risk.cooldown_minutes_after_exit
    ):
        return "COOLDOWN"
    return None


def target_from_entry(sig: Signal, entry: float) -> float | None:
    """Keep the signal's reward:risk, measured from the ACTUAL entry price (the next
    candle's open), not from the signal candle's close."""
    if sig.target_underlying is None:
        return None
    ref, stop, tgt = (
        float(sig.reference_price),
        float(sig.stop_underlying),
        float(sig.target_underlying),
    )
    risk0 = abs(ref - stop)
    if risk0 <= 0:
        return tgt
    rr = abs(tgt - ref) / risk0
    risk = abs(entry - stop)
    return entry + rr * risk if tgt > ref else entry - rr * risk


def _close(tr: Trade, at: dt.datetime, px: float, why: str) -> None:
    tr.exit_at, tr.exit, tr.exit_reason = at, px, why


def _manage(tr: Trade, bar: Bar, t: dt.time, square_off: dt.time) -> bool:
    if t >= square_off:
        _close(tr, bar.ts, bar.open, "SQUARE_OFF")
        return True
    if tr.long:
        tr.mfe_pts = max(tr.mfe_pts, bar.high - tr.entry)
        tr.mae_pts = max(tr.mae_pts, tr.entry - bar.low)
        if bar.open <= tr.stop:
            _close(tr, bar.ts, bar.open, "STOP_GAP")
        elif bar.low <= tr.stop:
            _close(tr, bar.ts + M, tr.stop, "STOP")
        elif tr.target is not None and bar.high >= tr.target:
            _close(tr, bar.ts + M, tr.target, "TARGET")
    else:
        tr.mfe_pts = max(tr.mfe_pts, tr.entry - bar.low)
        tr.mae_pts = max(tr.mae_pts, bar.high - tr.entry)
        if bar.open >= tr.stop:
            _close(tr, bar.ts, bar.open, "STOP_GAP")
        elif bar.high >= tr.stop:
            _close(tr, bar.ts + M, tr.stop, "STOP")
        elif tr.target is not None and bar.low <= tr.target:
            _close(tr, bar.ts + M, tr.target, "TARGET")
    return tr.exit is not None


def _forward(
    tr: Trade, vs: list[tuple[MarketView, bool]], i: int, window_min: int, square_off: dt.time
) -> None:
    """Signal quality independent of the exit: first touch of +2R vs -1R before 15:10, and
    MFE/MAE in R over the next `window_min` minutes."""
    r = tr.risk_pts
    if r <= 0:
        return
    d = to_ist(tr.entry_at).date()
    up, dn = (tr.entry + 2 * r, tr.entry - r) if tr.long else (tr.entry - 2 * r, tr.entry + r)
    mfe = mae = 0.0
    touched = None
    end = tr.entry_at + dt.timedelta(minutes=window_min)
    for v, _ in vs[i:]:
        b = v.bar
        if to_ist(b.ts).date() != d or _ist_time(b.ts) >= square_off:
            break
        if b.ts < end:
            fav = (b.high - tr.entry) if tr.long else (tr.entry - b.low)
            adv = (tr.entry - b.low) if tr.long else (b.high - tr.entry)
            mfe, mae = max(mfe, fav), max(mae, adv)
        if touched is None:
            hit_stop = b.low <= dn if tr.long else b.high >= dn
            hit_tgt = b.high >= up if tr.long else b.low <= up
            if hit_stop:  # stop first when both in one candle (conservative)
                touched = "stop"
            elif hit_tgt:
                touched = "2R"
        if touched is not None and b.ts >= end:
            break
    tr.first_touch = touched or "none"
    tr.fwd_mfe_r, tr.fwd_mae_r = mfe / r, mae / r


def apply_breakers(
    trades: list[Trade], cfg: PlatformConfig, scale: float = 1.0
) -> tuple[list[float], Counter[str]]:
    """Sized net P&L per trade after the circuit breakers (invariant 8): daily, weekly
    (ISO week) and monthly loss limits, and the consecutive-loss streak. Realized P&L only
    (DECISIONS.md D31). A tripped loss-streak breaker is assumed reset by the trader the
    next trading day; weekly/monthly limits block until the next week/month."""
    risk = cfg.risk
    cap = float(risk.capital_inr)

    def limit(ll: object) -> float:
        from app.config.schema import LossLimit

        assert isinstance(ll, LossLimit)
        v = cap * ll.pct_of_capital / 100
        return min(v, float(ll.inr)) if ll.inr is not None else v

    lim = {
        "DAILY": limit(risk.daily_loss),
        "WEEKLY": limit(risk.weekly_loss),
        "MONTHLY": limit(risk.monthly_loss),
    }
    out: list[float] = []
    why: Counter[str] = Counter()
    pnl: dict[tuple[str, object], float] = defaultdict(float)
    streak, streak_trip_day = 0, None
    for t in sorted(trades, key=lambda x: x.entry_at):
        leg = t.modeled.get(scale)
        if leg is None or leg.lots_sized == 0:
            continue
        d = to_ist(t.entry_at).date()
        periods = {"DAILY": d, "WEEKLY": tuple(d.isocalendar()[:2]), "MONTHLY": (d.year, d.month)}
        if streak_trip_day is not None and d > streak_trip_day:
            streak, streak_trip_day = 0, None
        if streak_trip_day is not None:
            why["LOSS_STREAK_BREAKER"] += 1
            continue
        tripped = next((k for k, p in periods.items() if pnl[(k, p)] <= -lim[k]), None)
        if tripped:
            why[f"{tripped}_LOSS_BREAKER"] += 1
            continue
        out.append(leg.net_sized)
        for k, p in periods.items():
            pnl[(k, p)] += leg.net_sized
        streak = streak + 1 if leg.net_sized < 0 else 0
        if streak >= risk.max_consecutive_losses:
            streak_trip_day = d
    return out, why


def ist_now() -> dt.datetime:
    return dt.datetime.now(IST)
