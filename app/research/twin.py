"""Twin test: the live engine and the backtester trade the same history; every difference
is reported (the backtester and the engine were written separately, so a difference is a
bug in one of them, or a rule that differs between them on purpose and should be known).

    python -m app.tools.twin --from 2026-08-03 --to 2026-12-03

How the live engine is driven (the same `TradingEngine` the server runs, in PAPER):
  * every stored 1-minute NIFTY candle becomes a stream of index ticks: the open, then
    the nearer extreme, the other extreme and the close, with ticks every `step` index
    points in between, at their exchange times inside the minute; the engine's own
    candle builder rebuilds the candle from them
  * the near-month future gets two ticks a minute carrying its cumulative volume, so the
    engine's futures candle has the stored volume; India VIX one tick a minute
  * option quotes come from the backtester's option model (Black-Scholes, IV from India
    VIX at the first quote of the contract that day, half-spread + slippage either side),
    so an entry at the ask and an exit at the bid cost what the backtest charges
  * each morning: a new instrument master (expiries from the recorded masters, else the
    expiry calendar), new order tags, paper books compacted, a tripped loss-streak
    breaker reset (the backtest assumes the trader resets it the next day)
  * the engine timer runs a few times a minute (candle close + 2.5 s, fills, reprices)

The comparison uses each strategy's SHADOW book (every signal of its own, no shared
limits) against the backtester's book for that strategy. Every trade is matched on
(strategy, entry minute, direction); differences are explained with the engine's signal
record (why it blocked) and the backtester's rejection log (why it skipped).
"""

from __future__ import annotations

import datetime as dt
import itertools
import math
import os
import tempfile
from collections import Counter, defaultdict
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from pathlib import Path
from typing import Any

from sqlalchemy import event, select, update
from sqlalchemy.orm import Session

from app.adapters.base import InstrumentInfo, TickData
from app.adapters.fyers.symbols import SymbolMap
from app.brokers.paper import Depth, PaperBroker, PaperConfig
from app.config.loader import REPO_ROOT, trade_config_hash
from app.config.schema import PlatformConfig
from app.core.ratelimit import RateLimiter
from app.core.timeutil import IST, to_ist
from app.core.types import InstrumentKey, OptionType
from app.data.bars import Bar
from app.engine.alerts import AlertBus
from app.engine.engine import Health, LivePos, Slot, TradingEngine
from app.engine.reconcile import TagSource
from app.research.backtest import (
    BookSpec,
    Pricer,
    Trade,
    build_views,
    roll_reset_days,
    simulate,
)
from app.research.contracts import ExpiryCalendar, Spec, load_specs
from app.research.costs import ChargesTable
from app.research.dataset import Dataset
from app.research.options import bs_price, years_to_expiry
from app.strategies.base import MarketView
from app.strategies.registry import get_plugin

D = Decimal
S = dt.timedelta(seconds=1)
M = dt.timedelta(minutes=1)
U = "NIFTY"
TIMERS_S = (2.5, 3.0, 6.0, 10.0, 20.0, 30.0, 40.0, 50.0)  # engine timer, seconds into a minute


# ---------------------------------------------------------------- results
@dataclass
class TwinTrade:
    strategy: str
    direction: str  # LONG_CE / LONG_PE
    entry_minute: dt.datetime  # start of the 1-minute candle the entry happened in (UTC)
    exit_minute: dt.datetime | None
    exit_class: str  # STOP / TARGET / SQUARE_OFF / BACKSTOP / OTHER
    exit_detail: str
    strike: float | None
    expiry: str | None
    entry_premium: float | None
    exit_premium: float | None
    net_1lot: float | None
    entry_index: float | None
    exit_index: float | None

    def row(self) -> dict[str, Any]:
        d = asdict(self)
        for k in ("entry_minute", "exit_minute"):
            v = d[k]
            d[k] = None if v is None else to_ist(v).strftime("%Y-%m-%d %H:%M")
        return d


@dataclass
class Diff:
    kind: str  # MATCH / MATCH_DIFFERS / ENGINE_ONLY / BACKTEST_ONLY
    strategy: str
    day: str
    category: str  # a short, countable reason
    detail: str
    engine: TwinTrade | None = None
    backtest: TwinTrade | None = None

    def row(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "strategy": self.strategy,
            "day": self.day,
            "category": self.category,
            "detail": self.detail,
            "engine": self.engine.row() if self.engine else None,
            "backtest": self.backtest.row() if self.backtest else None,
        }


