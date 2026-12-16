"""Run many lab strategies over the stored NIFTY history and score them (read-only).

All strategies share one dataset load and one set of candle views; each runs as its own
"book" through the platform backtester (`simulate`), so fills, time guards, risk limits
and modelled option P&L after charges are exactly those of the Phase 1 backtests.

P&L is for 1 lot after all charges. Where the option's real 1-minute prices are known
(recorded by the engine, or the free 5-year NIFTY history once it is trusted, D117) the
trade is priced from them; otherwise the option is repriced (Black-Scholes) from the
index move at the base IV (India VIX x scale 1.0). Points and R come from the index.

Periods: in-sample (before `research.out_of_sample_from`) and out-of-sample (from it).
The ranking uses the out-of-sample period, so a strategy cannot rank high by having
been lucky on the data it would be chosen on; with ~100 strategies some will still look
good by chance, which is why the report shows both periods and flags collapses.
"""

from __future__ import annotations

import datetime as dt
import statistics
from collections import Counter, defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import Engine

from app.config.loader import REPO_ROOT
from app.config.schema import Ema200HammerParams, PlatformConfig
from app.core.timeutil import to_ist
from app.research.backtest import BookSpec, Pricer, Trade, build_views, simulate
from app.research.contracts import ExpiryCalendar, load_specs
from app.research.costs import ChargesTable
from app.research.dataset import load_dataset
from app.research.lab.catalog import StrategyDef
from app.research.stats import max_drawdown

WARMUP_DAYS = 45
MIN_TRADES_OOS = 15  # fewer out-of-sample trades than this: "not enough trades" to rank


@dataclass
class Metrics:
    trades: int = 0
    days: int = 0
    trades_per_day: float = 0.0
    win_rate: float | None = None
    avg_win: float | None = None
    avg_loss: float | None = None
    reward_risk: float | None = None  # average win / average loss (₹)
    avg_r: float | None = None  # average R multiple on the index
    profit_factor: float | None = None
    expectancy: float | None = None  # ₹ per trade, 1 lot, after charges
    net: float = 0.0
    charges: float = 0.0
    max_drawdown: float = 0.0
    max_loss_streak: int = 0
    best: float | None = None
    worst: float | None = None
    target_hit_rate: float | None = None
    priced: int = 0
    real_priced: int = 0  # trades priced from real option candles, not the model


@dataclass
class StratResult:
    sdef: StrategyDef
    trades: list[Trade]
    signals: int
    rejected: Counter[str]
    is_: Metrics = field(default_factory=Metrics)
    oos: Metrics = field(default_factory=Metrics)
    all_: Metrics = field(default_factory=Metrics)
    monthly: dict[str, float] = field(default_factory=dict)
    score: float | None = None
    verdict: str = ""
    reasons: list[str] = field(default_factory=list)


def leg_of(t: Trade, scale: float = 1.0) -> Any:
    """The leg the Lab scores: real option prices when known (D117), else the model."""
    if scale == 1.0 and t.real is not None:
        return t.real
    return t.modeled.get(scale)


def net_1lot(t: Trade, scale: float = 1.0) -> float | None:
    leg = leg_of(t, scale)
    return None if leg is None else leg.net_1lot


def metrics(trades: Sequence[Trade], n_days: int) -> Metrics:
    m = Metrics(trades=len(trades), days=n_days)
    if not trades:
        return m
    m.trades_per_day = round(len(trades) / n_days, 3) if n_days else 0.0
    pnl = [x for x in (net_1lot(t) for t in trades) if x is not None]
    m.priced = len(pnl)
    m.real_priced = sum(1 for t in trades if t.real is not None)
    rs = [t.r_multiple for t in trades if t.exit is not None]
    m.avg_r = round(statistics.fmean(rs), 3) if rs else None
    m.target_hit_rate = round(sum(1 for t in trades if t.exit_reason == "TARGET") / len(trades), 3)
    if not pnl:
        return m
    wins, losses = [x for x in pnl if x > 0], [x for x in pnl if x <= 0]
    m.win_rate = round(len(wins) / len(pnl), 3)
    m.avg_win = round(statistics.fmean(wins), 2) if wins else None
    m.avg_loss = round(statistics.fmean(losses), 2) if losses else None
    if m.avg_win is not None and m.avg_loss:
        m.reward_risk = round(m.avg_win / abs(m.avg_loss), 2)
    gl = -sum(losses)
    m.profit_factor = round(sum(wins) / gl, 2) if gl > 0 else None
    m.expectancy = round(statistics.fmean(pnl), 2)
    m.net = round(sum(pnl), 2)
    m.charges = round(sum(leg.charges_1lot for t in trades if (leg := leg_of(t)) is not None), 2)
    m.max_drawdown = round(max_drawdown(pnl), 2)
    streak = best = 0
    for x in pnl:
        streak = streak + 1 if x <= 0 else 0
        best = max(best, streak)
    m.max_loss_streak = best
    m.best, m.worst = round(max(pnl), 2), round(min(pnl), 2)
    return m