@dataclass
class TwinReport:
    date_from: dt.date
    date_to: dt.date
    days: int
    strategies: list[str]
    per_strategy: dict[str, dict[str, Any]]
    diffs: list[Diff]
    categories: Counter[str]
    portfolio: dict[str, Any]
    engine_alerts: dict[str, int]
    elapsed_s: float = 0.0
    notes: list[str] = field(default_factory=list)

    @property
    def matched(self) -> int:
        return sum(1 for d in self.diffs if d.kind == "MATCH")

    @property
    def problems(self) -> list[Diff]:
        return [d for d in self.diffs if d.kind != "MATCH"]

    def summary(self) -> dict[str, Any]:
        n = len(self.diffs)
        return {
            "from": str(self.date_from),
            "to": str(self.date_to),
            "trading_days": self.days,
            "strategies": len(self.strategies),
            "compared": n,
            "matched": self.matched,
            "match_pct": round(100 * self.matched / n, 1) if n else None,
            "kinds": dict(Counter(d.kind for d in self.diffs)),
            "categories": dict(self.categories.most_common()),
            "engine_alerts": self.engine_alerts,
            "portfolio": self.portfolio,
            "elapsed_s": round(self.elapsed_s, 1),
            "notes": self.notes,
        }


# ---------------------------------------------------------------- option quotes
def _tick_up(x: float, tick: Decimal) -> Decimal:
    return (D(str(x)) / tick).to_integral_value(ROUND_CEILING) * tick


def _tick_down(x: float, tick: Decimal) -> Decimal:
    return (D(str(x)) / tick).to_integral_value(ROUND_FLOOR) * tick


class OptionModel:
    """The backtester's option model (`Pricer.legs`) as a live quote stream: price from
    Black-Scholes with IV from India VIX, the ask = price + half-spread + slippage, the
    bid = price - the same. IV is fixed per contract per day at its first quote, as the
    backtest fixes it per trade at the entry."""

    def __init__(self, cfg: PlatformConfig, ds: Dataset, underlying: str = U) -> None:
        rc = cfg.research
        cm = rc.costs[underlying]
        self.extra = cm.half_spread_points + rc.slippage_ticks_per_side * rc.option_tick
        self.iv_vs_vix, self.r = cm.iv_vs_vix, rc.risk_free_rate
        self.tick = D(str(rc.option_tick))
        self.ds = ds
        self._iv: dict[tuple[InstrumentKey, dt.date], float] = {}

    def iv(self, key: InstrumentKey, now: dt.datetime) -> float | None:
        k = (key, to_ist(now).date())
        v = self._iv.get(k)
        if v is None:
            vix = self.ds.vix_at(now)
            if vix is None:
                return None
            v = self._iv[k] = vix / 100 * self.iv_vs_vix
        return v

    def depth(self, key: InstrumentKey, spot: float, now: dt.datetime) -> Depth | None:
        if key.strike is None or key.expiry is None or key.option_type is None:
            return None
        iv = self.iv(key, now)
        if iv is None:
            return None
        call = key.option_type is OptionType.CE
        p = bs_price(spot, float(key.strike), years_to_expiry(now, key.expiry), iv, self.r, call)
        ask = _tick_up(p + self.extra, self.tick)
        bid = max(self.tick, _tick_down(p - self.extra, self.tick))
        ltp = max(self.tick, _tick_down(p, self.tick))
        return Depth(bid, ask, 1_000_000, 1_000_000, ltp, now)


# ---------------------------------------------------------------- instrument master
def day_master(
    ds: Dataset, spec: Spec, cal: ExpiryCalendar, d: dt.date, low: float, high: float
) -> SymbolMap:
    """The option master the engine would download that morning: the recorded expiries
    for the day if a master was saved, else the next three weeklies from the calendar."""
    rec = [e for e in ds.recorded_expiries.get((U, d), []) if e >= d]
    if rec:
        exps = sorted(set(rec))[:3]
    else:
        e1 = cal.next_weekly(d)
        e2 = cal.next_weekly(e1 + dt.timedelta(days=1))
        e3 = cal.next_weekly(e2 + dt.timedelta(days=1))
        exps = [e1, e2, e3]
    step = spec.strike_interval
    k0 = int(math.floor((low - 1500) / step) * step)
    k1 = int(math.ceil((high + 1500) / step) * step)
    infos = []
    for e in exps:
        lot, _ = spec.lot_size(d)
        k = k0
        while k <= k1:
            for ot in (OptionType.CE, OptionType.PE):
                key = InstrumentKey.option(U, e, k, ot)
                infos.append(
                    InstrumentInfo(
                        key=key,
                        broker_symbol=f"TWIN:{U}{e:%y%m%d}{k}{ot.value}",
                        broker_token=None,
                        lot_size=lot,
                        tick_size=D("0.05"),
                    )
                )
            k += int(step)
    return SymbolMap(infos)


# ---------------------------------------------------------------- tick path
def path(b: Bar, step: float) -> list[tuple[float, float]]:
    """(seconds into the minute, price): open at 0.5 s; then the nearer extreme, the
    other one and the close between 4 s and 58 s, every `step` points."""
    if b.close >= b.open:
        legs = [b.open, b.low, b.high, b.close]
    else:
        legs = [b.open, b.high, b.low, b.close]
    pts: list[float] = [b.open]
    for a, z in itertools.pairwise(legs):
        n = max(1, math.ceil(abs(z - a) / step)) if z != a else 0
        for i in range(1, n + 1):
            pts.append(round(a + (z - a) * i / n, 2))
    if len(pts) == 1:
        pts.append(b.close)
    out = [(0.5, pts[0])]
    rest = pts[1:]
    span = 54.0 / max(1, len(rest))
    out += [(4.0 + i * span, p) for i, p in enumerate(rest)]
    return out


# ---------------------------------------------------------------- the engine side
class TwinEngine(TradingEngine):
    """The real engine, with a log of why each position exited and the index at its
    entry and exit (the database does not keep those), and a slower heartbeat."""

    def __init__(self, *a: Any, **k: Any) -> None:
        super().__init__(*a, **k)
        self.exit_log: dict[str, tuple[str, dt.datetime, float]] = {}
        self.entry_spot: dict[str, float] = {}

    async def _exit(self, p: LivePos, reason: str) -> None:
        if p.uid not in self.exit_log:
            self.exit_log[p.uid] = (reason, self.now(), self.spot.get(p.signal.underlying, 0.0))
        await super()._exit(p, reason)

    async def _open(self, book: str, *a: Any, **k: Any) -> None:
        before = set(self.positions)
        await super()._open(book, *a, **k)
        for uid in set(self.positions) - before:
            u = self.positions[uid].signal.underlying
            self.entry_spot[uid] = self.spot.get(u, 0.0)

    def _heartbeat(self, now: dt.datetime) -> None:
        if self._last_heartbeat and (now - self._last_heartbeat).total_seconds() < 300:
            return
        super()._heartbeat(now)


def _exit_class(reason: str) -> str:
    r = reason.lower()
    if "square" in r:
        return "SQUARE_OFF"
    if "target" in r:
        return "TARGET"
    if "stop" in r:
        return "STOP"
    if "backstop" in r or "broker" in r:
        return "BACKSTOP"
    return "OTHER"


def _bt_exit(t: Trade) -> tuple[str, dt.datetime | None]:
    r = t.exit_reason
    cls = {
        "STOP": "STOP",
        "STOP_GAP": "STOP",
        "TARGET": "TARGET",
        "SQUARE_OFF": "SQUARE_OFF",
    }.get(r, "OTHER")
    if t.exit_at is None:
        return cls, None
    # the candle the exit happened in: STOP/TARGET/EOD exits are stamped at its end
    m = t.exit_at - M if r in ("STOP", "TARGET", "EOD_DATA", "END_OF_DATA") else t.exit_at
    return cls, m


def _floor_min(x: dt.datetime) -> dt.datetime:
    return x.replace(second=0, microsecond=0)


@dataclass
class _Ctx:
    cfg: PlatformConfig
    ds: Dataset
    a: dt.date
    b: dt.date
    sids: list[str]
    work: Path
    step: float
    progress: Callable[[str], None]