def judge(r: StratResult) -> None:
    """Score on the out-of-sample period and write plain-language reasons."""
    o, i = r.oos, r.is_
    reasons: list[str] = []
    if o.trades < MIN_TRADES_OOS:
        r.verdict = "Not enough trades"
        reasons.append(f"only {o.trades} out-of-sample trades (need {MIN_TRADES_OOS}+)")
        r.reasons, r.score = reasons, None
        return
    exp, pf = o.expectancy or 0.0, o.profit_factor or 0.0
    # score: ₹ per trade, discounted when the sample is small and when in-sample disagrees
    conf = min(1.0, o.trades / 60)
    agree = 1.0 if (i.expectancy or 0) > 0 else 0.5
    r.score = round(exp * conf * agree, 2)
    if exp > 0 and pf >= 1.2 and (i.expectancy or 0) > 0:
        r.verdict = "Candidate"
        reasons.append(
            f"profitable after charges in BOTH periods (unseen: +₹{exp:.0f}/trade, PF {pf})"
        )
    elif exp > 0 and (i.expectancy or 0) <= 0:
        r.verdict = "Unstable"
        reasons.append("profitable only in the unseen period: could be luck")
    elif exp <= 0 and (i.expectancy or 0) > 0:
        r.verdict = "Collapsed"
        reasons.append("worked on older data but lost money on the unseen period")
    elif exp > 0:
        r.verdict = "Marginal"
        reasons.append(f"small edge (PF {pf}) - charges and slippage could erase it")
    else:
        r.verdict = "Reject"
        reasons.append("loses money after charges")
    if o.win_rate is not None:
        reasons.append(f"wins {o.win_rate:.0%}, average win/loss {o.reward_risk or '-'}")
    if o.max_drawdown and o.net and o.max_drawdown > abs(o.net) * 1.5 and o.net > 0:
        reasons.append("drawdown is large relative to profit")
    r.reasons = reasons