async def _run_engine(c: _Ctx, views: list[tuple[MarketView, bool]]) -> tuple[Any, TwinEngine]:
    """Every day of [a, b] through the real engine. Returns (db, engine)."""
    from alembic.config import Config

    import app.strategies.lab_live
    import app.strategies.plugins  # noqa: F401
    from alembic import command
    from app.db.models import RiskState, StrategyRow
    from app.db.seed import sync_strategies_table
    from app.db.session import make_engine

    url = f"sqlite:///{c.work / 'twin.db'}"
    old = os.environ.get("ALGO_DB_URL")
    os.environ["ALGO_DB_URL"] = url
    try:
        acfg = Config(str(REPO_ROOT / "alembic.ini"))
        acfg.set_main_option("script_location", str(REPO_ROOT / "alembic"))
        command.upgrade(acfg, "head")
    finally:
        if old is None:
            os.environ.pop("ALGO_DB_URL", None)
        else:
            os.environ["ALGO_DB_URL"] = old
    db = make_engine(url)

    @event.listens_for(db, "connect")
    def _fast(dbapi_conn: Any, _r: Any) -> None:  # a scratch database: speed over safety
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA synchronous=OFF")
        cur.close()

    clock = [dt.datetime.combine(c.a, dt.time(9, 0), IST)]

    def now() -> dt.datetime:
        return clock[0]

    with Session(db) as s:
        sync_strategies_table(s, now())
        s.execute(update(StrategyRow).values(active=False))
        s.execute(update(StrategyRow).where(StrategyRow.id.in_(c.sids)).values(active=True))
        s.commit()

    slots = []
    for e in c.cfg.strategies:
        if e.id not in c.sids:
            continue
        cls = get_plugin(e.id)
        assert cls is not None, e.id
        params = c.cfg.strategy_params(e.id)
        w = cls.warmup(params)
        need = max(w.bars.get("1m", 0), w.bars.get("15m", 0) * 15)
        slots.append(Slot(e.id, cls(params, trade_config_hash(c.cfg, e.id)), e, need))

    def paper(book: str, inst: dict[InstrumentKey, InstrumentInfo]) -> PaperBroker:
        return PaperBroker(
            inst,
            now,
            PaperConfig(capital=c.cfg.risk.capital_inr),
            state_path=c.work / "paper" / f"{book.replace(':', '_')}.json",
        )

    model = OptionModel(c.cfg, c.ds)
    spot = [0.0]

    async def quote(key: InstrumentKey) -> Depth | None:
        return model.depth(key, spot[0], now())

    specs = load_specs(REPO_ROOT / "config" / "contracts.yaml")
    ud = c.ds.per_underlying[U]
    cal = ExpiryCalendar(specs[U], ud.trading_days)

    class _History:
        def __init__(self) -> None:
            s1 = c.cfg.strategy_params("ema200_hammer_rvol_oi")
            roll = getattr(s1, "futures_roll_days_before_expiry", 3)
            self.reset = roll_reset_days(ud.trading_days, cal, roll)

        def prior_day(self, underlying: str, d: dt.date) -> Bar | None:
            return ud.prior_day(d)

        def oi_pulse(self, underlying: str, now: dt.datetime) -> Any:
            return None

        def chain_at(self, underlying: str) -> dt.datetime | None:
            return now()

        def chain_series(self, underlying: str, at: dt.datetime) -> Any:
            return None

        def roll_reset(self, underlying: str, d: dt.date) -> bool:
            return d in self.reset

        def vix_prior_close(self, d: dt.date) -> float | None:
            return c.ds.vix_prior_close(d)

    first = c.ds.trading_days[0] if c.ds.trading_days else c.a
    eng = TwinEngine(
        c.cfg,
        db,
        day_master(c.ds, specs[U], cal, first, 20000, 30000),
        now,
        slots,
        AlertBus(db, c.cfg.instance.instance_id, now),
        ChargesTable(REPO_ROOT / "config" / "charges.yaml"),
        "twin",
        paper,
        history=_History(),
        quote_fetch=quote,
        health=Health(data_login=True, clock_drift_ms=0.0),
    )
    eng.events = []  # the backtester knows no event days: compare the logic only
    # simulated paper books need no real-time order pacing (the clock is simulated too)
    eng.paper_limiter = RateLimiter(10**6, 10**9)
    for v, _ in views:
        if to_ist(v.bar.ts).date() < c.a:
            eng.warm_up(v)
    await eng.start()

    by_day: dict[dt.date, list[Bar]] = defaultdict(list)
    for x in ud.bars:
        d = to_ist(x.ts).date()
        if c.a <= d <= c.b:
            by_day[d].append(x)
    fut_cum = [0]
    idx_key, fut_key = InstrumentKey.index(U), InstrumentKey.continuous_future(U)
    vix_key = InstrumentKey.index("INDIAVIX")
    days = sorted(by_day)
    for n, d in enumerate(days):
        c.progress(f"engine day {n + 1}/{len(days)} {d}")
        bars = by_day[d]
        lo, hi = min(x.low for x in bars), max(x.high for x in bars)
        eng.smap = day_master(c.ds, specs[U], cal, d, lo, hi)  # the morning's master
        eng.tags = TagSource(c.cfg.instance.instance_id, d, [])
        for pb in eng.paper.values():
            pb.compact()
        _reset_streak(db, now(), RiskState)
        for b in bars:
            ev: list[tuple[float, int, float]] = [(t, 0, px) for t, px in path(b, c.step)]
            ev += [(t, 1, 0.0) for t in TIMERS_S]
            fut = ud.futures.get(b.ts)
            if fut is not None:
                ev += [(0.6, 2, fut.open), (57.0, 3, fut.close)]
            ev += [(0.7, 4, 0.0)]
            for sec, kind, px in sorted(ev):
                t = b.ts + dt.timedelta(seconds=sec)
                clock[0] = t
                if kind == 0:
                    spot[0] = px
                    await eng.on_tick(
                        TickData(key=idx_key, exchange_ts=t, received_ts=t, ltp=D(str(px)))
                    )
                    for k in {p.key for p in eng.positions.values()}:
                        dp = model.depth(k, px, t)
                        if dp is not None:
                            await eng.on_option_depth(k, dp)
                elif kind == 1:
                    await eng.on_timer()
                elif kind in (2, 3):
                    assert fut is not None
                    cum = fut_cum[0] + (int(fut.volume) if kind == 3 else 0)
                    if kind == 3:
                        fut_cum[0] = cum
                    await eng.on_tick(
                        TickData(
                            key=fut_key,
                            exchange_ts=t,
                            received_ts=t,
                            ltp=D(str(px)),
                            cum_volume=cum,
                        )
                    )
                else:
                    vix = c.ds.vix_at(t)
                    if vix is not None:
                        await eng.on_tick(
                            TickData(key=vix_key, exchange_ts=t, received_ts=t, ltp=D(str(vix)))
                        )
        # after the last candle: close it, then let the day's orders settle
        end = bars[-1].ts + M
        for sec in (2.5, 3.0, 10.0, 70.0):
            clock[0] = end + dt.timedelta(seconds=sec)
            await eng.on_timer()
    return db, eng


def _reset_streak(db: Any, now: dt.datetime, risk_state: Any) -> None:
    """The backtest assumes the trader resets a tripped loss-streak breaker the next
    morning; do that here (only the streak, the loss limits run their course)."""
    with Session(db) as s:
        s.execute(
            update(risk_state)
            .where(risk_state.period == "streak", risk_state.tripped.is_(True))
            .values(tripped=False, consecutive_losses=0, reset_override_at=now)
        )
        s.commit()


def _engine_trades(db: Any, eng: TwinEngine, book_prefix: str) -> list[tuple[str, TwinTrade]]:
    from app.db.models import Trade as TradeRow

    out = []
    with Session(db) as s:
        rows = list(s.scalars(select(TradeRow).where(TradeRow.book.like(f"{book_prefix}%"))))
    lots_of = {k.canonical: i.lot_size for k, i in eng.instruments.items()}
    for r in rows:
        parts = r.instrument_key.split("|")  # OPT|NIFTY|2026-01-06|26000|CE
        ot = parts[4] if len(parts) > 4 else "?"
        lot = lots_of.get(r.instrument_key) or r.qty
        lots = max(1, r.qty // lot) if lot else 1
        reason, at, xspot = eng.exit_log.get(r.position_uid, ("broker backstop", r.exit_at, 0.0))
        out.append(
            (
                r.book,
                TwinTrade(
                    strategy=r.strategy_id or "?",
                    direction="LONG_CE" if ot == "CE" else "LONG_PE",
                    entry_minute=_floor_min(r.entry_at),
                    exit_minute=_floor_min(at),
                    exit_class=_exit_class(reason),
                    exit_detail=reason,
                    strike=float(parts[3]) if len(parts) > 3 else None,
                    expiry=parts[2] if len(parts) > 2 else None,
                    entry_premium=float(r.entry_price),
                    exit_premium=float(r.exit_price),
                    net_1lot=round(float(r.net_pnl) / lots, 2),
                    entry_index=eng.entry_spot.get(r.position_uid),
                    exit_index=xspot or None,
                ),
            )
        )
    return out


def _bt_trades(results: Sequence[Any]) -> list[TwinTrade]:
    out = []
    for res in results:
        for t in res.trades:
            cls, xm = _bt_exit(t)
            leg = t.modeled.get(1.0)
            out.append(
                TwinTrade(
                    strategy=res.spec.strategy_id,
                    direction=t.direction,
                    entry_minute=t.entry_at,
                    exit_minute=xm,
                    exit_class=cls,
                    exit_detail=t.exit_reason,
                    strike=leg.strike if leg else None,
                    expiry=leg.expiry.isoformat() if leg else None,
                    entry_premium=leg.entry_premium if leg else None,
                    exit_premium=leg.exit_premium if leg else None,
                    net_1lot=round(leg.net_1lot, 2) if leg else None,
                    entry_index=t.entry,
                    exit_index=t.exit,
                )
            )
    return out


# ---------------------------------------------------------------- comparison
def compare(
    eng_trades: Sequence[TwinTrade],
    bt_trades: Sequence[TwinTrade],
    engine_signals: dict[tuple[str, dt.datetime], str],
    bt_rejects: dict[tuple[str, dt.datetime], str],
    tol_inr: float = 100.0,
    tol_pct: float = 3.0,
    check_strike: bool = True,
) -> list[Diff]:
    """Match on (strategy, entry minute, direction) and explain every difference.

    `engine_signals`: (strategy, signal time) -> the engine's outcome for that signal.
    `bt_rejects`: (strategy, signal time) -> why the backtester skipped it."""

    def k(t: TwinTrade) -> tuple[str, dt.datetime, str]:
        return (t.strategy, t.entry_minute, t.direction)

    eng = {k(t): t for t in eng_trades}
    bt = {k(t): t for t in bt_trades}
    out: list[Diff] = []
    for key in sorted(set(eng) | set(bt), key=lambda x: (x[1], x[0])):
        e, b = eng.get(key), bt.get(key)
        sid, minute, _ = key
        day = to_ist(minute).date().isoformat()
        if e is not None and b is not None:
            why = []
            if e.exit_class != b.exit_class:
                why.append(f"exit {e.exit_class} vs {b.exit_class}")
            if e.exit_minute and b.exit_minute and abs((e.exit_minute - b.exit_minute) / M) > 1:
                why.append(f"exit {to_ist(e.exit_minute):%H:%M} vs {to_ist(b.exit_minute):%H:%M}")
            if check_strike:
                if e.strike is not None and b.strike is not None and e.strike != b.strike:
                    why.append(f"strike {e.strike:g} vs {b.strike:g}")
                if e.expiry and b.expiry and e.expiry != b.expiry:
                    why.append(f"expiry {e.expiry} vs {b.expiry}")
            if e.net_1lot is not None and b.net_1lot is not None:
                gap = abs(e.net_1lot - b.net_1lot)
                if gap > tol_inr + abs(b.net_1lot) * tol_pct / 100:
                    why.append(f"net ₹{e.net_1lot:+.0f} vs ₹{b.net_1lot:+.0f}")
            if not why:
                out.append(Diff("MATCH", sid, day, "match", "", e, b))
            else:
                cat = _match_category(why)
                out.append(Diff("MATCH_DIFFERS", sid, day, cat, "; ".join(why), e, b))
        elif e is not None:
            sig_at = minute  # signal time = the entry candle's start (signal candle's end)
            why_bt = bt_rejects.get((sid, sig_at))
            cat = f"BACKTEST_SKIPPED:{why_bt}" if why_bt else "BACKTEST_NO_SIGNAL"
            out.append(
                Diff("ENGINE_ONLY", sid, day, cat, why_bt or "the backtester had no signal", e)
            )
        else:
            assert b is not None
            outcome = engine_signals.get((sid, minute))
            cat = "ENGINE_NO_SIGNAL" if outcome is None else "ENGINE_" + _outcome_category(outcome)
            out.append(
                Diff(
                    "BACKTEST_ONLY",
                    sid,
                    day,
                    cat,
                    outcome or "the engine had no signal at that minute",
                    None,
                    b,
                )
            )
    return out


def _match_category(why: list[str]) -> str:
    first = why[0]
    if first.startswith("exit ") and ":" not in first:
        return "EXIT_TYPE_DIFFERS"
    if first.startswith("exit "):
        return "EXIT_TIME_DIFFERS"
    if first.startswith("strike"):
        return "STRIKE_DIFFERS"
    if first.startswith("expiry"):
        return "EXPIRY_DIFFERS"
    return "PNL_DIFFERS"


def _outcome_category(outcome: str) -> str:
    o = outcome.upper()
    for k, v in (
        ("SPREAD", "BLOCKED_SPREAD"),
        ("DEPTH", "BLOCKED_DEPTH"),
        ("NO QUOTE", "BLOCKED_NO_QUOTE"),
        ("NO LIVE QUOTE", "BLOCKED_NO_QUOTE"),
        ("NO NEW ENTRIES AFTER", "BLOCKED_LAST_ENTRY_TIME"),
        ("NO ENTRIES", "BLOCKED_OPENING_TIME"),
        ("GAP", "BLOCKED_CANDLE_GAP"),
        ("EVENT DAY", "BLOCKED_EVENT_DAY"),
        ("COOLDOWN", "BLOCKED_COOLDOWN"),
        ("MAX_TRADES", "BLOCKED_MAX_TRADES"),
        ("ALREADY HAD A POSITION", "BLOCKED_POSITION_OPEN"),
        ("WARM", "BLOCKED_WARM_UP"),
        ("EXPIRY", "BLOCKED_EXPIRY"),
        ("NOT IN TODAY", "BLOCKED_CONTRACT_MISSING"),
        ("PREMIUM", "BLOCKED_SIZE"),
        ("LOT", "BLOCKED_SIZE"),
    ):
        if k in o:
            return v
    if o.startswith("BLOCKED"):
        return "BLOCKED_OTHER"
    return "SIGNAL_NOT_OPENED"


def _engine_signal_outcomes(db: Any) -> dict[tuple[str, dt.datetime], str]:
    """(strategy, signal time) -> the shadow book's fate of that signal."""
    from app.db.models import SignalRow

    out: dict[tuple[str, dt.datetime], str] = {}
    with Session(db) as s:
        for r in s.scalars(select(SignalRow)):
            at = (r.inputs or {}).get("signal_at")
            if not at:
                continue
            ts = dt.datetime.fromisoformat(str(at))
            ck = r.checklist or {}
            shadow = ck.get("shadow")
            if shadow == "OPENED":
                fate = "OPENED"
            elif shadow == "POSITION_OPEN":
                fate = "BLOCKED: shadow book already had a position"
            elif shadow in ("COOLDOWN", "MAX_TRADES_PER_DAY"):
                fate = f"BLOCKED: shadow {shadow.lower()}"
            else:
                fate = r.outcome or "?"
            out[(r.strategy_id, ts.astimezone(dt.UTC))] = fate
    return out


# ---------------------------------------------------------------- the whole run
def run_twin(
    cfg: PlatformConfig,
    ds: Dataset,
    a: dt.date,
    b: dt.date,
    strategy_ids: Sequence[str] | None = None,
    step: float = 2.0,
    work_dir: Path | None = None,
    progress: Callable[[str], None] = lambda s: None,
    keep_spread_check: bool = False,
) -> TwinReport:
    import asyncio
    import time

    import app.strategies.lab_live
    import app.strategies.plugins  # noqa: F401

    t0 = time.monotonic()
    notes: list[str] = []
    if not keep_spread_check:
        # the modelled quote's spread is the backtest's COST assumption (half-spread +
        # slippage), not a real bid-ask spread, so the engine's spread % check would
        # block cheap options on a made-up number: it is switched off here
        cfg = cfg.model_copy(
            update={"contracts": cfg.contracts.model_copy(update={"max_spread_pct": 100.0})}
        )
        notes.append("The option spread check is off (modelled quotes); --keep-spread-check.")
    sids = list(
        strategy_ids
        or [
            e.id
            for e in cfg.strategies
            if (cls := get_plugin(e.id)) is not None and not cls.paper_only  # no test pilot
        ]
    )
    ud = ds.per_underlying[U]
    specs = load_specs(REPO_ROOT / "config" / "contracts.yaml")
    cal = ExpiryCalendar(specs[U], ud.trading_days)
    s1 = cfg.strategy_params("ema200_hammer_rvol_oi")
    views = build_views(
        ud,
        cal,
        getattr(s1, "oi_window_min", 15),
        getattr(s1, "oi_strikes_each_side", 5),
        cfg.freshness.max_chain_age_s,
        getattr(s1, "futures_roll_days_before_expiry", 3),
        vix_prior=ds.vix_prior_close,
    )
    # ---- backtester
    progress("backtester")
    pricer = Pricer(cfg, ds, specs, {U: cal}, ChargesTable(REPO_ROOT / "config" / "charges.yaml"))
    books = []
    for sid in sids:
        cls = get_plugin(sid)
        assert cls is not None, sid
        params = cfg.strategy_params(sid)
        h = trade_config_hash(cfg, sid)
        books.append(BookSpec(sid, sid, _maker(cls, params, h)))
    rej: list[tuple[str, dt.datetime, str]] = []
    results = simulate(cfg, ds, books, {U: views}, pricer, a, b, reject_log=rej)
    bt_rejects = {(bk, at): why for bk, at, why in rej}
    bt = _bt_trades(results)
    # ---- engine
    tmp = tempfile.TemporaryDirectory() if work_dir is None else None
    work = Path(tmp.name) if tmp is not None else work_dir
    assert work is not None
    try:
        ctx = _Ctx(cfg, ds, a, b, sids, work, step, progress)
        db, eng = asyncio.run(_run_engine(ctx, views))
        eng_all = _engine_trades(db, eng, "")
        shadow = [t for book, t in eng_all if book.startswith("SHADOW:")]
        port = [t for book, t in eng_all if book == "PAPER"]
        outcomes = _engine_signal_outcomes(db)
        alerts = _alert_counts(db)
        decisions = _portfolio_decisions(db)
    finally:
        if tmp is not None:
            tmp.cleanup()
    diffs = compare(shadow, bt, outcomes, bt_rejects)
    per: dict[str, dict[str, Any]] = {}
    for sid in sids:
        mine = [x for x in diffs if x.strategy == sid]
        e_net = sum(x.engine.net_1lot or 0 for x in mine if x.engine)
        b_net = sum(x.backtest.net_1lot or 0 for x in mine if x.backtest)
        per[sid] = {
            "engine_trades": sum(1 for x in mine if x.engine),
            "backtest_trades": sum(1 for x in mine if x.backtest),
            "matched": sum(1 for x in mine if x.kind == "MATCH"),
            "engine_net": round(e_net, 2),
            "backtest_net": round(b_net, 2),
        }
    pdays: dict[str, float] = defaultdict(float)
    for t in port:
        pdays[to_ist(t.entry_minute).date().isoformat()] += t.net_1lot or 0
    portfolio = {
        "trades": len(port),
        "net_1lot_each": round(sum(t.net_1lot or 0 for t in port), 2),
        "days_traded": len(pdays),
        "worst_day": round(min(pdays.values()), 2) if pdays else None,
        "best_day": round(max(pdays.values()), 2) if pdays else None,
        "signals_by_outcome": decisions,
    }
    rep = TwinReport(
        a,
        b,
        len([d for d in ud.trading_days if a <= d <= b]),
        sids,
        per,
        diffs,
        Counter(d.category for d in diffs if d.kind != "MATCH"),
        portfolio,
        alerts,
    )
    rep.elapsed_s = time.monotonic() - t0
    rep.notes = [
        *notes,
        "Ticks are rebuilt from 1-minute candles (open, nearer extreme, other extreme, "
        "close): when a candle reaches both the stop and the target, the backtest "
        "assumes the stop came first and the engine follows that path, so some "
        "EXIT_TYPE_DIFFERS rows are this assumption, not a bug.",
        "Option prices are the backtest's model, not recorded quotes: this test checks "
        "the logic (signals, entries, exits, limits), not the option model itself.",
    ]
    return rep


def _maker(cls: Any, params: Any, h: str) -> Callable[[], Any]:
    return lambda: cls(params, h)


def _alert_counts(db: Any) -> dict[str, int]:
    from app.db.models import EventLog

    c: Counter[str] = Counter()
    with Session(db) as s:
        for r in s.scalars(select(EventLog).where(EventLog.severity.in_(("warn", "critical")))):
            c[f"{r.severity} {r.category}: {(r.message or '')[:90]}"] += 1
    return dict(c.most_common(40))


def _portfolio_decisions(db: Any) -> dict[str, int]:
    import re

    from app.db.models import SignalRow

    c: Counter[str] = Counter()
    with Session(db) as s:
        for r in s.scalars(select(SignalRow)):
            o = re.sub(r"[-+]?\d[\d.,%]*", "#", r.outcome or "?")  # group by kind
            c[o[:70]] += 1
    return dict(c.most_common())


def write_report(rep: TwinReport, out_dir: Path) -> tuple[Path, Path]:
    """JSON (everything) and CSV (one row per difference) under out_dir."""
    import csv
    import json

    out_dir.mkdir(parents=True, exist_ok=True)
    stem = f"twin_{rep.date_from}_{rep.date_to}"
    j = out_dir / f"{stem}.json"
    j.write_text(
        json.dumps(
            {
                "summary": rep.summary(),
                "per_strategy": rep.per_strategy,
                "differences": [d.row() for d in rep.problems],
            },
            indent=1,
            default=str,
        ),
        encoding="utf-8",
    )
    cpath = out_dir / f"{stem}.csv"
    with cpath.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(
            [
                "kind",
                "category",
                "strategy",
                "day",
                "detail",
                "engine entry",
                "engine exit",
                "engine exit why",
                "engine net",
                "backtest entry",
                "backtest exit",
                "backtest exit why",
                "backtest net",
            ]
        )
        for d in rep.problems:
            e = d.engine.row() if d.engine else {}
            b = d.backtest.row() if d.backtest else {}
            w.writerow(
                [
                    d.kind,
                    d.category,
                    d.strategy,
                    d.day,
                    d.detail,
                    e.get("entry_minute"),
                    e.get("exit_minute"),
                    e.get("exit_detail"),
                    e.get("net_1lot"),
                    b.get("entry_minute"),
                    b.get("exit_minute"),
                    b.get("exit_detail"),
                    b.get("net_1lot"),
                ]
            )
    return j, cpath