def run_lab(
    engine: Engine,
    cfg: PlatformConfig,
    defs: Sequence[StrategyDef],
    a: dt.date,
    b: dt.date,
    progress: Callable[[int, int, str], None] = lambda i, n, s: None,
    sources: tuple[str, ...] | None = None,
    half_spread: float | None = None,
    unseen_from: dt.date | None = None,
) -> tuple[list[StratResult], dict[str, Any]]:
    from app.research.dataset import SOURCES

    # D147: a 5-year run may start its unseen period earlier than the configured date
    oos_cfg = unseen_from or cfg.research.out_of_sample_from
    ds = load_dataset(
        engine,
        ("NIFTY",),
        a - dt.timedelta(days=WARMUP_DAYS),
        b,
        with_options=False,
        on_expiry_day=cfg.contracts.nifty_expiry_day,
        sources=sources or SOURCES,
    )
    d = ds.per_underlying["NIFTY"]
    if not d.bars:
        raise ValueError("no NIFTY candles stored for this range: run the backfill first")
    specs = load_specs(REPO_ROOT / "config" / "contracts.yaml")
    cals = {"NIFTY": ExpiryCalendar(specs["NIFTY"], d.trading_days)}
    s1 = cfg.strategy_params("ema200_hammer_rvol_oi")
    assert isinstance(s1, Ema200HammerParams)
    # D145: with the trusted 5-year option history, the chain/OI and (before futures
    # candles) the volume come from it, and expiry days from the Day0 store
    hist = history_inputs(cfg)
    progress(0, len(defs), "building the minute views")
    views = {
        "NIFTY": build_views(
            d,
            cals["NIFTY"],
            s1.oi_window_min,
            s1.oi_strikes_each_side,
            cfg.freshness.max_chain_age_s,
            s1.futures_roll_days_before_expiry,
            vix_prior=ds.vix_prior_close,
            history_chain=hist.chain,
            option_volume=hist.volume,
        )
    }
    pricer = Pricer(
        cfg,
        ds,
        specs,
        cals,
        ChargesTable(REPO_ROOT / "config" / "charges.yaml"),
        hist.dhan,
        hist.day0,
        half_spread,
    )
    days = [x for x in d.trading_days if a <= x <= b]
    # the unseen period starts at the configured date (fixed in advance, D39); without
    # one, the last third of the days
    oos_from = oos_cfg or (days[len(days) * 2 // 3] if days else b)
    is_days = [x for x in days if x < oos_from]
    oos_days = [x for x in days if x >= oos_from]
    out: list[StratResult] = []
    for k, sd in enumerate(defs):
        progress(k, len(defs), sd.name)
        [res] = simulate(cfg, ds, [BookSpec(sd.id, sd.id, sd.make)], views, pricer, a, b)
        r = StratResult(sd, res.trades, res.signals, res.rejected)
        ins = [t for t in res.trades if to_ist(t.entry_at).date() < oos_from]
        oos = [t for t in res.trades if to_ist(t.entry_at).date() >= oos_from]
        r.is_, r.oos = metrics(ins, len(is_days)), metrics(oos, len(oos_days))
        r.all_ = metrics(res.trades, len(days))
        mon: dict[str, float] = defaultdict(float)
        for t in res.trades:
            x = net_1lot(t)
            if x is not None:
                mon[to_ist(t.entry_at).strftime("%Y-%m")] += x
        r.monthly = {m: round(v, 2) for m, v in sorted(mon.items())}
        judge(r)
        out.append(r)
    progress(len(defs), len(defs), "done")
    meta = {
        "from": str(days[0]) if days else str(a),
        "to": str(days[-1]) if days else str(b),
        "trading_days": len(days),
        "in_sample": f"{is_days[0]} .. {is_days[-1]} ({len(is_days)} days)" if is_days else "none",
        "out_of_sample": f"{oos_days[0]} .. {oos_days[-1]} ({len(oos_days)} days)"
        if oos_days
        else "none",
        "out_of_sample_from": str(oos_from),
        "out_of_sample_note": (
            "set for this run (--unseen-from, D147)"
            if unseen_from is not None
            else "fixed before any data was studied (D39)"
        ),
        "risk": cfg.risk.model_dump(mode="json"),
        "time_guards": cfg.time_guards.model_dump(mode="json"),
        "pricing_notes": dict(pricer.notes),
        "half_spread": cm_half(cfg) if half_spread is None else half_spread,
        "data_coverage": coverage(views["NIFTY"], days, pricer, hist),
    }
    meta["paper_combined"] = combined(out, float(cfg.risk.capital_inr))
    if hist.chain is not None:
        hist.chain.close()
    return out, meta


def cm_half(cfg: PlatformConfig) -> float:
    return float(cfg.research.costs["NIFTY"].half_spread_points)


@dataclass
class HistoryInputs:
    dhan: Any = None  # the trusted option history (DhanOptions), else None
    day0: Any = None  # the Day0 store (next week's candles on expiry days), else None
    chain: Any = None  # HistoryChains over both
    volume: dict[int, float] | None = None  # near-the-money option volume per minute


def history_inputs(cfg: PlatformConfig) -> HistoryInputs:
    """The 5-year inputs (D145), present only where the option history is trusted (the
    server and the laptop after the nightly sync; the Day0 store on the laptop)."""
    from app.research import day0_options as d0
    from app.research import dhan_options as dh
    from app.research.backtest import _dhan_store
    from app.research.history_chain import HistoryChains
    from app.research.miner.data import option_volume

    dhan = _dhan_store(cfg)
    if dhan is None:
        return HistoryInputs()
    day0 = d0.open_day0()
    chain = HistoryChains(dh.DB_PATH, d0.DB_PATH if day0 is not None else None, dhan.expiries())
    vol = option_volume(dh.DB_PATH, REPO_ROOT / "data" / "miner" / "option_volume.json.gz")
    return HistoryInputs(dhan, day0, chain, vol or None)


def coverage(
    views: Sequence[tuple[Any, bool]], days: Sequence[dt.date], pricer: Any, hist: HistoryInputs
) -> dict[str, Any]:
    """What the run's data held, for the report (D145): futures volume vs the options'
    stand-in, previous-day VIX, chain history and next week's prices on expiry days."""
    in_run = set(days)
    fut = opt = none = 0
    vix_days: set[dt.date] = set()
    seen: set[dt.date] = set()
    for v, _ in views:
        d = to_ist(v.bar.ts).date()
        if d not in in_run:
            continue
        if v.futures_bar is not None:
            fut += 1
        elif v.option_volume:
            opt += 1
        else:
            none += 1
        if d not in seen:
            seen.add(d)
            if v.vix_prior_close is not None:
                vix_days.add(d)
    out: dict[str, Any] = {
        "minutes_with_futures_volume": fut,
        "minutes_with_option_volume_stand_in": opt,
        "minutes_without_volume": none,
        "days_with_previous_day_vix": len(vix_days),
        "days_without_previous_day_vix": len(in_run) - len(vix_days),
    }
    if hist.chain is not None:
        exp = set(hist.dhan.expiries())
        expiry_days = [d for d in days if d in exp]
        out["chain_from_option_history"] = True
        out["expiry_days"] = len(expiry_days)
        out["expiry_days_with_next_week_prices"] = sum(
            1 for d in expiry_days if d in pricer.day0_days
        )
        out["expiry_days_not_traded"] = sum(
            1 for d in expiry_days if pricer.day0_blocked("NIFTY", d)
        )
        out["days_with_chain"] = sum(1 for d in days if hist.chain.contract(d) is not None)
    else:
        out["chain_from_option_history"] = False
    return out


def ranked(results: Sequence[StratResult]) -> list[StratResult]:
    order = {
        "Candidate": 0,
        "Marginal": 1,
        "Unstable": 2,
        "Collapsed": 3,
        "Reject": 4,
        "Not enough trades": 5,
    }
    return sorted(results, key=lambda r: (order.get(r.verdict, 9), -(r.score or -1e9)))


def combined(
    results: Sequence[StratResult], capital: float, bucket: str = "paper"
) -> dict[str, Any]:
    """The strategies of one bucket run TOGETHER, 1 lot each, every trade taken (as the
    paper engine runs them with `positions_per_underlying: one_per_strategy`, before its
    shared limits). Answers: how much would they make together, what is the worst day and
    the worst losing stretch, how much premium is tied up at once, and what capital keeps
    those within the risk limits (2% a trade, 5% a day, 10% drawdown, 40% premium)."""
    picked = [r for r in results if r.sdef.bucket == bucket]
    trades = [t for r in picked for t in r.trades if leg_of(t) is not None]
    if not trades:
        return {}
    day: dict[str, float] = defaultdict(float)
    for t in trades:
        day[to_ist(t.entry_at).date().isoformat()] += leg_of(t).net_1lot
    seq = [day[d] for d in sorted(day)]
    dd = max_drawdown(seq)
    # premium tied up at once: sweep entries/exits in time order
    events: list[tuple[dt.datetime, float]] = []
    for t in trades:
        leg = leg_of(t)
        cost = leg.entry_premium * leg.lot_size
        events.append((t.entry_at, cost))
        events.append((t.exit_at or t.entry_at, -cost))
    open_now = peak = 0.0
    n_open = n_peak = 0
    for _, c in sorted(events, key=lambda e: (e[0], e[1] > 0)):  # exits before entries
        open_now += c
        n_open += 1 if c > 0 else -1
        peak, n_peak = max(peak, open_now), max(n_peak, n_open)
    lot_risk = sorted(
        abs(t.entry - t.stop) * 0.5 * leg_of(t).lot_size for t in trades
    )  # ~ATM delta 0.5
    p95 = lot_risk[int(0.95 * (len(lot_risk) - 1))]
    worst = min(seq)
    need = {
        "2% per trade (95th percentile trade)": p95 / 0.02,
        "worst day within 5%": -worst / 0.05 if worst < 0 else 0.0,
        "worst drawdown within 10%": dd / 0.10,
        "premium at once within 40%": peak / 0.40,
    }
    return {
        "strategies": len(picked),
        "trades": len(trades),
        "days_traded": len(seq),
        "net": round(sum(seq), 2),
        "winning_days": sum(1 for x in seq if x > 0),
        "losing_days": sum(1 for x in seq if x < 0),
        "worst_day": round(worst, 2),
        "best_day": round(max(seq), 2),
        "max_drawdown": round(dd, 2),
        "max_positions_at_once": n_peak,
        "max_premium_at_once": round(peak, 2),
        "capital_needed": round(max(need.values()), -4),
        "capital_by_rule": {k: round(v, -3) for k, v in need.items()},
        "capital_configured": capital,
    }
