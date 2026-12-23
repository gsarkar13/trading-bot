"""The trading engine (brief sections 6, 9, 12, 13): one loop for PAPER, SEMI and LIVE.

Per completed 1-minute index candle:
  1. open positions: the strategy's `exit_logic` (trailing, its own exits)
  2. every strategy, in priority order, may emit signals
  3. each signal goes through the checks below and, if it passes, becomes a
     `PositionMachine` driven by an `OrderRouter` on the right broker

Books (proposal P1, D26):
  * `SHADOW:<strategy>` - unconstrained paper book per strategy: takes every one of its
    own signals that passes the time guards, data gate, contract and sizing checks. The
    strategy gate (40 paper trades etc.) is computed from it.
  * `PAPER` or `REAL` - the portfolio book that would really trade. Shared daily trade
    slots and concurrency limits, one position per underlying, breakers, cooldown; when
    two strategies want the same slot the lower priority one is `SUPERSEDED`.
    Its mode comes from `resolve_mode` (invariant 10); PAPER positions go to the paper
    broker, SEMI to the trader's task list, LIVE to the execution broker.

Safety rules enforced here:
  * inv 6  fail closed: no new entry on stale ticks/chain, a candle gap, unmapped
           instrument, expired token, clock drift or unfinished warm-up
  * inv 7  restart: reconcile with the broker, protect or flatten anything unmanaged
  * inv 8  breakers per book, persistent
  * inv 9  AI is advisory only: nothing here waits for it (P2.5 adds a side channel)
  * inv 11 flatten-all works from any state and stops new entries
  * inv 13 time guards and the 15:10 square-off
  * inv 14 a LIVE strategy that loses LIVE mid-session takes no new entries (alert)
  * inv 16 foreign orders in the book stop new entries
"""

from __future__ import annotations

import contextlib
import datetime as dt
import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, ClassVar, Protocol

from pydantic import BaseModel
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from app.adapters.base import (
    AuthExpiredError,
    BaseExecutionBroker,
    BrokerOrder,
    InstrumentInfo,
    TickData,
)
from app.adapters.fyers.symbols import SymbolMap
from app.brokers.paper import Depth, PaperBroker
from app.brokers.poller import OrderPoller
from app.brokers.semi import SemiBroker, semi_mechanics
from app.config.schema import PlatformConfig, RiskConfig, StrategyEntry
from app.core.ratelimit import RateLimiter
from app.core.timeutil import in_session, to_ist
from app.core.types import (
    GateStatus,
    InstrumentKey,
    Mode,
    OrderType,
    PositionState,
    Product,
    Segment,
)
from app.data.bars import Bar
from app.data.candle_builder import CandleBuilder
from app.db.models import Position as PositionRow
from app.db.models import SignalRow, StrategyRow
from app.engine.alerts import AlertBus
from app.engine.arming import Arming
from app.engine.contracts import (
    backstop_trigger,
    choose_contract,
    estimate_delta,
    liquidity_block,
)
from app.engine.events import Event, event_block, load_events
from app.engine.instance import foreign_orders, heartbeat
from app.engine.modes import ModeInputs, live_loss_action, resolve_mode
from app.engine.oms import Alert, PositionMachine, Quote
from app.engine.reconcile import TagSource, reconcile, used_tags
from app.engine.risk import (
    Breakers,
    DataHealth,
    data_block_reasons,
    entry_block_reason,
    must_square_off,
)
from app.engine.router import OrderRouter
from app.engine.sizing import SizeResult, size_lots
from app.engine.store import DbOrderStore, PositionMeta
from app.research.costs import ChargesTable
from app.strategies.base import (
    DataNeeds,
    ExitDecision,
    MarketView,
    OIPulse,
    OpenPosition,
    Signal,
    StrategyPlugin,
    WarmupRequirement,
)

log = logging.getLogger(__name__)
M = dt.timedelta(minutes=1)
LONG = ("LONG_CE", "LONG")


# ---------------------------------------------------------------- inputs
@dataclass
class Health:
    """Set by the runtime (login, NTP, static-IP checks); read on every entry."""

    data_login: bool = False  # today's data-broker login is valid
    exec_login: bool = False  # execution-broker login is valid
    static_ip_ok: bool = False
    clock_drift_ms: float | None = None
    instruments_mapped: bool = True


class History(Protocol):
    def prior_day(self, underlying: str, d: dt.date) -> Bar | None: ...
    def oi_pulse(self, underlying: str, now: dt.datetime) -> OIPulse | None: ...
    def chain_at(self, underlying: str) -> dt.datetime | None: ...
    def chain_series(self, underlying: str, now: dt.datetime) -> Any: ...
    def roll_reset(self, underlying: str, d: dt.date) -> bool: ...
    def vix_prior_close(self, d: dt.date) -> float | None: ...


class NoHistory:
    def prior_day(self, underlying: str, d: dt.date) -> Bar | None:
        return None

    def oi_pulse(self, underlying: str, now: dt.datetime) -> OIPulse | None:
        return None

    def chain_at(self, underlying: str) -> dt.datetime | None:
        return None

    def chain_series(self, underlying: str, now: dt.datetime) -> Any:
        return None

    def roll_reset(self, underlying: str, d: dt.date) -> bool:
        return False

    def vix_prior_close(self, d: dt.date) -> float | None:
        return None


QuoteFetch = Callable[[InstrumentKey], Awaitable[Depth | None]]


@dataclass
class Slot:
    """One strategy plugin as the engine runs it."""

    id: str
    plugin: StrategyPlugin
    entry: StrategyEntry
    warm_1m: int  # 1-minute bars needed before signals count (invariant 6)
    seen: int = 0
    was_live: bool = False
    live_lost: bool = False


@dataclass
class LivePos:
    uid: str
    book: str
    mode: Mode
    slot: Slot
    signal: Signal
    key: InstrumentKey
    router: OrderRouter
    machine: PositionMachine
    stop: float
    target: float | None
    entry_underlying: float
    initial_risk: float
    opened_at: dt.datetime
    product: Product = Product.MIS
    exit_sent: bool = False
    overrides: list[dict[str, object]] = field(default_factory=list)
    announced: bool = False  # the "opened" message went out (on the first fill)
    exit_reason: str = ""
    quote_bid: Decimal | None = None  # the option quote when the entry was decided
    quote_ask: Decimal | None = None
    exit_bid: Decimal | None = None  # the bid when the exit was asked for

    @property
    def long(self) -> bool:
        return self.signal.direction in LONG


@dataclass
class Decision:
    book: str
    outcome: str  # OPENED / BLOCKED / SUPERSEDED / SKIPPED_* ...
    detail: str = ""


@dataclass
class EngineState:
    halted: str | None = None  # entries stopped (flatten-all, foreign orders, ...)
    signals: int = 0
    decisions: list[Decision] = field(default_factory=list)


class _NoParams(BaseModel):
    pass


class _Unmanaged(StrategyPlugin):
    """Placeholder for a position found at restart that no strategy owns (or whose
    strategy is gone): no signals, no exits of its own. Square-off, breakers and the
    broker-side stop still apply."""

    id: ClassVar[str] = "unmanaged"
    segment: ClassVar[Segment] = Segment.OPTIONS
    params_model: ClassVar[type[BaseModel]] = _NoParams

    @classmethod
    def data_needs(cls, params: BaseModel) -> DataNeeds:
        return DataNeeds(timeframes=("1m",))

    @classmethod
    def warmup(cls, params: BaseModel) -> WarmupRequirement:
        return WarmupRequirement(bars={})

    def on_candle(self, timeframe: str, view: MarketView) -> list[Signal]:
        return []

    def exit_logic(self, position: OpenPosition, view: MarketView) -> ExitDecision:
        return ExitDecision(action="HOLD")


UNMANAGED_SLOT = Slot(
    "unmanaged", _Unmanaged(_NoParams(), "none"), StrategyEntry(id="unmanaged"), 0
)


def shadow_book(sid: str) -> str:
    return f"SHADOW:{sid}"


TEST_BOOK = "TEST"  # the test pilot's book (D89)


def virtual_book(book: str) -> bool:
    """Books that never touch money or the shared limits: shadow books and TEST."""
    return book.startswith("SHADOW:") or book == TEST_BOOK


# ---------------------------------------------------------------- the engine
class TradingEngine:
    def __init__(
        self,
        cfg: PlatformConfig,
        db: Engine,
        smap: SymbolMap,
        now: Callable[[], dt.datetime],
        slots: list[Slot],
        alerts: AlertBus,
        charges: ChargesTable,
        process_id: str,
        paper_factory: Callable[[str, dict[InstrumentKey, InstrumentInfo]], PaperBroker],
        semi: SemiBroker | None = None,
        live: BaseExecutionBroker | None = None,
        history: History | None = None,
        quote_fetch: QuoteFetch | None = None,
        subscribe: Callable[[InstrumentKey], None] | None = None,
        health: Health | None = None,
        on_signal: Callable[[str, dict[str, object]], None] | None = None,
    ) -> None:
        self.cfg, self.db, self.smap, self.now = cfg, db, smap, now
        self.slots = slots
        self.alerts, self.charges, self.process_id = alerts, charges, process_id
        self.paper_factory, self.semi, self.live = paper_factory, semi, live
        self.history: History = history or NoHistory()
        # D165: underlyings whose candles reach the strategies; None = all (tests, twin)
        self.strategy_underlyings: set[str] | None = None
        self.quote_fetch, self.subscribe = quote_fetch, subscribe
        self.health = health or Health()
        self.on_signal = on_signal  # AI advisory side channel: fire and forget (inv 9)
        self.order_limiter = RateLimiter(
            cfg.rate_limits.order_ops_per_second, cfg.rate_limits.order_ops_per_minute
        )
        # paper books never reach a broker: a high cap only guards against a runaway loop.
        # (It was the broker's 4/s, which queued simulated orders for real seconds when
        # several strategies signalled on the same candle and skewed paper fills; D91.)
        self.paper_limiter = RateLimiter(50, 3000)
        self.ceiling: Mode = cfg.modes.global_ceiling  # lowered/raised at runtime, <= config
        self.iid = cfg.instance.instance_id
        self.live_poller = OrderPoller(live, self.iid, now) if live is not None else None
        self.state = EngineState()
        self.store = DbOrderStore(db, now)
        self.arming = Arming(db, self.iid, process_id, cfg.time_guards.session_close)
        self.instruments: dict[InstrumentKey, InstrumentInfo] = {}
        self.paper: dict[str, PaperBroker] = {}
        self.routers: dict[str, OrderRouter] = {}
        self.positions: dict[str, LivePos] = {}  # active positions
        self._recent: dict[str, LivePos] = {}  # closed, still in their grace period
        self._booked: dict[str, Decimal] = {}  # net P&L booked per position
        self._step_errors: dict[str, dt.datetime] = {}
        self._adopt_overrides: dict[str, list[dict[str, object]]] = {}
        self.breakers: dict[str, Breakers] = {}
        self.depth: dict[InstrumentKey, Depth] = {}
        # 1-minute candles of traded options for the dashboard (epoch minute -> o,h,l,c)
        self.opt_bars: dict[InstrumentKey, dict[int, list[float]]] = {}
        self.vix: float | None = None
        self.spot: dict[str, float] = {}
        self.last_tick_at: dict[str, dt.datetime] = {}
        self.builders: dict[str, CandleBuilder] = {}
        self.fut_builders: dict[str, CandleBuilder] = {}
        self.fut_bars: dict[str, dict[dt.datetime, Bar]] = {}
        self.last_bar: dict[str, Bar] = {}
        self.gap_until: dict[str, dt.datetime] = {}
        self.last_exit: dict[str, dt.datetime] = {}
        self.taken_this_candle: dict[tuple[str, dt.datetime], str] = {}
        self._shadow_trades: dict[tuple[str, dt.date], int] = {}  # (book, day) -> entries
        self._last_foreign_check: dt.datetime | None = None
        self._last_heartbeat: dt.datetime | None = None
        self.tags = TagSource(self.iid, to_ist(now()).date())
        self.events: list[Event] = load_events()  # big-event days: no new entries (D95)

    # ------------------------------------------------------------ brokers and books
    def _info(self, key: InstrumentKey) -> InstrumentInfo:
        info = self.instruments.get(key)
        if info is None:
            info = self.smap.info(key)
            self.instruments[key] = info
        return info

    def _paper_for(self, book: str) -> PaperBroker:
        b = self.paper.get(book)
        if b is None:
            b = self.paper_factory(book, self.instruments)
            self.paper[book] = b
            for k, d in self.depth.items():  # a new book sees the market it joins
                b.on_market(k, d)
        return b

    def _router(self, book: str, mode: Mode) -> OrderRouter:
        name = f"paper:{book}" if mode is Mode.PAPER else mode.value.lower()
        r = self.routers.get(name)
        if r is None:
            broker: BaseExecutionBroker
            if mode is Mode.PAPER:
                broker = self._paper_for(book)
            elif mode is Mode.SEMI:
                assert self.semi is not None
                broker = self.semi
            else:
                assert self.live is not None
                broker = self.live
            # invariant 12: ONE budget for every real-broker order operation; simulated
            # paper books get their own so they can never eat the real budget
            limiter = self.paper_limiter if mode is Mode.PAPER else self.order_limiter
            r = OrderRouter(broker, self.store, self.now, self._on_machine_alert, limiter)
            self.routers[name] = r
        return r

    def _risk(self, book: str) -> RiskConfig:
        return self.cfg.risk_for(book)

    def _breakers(self, book: str) -> Breakers:
        b = self.breakers.get(book)
        if b is None:
            b = Breakers(self.db, self._risk(book), book, self.iid)
            self.breakers[book] = b
        return b

    def _on_machine_alert(self, a: Alert) -> None:
        self.alerts.emit(a.level, "ORDER", a.message)

    # ------------------------------------------------------------ start-up
    async def start(self) -> None:
        """Reconcile every paper book on disk (and the live broker) before trading."""
        now = self.now()
        books = sorted({b for b in self._stored_paper_books()})
        all_tags: list[str] = []
        brokers: list[BaseExecutionBroker] = [self._paper_for(b) for b in books]
        live_book: list[BrokerOrder] = []
        if self.live is not None:
            try:
                live_book = list(await self.live.order_book())
            except Exception as e:
                self._live_unavailable(f"order book at start: {type(e).__name__}")
        for broker in brokers:
            for o in await broker.order_book():
                if o.client_tag:
                    all_tags.append(o.client_tag)
                if o.key is not None and o.key.tradable:
                    self._info(o.key)  # instruments the books already hold
        all_tags += [o.client_tag for o in live_book if o.client_tag]
        for o in live_book:
            if o.key is not None and o.key.tradable:
                with contextlib.suppress(Exception):
                    self._info(o.key)
        self.tags = TagSource(self.iid, to_ist(now).date(), used_tags(self.db, []) + all_tags)
        for book in books:
            await self._reconcile(book, Mode.PAPER)
            self._paper_for(book).compact()  # yesterday's finished orders: ledger has them
        # PAPER only: yesterday's loss streak does not stop today (D92); REAL stays manual
        was = self._breakers("PAPER").auto_reset_streak(now)
        if was is not None:
            self.alerts.emit(
                "warn",
                "RISK",
                f"PAPER: yesterday's loss-streak stop ({was}) was reset automatically for "
                "today. Paper only; real money always needs your reset.",
            )
        if self.live is not None:
            try:
                await self._reconcile("REAL", Mode.LIVE)
            except Exception as e:
                # never crash-loop the whole engine (recorder, PAPER, dashboard) over the
                # real account: LIVE stays off, broker-side stops still protect
                self._live_unavailable(f"reconcile at start: {type(e).__name__}")
            if self.live_poller is not None:
                self.live_poller.seed(live_book)
            try:  # section 7: positions, holdings AND open orders are fetched at start
                hold = await self.live.holdings()
            except Exception as e:
                hold = []
                self.alerts.emit("warn", "RECONCILE", f"holdings unavailable: {type(e).__name__}")
            if hold:
                self.alerts.emit(
                    "info",
                    "RECONCILE",
                    f"{len(hold)} delivery holding(s) at the "
                    "broker; this build never sells holdings it did not buy",
                )
        if self._stored_open(Mode.SEMI):
            self.alerts.emit(
                "critical",
                "RECONCILE",
                "SEMI positions were open when the engine stopped: check your broker app "
                "and report them on the dashboard; the engine cannot see that account",
            )
        self._heartbeat(now)

    def _stored_paper_books(self) -> list[str]:
        with Session(self.db) as s:
            rows = s.scalars(
                select(PositionRow.book).where(
                    PositionRow.instance_id == self.iid, PositionRow.mode == Mode.PAPER.value
                )
            )
            return list(set(rows))

    def _stored_open(self, mode: Mode) -> bool:
        with Session(self.db) as s:
            return (
                s.scalar(
                    select(PositionRow.id).where(
                        PositionRow.instance_id == self.iid,
                        PositionRow.mode == mode.value,
                        PositionRow.state.notin_(("CLOSED", "REJECTED", "SKIPPED_SIZE")),
                    )
                )
                is not None
            )

    async def _reconcile(self, book: str, mode: Mode) -> None:
        router = self._router(book, mode)
        now = self.now()
        rep = reconcile(
            self.db,
            self.iid,
            await router.broker.order_book(),
            await router.broker.positions(),
            now,
            lambda: f"R{uuid.uuid4().hex[:11]}",
            book=book,
            mode=mode.value,
        )
        for n in rep.notes:  # each is a mismatch with our records: the gate counts them
            self.alerts.emit("critical", "RECONCILE", f"{book}: {n}")
        if rep.foreign:
            self._halt(f"{len(rep.foreign)} order(s) from another instance in the {book} book")
        for o in rep.orphan_orders:
            await router.broker.cancel_order(o.broker_order_id)
        for r in rep.recovered:
            info = self._info(r.key)
            backstop = r.backstop or backstop_trigger(
                r.broker_avg or Decimal(1),
                0.0,
                info.tick_size,
                "pct",
                1.0,
                self.cfg.contracts.backstop_sl_pct_of_premium,
            )
            m = PositionMachine.adopt(
                r.position_uid,
                info.lot_size,
                info.tick_size,
                self.cfg.execution,
                self.tags,
                now,
                r.orders,
                r.broker_long,
                r.broker_avg,
                backstop,
                r.outside_exit_avg,
            )
            if m.closed_outside is not None:
                q, px, assumed = m.closed_outside
                how = "ASSUMED at the stop price (no record of the sale)" if assumed else "at"
                self.alerts.emit(
                    "critical",
                    "RECONCILE",
                    f"{book}: {r.key.canonical} x{q} was sold while the engine was down; "
                    f"booked {how} {px}. Check it against the broker's trade book.",
                )
                self._adopt_overrides[m.position_uid] = [
                    {
                        "at": now.isoformat(),
                        "by": "restart",
                        "what": "closed outside the engine",
                        "price": str(px),
                        "price_assumed": assumed,
                    }
                ]
            if not r.known:
                self.store.open_position(
                    m,
                    r.key.canonical,
                    PositionMeta(
                        self.iid,
                        book,
                        mode.value,
                        router.broker.name,
                        None,
                        None,
                        Product.MIS.value,
                        None,
                        None,
                        None,
                    ),
                    now,
                )
            else:
                self.store.meta[m.position_uid] = PositionMeta(
                    self.iid,
                    r.book or book,
                    mode.value,
                    router.broker.name,
                    r.strategy_id,
                    None,
                    Product.MIS.value,
                    None,
                    None,
                    None,
                )
                self.store.keys[m.position_uid] = r.key.canonical
            for ro in r.orders:  # the database now agrees with the broker
                self.store.save_status(ro.tag, ro.status, ro.filled, "reconciled at restart")
            router.adopt(m, r.key, Product.MIS, r.oids)
            if m.state is PositionState.UNMANAGED:
                self.alerts.emit(
                    "critical",
                    "RECONCILE",
                    f"{book}: {r.key.canonical} x{r.broker_long} held with no working stop "
                    f"after restart: {self.cfg.execution.unmanaged_action}",
                )
                await router.execute(
                    m.position_uid, m.take_over(now, self.cfg.execution.unmanaged_action)
                )
            elif m.state is not PositionState.CLOSED:
                self.alerts.emit(
                    "warn", "RECONCILE", f"{book}: resumed {r.key.canonical} ({m.state.value})"
                )
            self.store.sync_position(m)
            if m.state in (PositionState.CLOSED, PositionState.REJECTED):
                continue  # settled into the ledger by the next timer pass
            # every open recovered position is managed: square-off, breakers, one per
            # underlying, invariant 17 (unknown ones get a placeholder strategy)
            slot = next((s for s in self.slots if s.id == r.strategy_id), None) or UNMANAGED_SLOT
            lv = self._stored_levels(r.position_uid) if r.known else None
            ce = r.key.option_type is not None and r.key.option_type.value == "CE"
            if lv is None:  # no strategy levels: no engine stop/target, broker stop only
                ref, orig_stop, stop, target = 0.0, 0.0, (0.0 if ce else 1e12), None
            else:
                ref, orig_stop, stop, target = lv
            self.positions[m.position_uid] = LivePos(
                m.position_uid,
                r.book or book,
                mode,
                slot,
                Signal(
                    strategy_id=slot.id,
                    underlying=r.key.underlying or "",
                    direction="LONG_CE" if ce else "LONG_PE",
                    at=now,
                    reference_price=Decimal(str(ref)),
                    stop_underlying=Decimal(str(stop)),
                    target_underlying=None if target is None else Decimal(str(target)),
                    checklist={"restored": True},
                    config_hash="restored",
                ),
                r.key,
                router,
                m,
                stop,
                target,
                ref,
                abs(ref - orig_stop),
                now,
            )

    def _stored_levels(self, puid: str) -> tuple[float, float, float, float | None] | None:
        """(entry reference, original stop, current stop, target) from the database."""
        with Session(self.db) as s:
            p = s.scalar(select(PositionRow).where(PositionRow.position_uid == puid))
            if p is None or p.strategy_stop_underlying is None:
                return None
            sig = (
                s.scalar(select(SignalRow).where(SignalRow.signal_uid == p.signal_uid))
                if p.signal_uid
                else None
            )
        stop = float(p.strategy_stop_underlying)
        inp = sig.inputs if sig else {}
        ref = float(str(inp.get("reference", stop)))
        orig = float(str(inp.get("stop", stop)))
        t = p.target_underlying
        return ref, orig, stop, None if t is None else float(t)

    # ------------------------------------------------------------ warm-up
    def warm_up(self, view: MarketView) -> None:
        """Feed one historical candle to every plugin; signals are discarded."""
        for s in self.slots:
            s.plugin.on_candle("1m", view)
            s.seen += 1
        self.last_bar[view.underlying] = view.bar

    def _opt_candle(self, k: InstrumentKey, at: dt.datetime, px: float) -> None:
        """Dashboard only: a light 1-minute candle of an option we trade(d) today."""
        bars = self.opt_bars.get(k)
        if bars is None:
            if len(self.opt_bars) >= 40:  # bounded: drop the option charted longest ago
                self.opt_bars.pop(next(iter(self.opt_bars)))
            bars = self.opt_bars[k] = {}
        m = int(at.timestamp()) // 60 * 60
        b = bars.get(m)
        if b is None:
            bars[m] = [px, px, px, px]
            if len(bars) > 420:
                del bars[min(bars)]
        else:
            b[1], b[2], b[3] = max(b[1], px), min(b[2], px), px

    @staticmethod
    def entry_avg(p: LivePos) -> Decimal | None:
        buys = [o for o in p.machine.orders.values() if o.side.value == "BUY" and o.filled]
        q = sum(o.filled for o in buys)
        if not q:
            return None
        return sum(((o.avg_price or Decimal(0)) * o.filled for o in buys), Decimal(0)) / q

    # ------------------------------------------------------------ market data
    async def on_tick(self, t: TickData) -> None:
        k = t.key
        now = self.now()
        if k.kind == "INDEX":
            u = k.underlying or ""
            if u == "INDIAVIX":
                self.vix = float(t.ltp)
                return
            self.last_tick_at[u] = now
            self.spot[u] = float(t.ltp)
            b = self.builders.setdefault(u, CandleBuilder(self.cfg.freshness.candle_close_grace_s))
            for bar in b.add(t):
                await self.on_bar(u, bar)
            await self._check_levels(u, float(t.ltp), float(t.ltp))
        elif k.kind in ("FUT", "FUTC"):
            u = k.underlying or ""
            fb = self.fut_builders.setdefault(
                u, CandleBuilder(self.cfg.freshness.candle_close_grace_s)
            )
            for bar in fb.add(t):
                if in_session(bar.ts):
                    self.fut_bars.setdefault(u, {})[bar.ts] = bar
        elif k.kind == "OPT":
            d = Depth(t.bid, t.ask, t.bid_qty or 0, t.ask_qty or 0, t.ltp, now)
            await self.on_option_depth(k, d)

    async def on_option_depth(self, k: InstrumentKey, d: Depth) -> None:
        self.depth[k] = d
        if d.ltp is not None and (
            k in self.opt_bars or any(p.key == k for p in self.positions.values())
        ):
            self._opt_candle(k, d.at, float(d.ltp))
        for b in self.paper.values():
            b.on_market(k, d)
        q = Quote(d.bid, d.ask, d.ltp, d.at)
        for p in self.positions.values():
            if p.key == k:
                p.machine.on_quote(d.at, q)
        for r in self.routers.values():
            await r.pump()

    async def on_timer(self) -> None:
        """Call about once a second: closes candles, runs order timers, square-off,
        settles closed trades, checks foreign orders and writes the heartbeat."""
        now = self.now()

        async def closes() -> None:
            for u, b in list(self.builders.items()):
                for bar in b.close_until(now):
                    await self.on_bar(u, bar)
            for u, fb in self.fut_builders.items():
                for bar in fb.close_until(now):
                    if in_session(bar.ts):
                        self.fut_bars.setdefault(u, {})[bar.ts] = bar

        async def brokers() -> None:
            for pb in self.paper.values():
                pb.advance()
            if self.semi is not None:
                self.semi.tick()

        steps: list[tuple[str, Callable[[], Awaitable[None]]]] = [
            # first: a slow step (an order rate-limit wait) must not look like a hang
            ("heartbeat", lambda: _sync(self._heartbeat, now)),
            ("candles", closes),
            ("brokers", brokers),
        ]
        if self.live_poller is not None:
            steps.append(("live order poll", self._poll_live))
        for name, r in list(self.routers.items()):  # one bad book can't stall the others
            steps.append((f"orders {name}", r.tick))
        steps += [
            ("square-off", lambda: self._square_off(now)),
            ("settle", lambda: _sync(self._settle, now)),
            ("foreign-order scan", lambda: self._foreign_check(now)),
        ]
        for name, fn in steps:
            try:
                await fn()
            except Exception as e:
                log.exception("timer step %s failed", name)
                key = f"{name}:{type(e).__name__}"
                last = self._step_errors.get(key)
                if last is None or (now - last).total_seconds() >= 60:  # at most 1/min
                    self._step_errors[key] = now
                    self.alerts.emit(
                        "critical",
                        "ENGINE",
                        f"timer step '{name}' failed: {type(e).__name__}; other steps continue",
                    )

    # ------------------------------------------------------------ candles
    async def on_bar(self, u: str, bar: Bar) -> None:
        if not in_session(bar.ts):
            # regular session only, as in backtests (dataset.py): the 09:00-09:15
            # pre-open and anything after 15:30 never reach the strategies
            return
        if self.strategy_underlyings is not None and u not in self.strategy_underlyings:
            self.last_bar[u] = bar  # recorded and charted, never traded (D165)
            fb = self.fut_bars.get(u)
            if fb:  # its futures candles are never read: keep the dict from growing
                for ts in [ts for ts in fb if ts <= bar.ts]:
                    del fb[ts]
            return
        now = bar.ts + M
        d = to_ist(bar.ts).date()
        prev = self.last_bar.get(u)
        new_session = prev is None or to_ist(prev.ts).date() != d
        if not new_session and prev is not None and bar.ts - prev.ts != M:
            # indicators now span missing minutes: no entries for a while (inv 6)
            self.gap_until[u] = bar.ts + 15 * M
        gap = bar.ts < self.gap_until.get(u, bar.ts)
        self.last_bar[u] = bar
        fut = self.fut_bars.get(u, {}).pop(bar.ts, None)
        fbld = self.fut_builders.get(u)
        if fut is None and fbld is not None:
            # the index candle closed first (or both closed on the timer, index first):
            # this minute is over, so close the future's candle for it now and use its
            # volume, instead of handing the strategies a minute without volume
            for x in fbld.close_until(bar.ts + M + fbld.grace):
                if in_session(x.ts):
                    self.fut_bars.setdefault(u, {})[x.ts] = x
            fut = self.fut_bars.get(u, {}).pop(bar.ts, None)
        # bounded memory over a long session: old candles' bookkeeping is dropped
        for k in [k for k in self.taken_this_candle if k[1] < bar.ts]:
            del self.taken_this_candle[k]
        fb = self.fut_bars.get(u, {})
        for ts in [ts for ts in fb if ts < bar.ts - 10 * M]:
            del fb[ts]
        view = MarketView(
            underlying=u,
            now=now,
            bar=bar,
            futures_bar=fut,
            prior_day=self.history.prior_day(u, d),
            oi_pulse=self.history.oi_pulse(u, now),
            volume_series_reset=new_session and self.history.roll_reset(u, d),
            new_session=new_session,
            chain=self.history.chain_series(u, now),
            vix_prior_close=self.history.vix_prior_close(d),
        )
        # 1) this candle against the stops and targets as they stood during it; only then
        # the strategies' exits, whose trailed stops count from the next candle (as in the
        # backtester and the studies; a stop moved at the close never "hits" the same candle)
        await self._check_levels(u, bar.low, bar.high)
        for p in [p for p in self.positions.values() if p.signal.underlying == u]:
            if p.exit_sent:
                continue
            dec = p.slot.plugin.exit_logic(
                OpenPosition(
                    p.signal.direction,
                    p.entry_underlying,
                    p.stop,
                    p.target,
                    p.initial_risk,
                    p.opened_at,
                ),
                view,
            )
            if dec.action == "TRAIL" and dec.new_stop_underlying is not None:
                p.stop = float(dec.new_stop_underlying)
                self.store.update_stop(p.uid, p.stop)
            elif dec.action in ("EXIT_TARGET", "EXIT_STOP"):
                await self._exit(p, dec.reason or dec.action.lower())
        # 2) signals, in priority order
        order = self._priorities()
        cands: list[tuple[Slot, Signal]] = []
        for s in sorted(self.slots, key=lambda s: order.get(s.id, 999)):
            sigs = s.plugin.on_candle("1m", view)
            s.seen += 1
            cands += [(s, g) for g in sigs]
        for s, g in cands:
            await self._consider(s, g, view, gap)

    def _priorities(self) -> dict[str, int]:
        with Session(self.db) as s:
            return {r.id: r.priority for r in s.scalars(select(StrategyRow))}

    def _row(self, sid: str) -> StrategyRow | None:
        with Session(self.db) as s:
            return s.get(StrategyRow, sid)

    # ------------------------------------------------------------ entries
    async def _consider(self, slot: Slot, sig: Signal, view: MarketView, gap: bool) -> None:
        now = self.now()
        self.state.signals += 1
        uid = uuid.uuid4().hex[:16]
        u = sig.underlying
        checklist: dict[str, object] = dict(sig.checklist)
        row = self._row(slot.id)
        common: list[str] = []
        if row is None or not row.active:
            common.append("strategy switched off")
        if u not in self.cfg.risk.tradable_underlyings:
            common.append(f"{u} is research-only (risk.tradable_underlyings)")
        if (tb := entry_block_reason(now, self.cfg.time_guards)) is not None:
            common.append(tb)
        if (ev := event_block(now, self.events)) is not None:  # D95
            common.append(ev)
        needs = slot.plugin.data_needs(slot.plugin.params)
        login_ok = self.health.data_login
        health = DataHealth(
            now=now,
            last_tick_at=self.last_tick_at.get(u),
            chain_at=self.history.chain_at(u),
            chain_needed=needs.needs_option_chain,
            candle_gap=gap,
            instruments_mapped=self.health.instruments_mapped,
            token_valid=login_ok,
            clock_drift_ms=self.health.clock_drift_ms,
            warmed_up=slot.seen >= slot.warm_1m,
        )
        common += data_block_reasons(
            health, self.cfg.freshness, self.cfg.instance.max_clock_drift_ms
        )
        if sig.direction not in ("LONG_CE", "LONG_PE"):
            common.append("only option-buying signals are traded")
        if common:
            self._record(uid, slot, sig, checklist, "BLOCKED: " + "; ".join(common))
            return
        # contract, quote, liquidity, size: computed once, shared by both books
        spot = float(sig.reference_price)
        choice = choose_contract(
            self.smap, u, sig.direction, spot, now, to_ist(now).date(), self.cfg.contracts
        )
        checklist["contract"] = choice.key.canonical if choice.key else choice.reason
        if choice.key is None:
            self._record(uid, slot, sig, checklist, f"BLOCKED: {choice.reason}")
            return
        key = choice.key
        info = self._info(key)
        if self.subscribe is not None:
            self.subscribe(key)
        depth = self.depth.get(key)
        if (depth is None or (now - depth.at).total_seconds() > 5) and self.quote_fetch:
            depth = await self.quote_fetch(key)
            if depth is not None:
                await self.on_option_depth(key, depth)
        liq = liquidity_block(depth, info.lot_size, self.cfg.contracts)
        if liq is not None or depth is None or depth.ask is None:
            self._record(uid, slot, sig, checklist, f"BLOCKED: {liq or 'no quote'}")
            return
        # the quote at the decision: the daily check measures slippage against it (D91)
        checklist["bid"], checklist["ask"] = str(depth.bid), str(depth.ask)
        delta, dsrc = estimate_delta(key, spot, now, self.vix, None)
        idx_stop = abs(spot - float(sig.stop_underlying))
        prem_stop = idx_stop * delta
        c = self.cfg.contracts
        trigger = backstop_trigger(
            depth.ask,
            prem_stop,
            info.tick_size,
            c.backstop_mode,
            c.backstop_delta_multiple,
            c.backstop_sl_pct_of_premium,
        )
        bs_mult = float(depth.ask - trigger) / prem_stop if prem_stop > 0 else 99.0
        ask = depth.ask

        def sized(r: RiskConfig) -> SizeResult:
            return size_lots(
                risk_inr=float(r.risk_per_trade_inr),
                stop_dist=prem_stop,
                premium=float(ask),
                lot=info.lot_size,
                capital=float(r.capital_inr),
                max_premium_pct=r.max_premium_pct_of_capital,
                max_lots=r.max_lots,
                backstop_multiple=bs_mult,
                max_backstop_loss_multiple=r.max_backstop_loss_multiple_of_risk,
                freeze_qty=info.freeze_qty,
            )

        size = sized(self.cfg.risk)
        checklist.update(
            {
                "delta": round(delta, 3),
                "delta_source": dsrc,
                "premium_stop": round(prem_stop, 2),
                "backstop_trigger": str(trigger),
                "lots": size.lots,
            }
        )
        if size.skip_reason:
            self._record(uid, slot, sig, checklist, size.skip_reason)
            return
        if slot.plugin.paper_only:  # the test pilot (D89): the TEST book and nothing else
            if self._open_on(TEST_BOOK, u):
                outcome = "TEST: position open"
            else:
                await self._open(
                    TEST_BOOK, Mode.PAPER, slot, sig, key, depth, size.lots, trigger, uid
                )
                slot.plugin.on_trade_opened(sig)
                outcome = "TEST: OPENED (paper exerciser, not a strategy)"
            self._record(uid, slot, sig, checklist, outcome)
            return
        opened = False
        # shadow book: the strategy on its own, with the rules its backtest used (one
        # position per underlying, cooldown after an exit, max trades a day) and nothing
        # shared with other strategies; the gate is computed from it
        sb = shadow_book(slot.id)
        if self._open_on(sb, u):
            checklist["shadow"] = "POSITION_OPEN"
        elif (sblock := self._shadow_block(sb, now)) is not None:
            checklist["shadow"] = sblock
        else:
            await self._open(sb, Mode.PAPER, slot, sig, key, depth, size.lots, trigger, uid)
            checklist["shadow"] = "OPENED"
            day = to_ist(now).date()
            self._shadow_trades[(sb, day)] = self._shadow_trades.get((sb, day), 0) + 1
            opened = True
        # portfolio book
        mode, why = self._mode_for(slot, row, direction=sig.direction)
        book = "PAPER" if mode is Mode.PAPER else "REAL"
        checklist["mode"] = mode.value
        if why:
            checklist["mode_reasons"] = why
        lots = size.lots
        block: str | None = None
        if book == "REAL" and self.cfg.risk_real is not None:  # its own sizing (D149)
            real = sized(self.cfg.risk_real)
            lots = real.lots
            checklist["real_lots"] = lots
            if real.skip_reason:
                block = f"BLOCKED: real book: {real.skip_reason}"
        cost = depth.ask * lots * info.lot_size
        if block is None:
            block = self._portfolio_block(slot, book, u, now, cost)
        if block is None:
            await self._open(book, mode, slot, sig, key, depth, lots, trigger, uid)
            outcome = f"OPENED {book} {mode.value}"
            opened = True
        else:
            outcome = block
        if opened:
            slot.plugin.on_trade_opened(sig)
        self._record(uid, slot, sig, checklist, outcome)

    def _shadow_block(self, sb: str, now: dt.datetime) -> str | None:
        """The backtest's per-book rules (twin test, D88): cooldown and trades a day."""
        r = self.cfg.risk
        last = self.last_exit.get(sb)
        if last is not None and now - last < dt.timedelta(minutes=r.cooldown_minutes_after_exit):
            return "COOLDOWN"
        day = to_ist(now).date()
        if self._shadow_trades.get((sb, day), 0) >= r.max_trades_per_day:
            return "MAX_TRADES_PER_DAY"
        for k in [k for k in self._shadow_trades if k[1] < day]:
            del self._shadow_trades[k]  # bounded: only today's counts are kept
        return None

    def _open_on(self, book: str, u: str) -> bool:
        return any(p.book == book and p.signal.underlying == u for p in self.positions.values())

    def _strategy_premium(self, sid: str, book: str) -> Decimal:
        """Premium this strategy has tied up in a book: fills at their price, the rest of
        the position at its latest ask."""
        tot = Decimal(0)
        for p in self.positions.values():
            if p.book != book or p.slot.id != sid:
                continue
            avg = self.entry_avg(p)
            q = self.depth.get(p.key)
            px = avg if avg is not None else (q.ask if q is not None else None)
            m = p.machine
            qty = m.long_qty + sum(o.remaining for o in m.working("ENTRY"))
            tot += (px or Decimal(0)) * qty
        return tot

    def _portfolio_block(
        self, slot: Slot, book: str, u: str, now: dt.datetime, cost: Decimal = Decimal(0)
    ) -> str | None:
        r = self._risk(book)
        if self.state.halted:
            return f"BLOCKED: entries halted ({self.state.halted})"
        if slot.live_lost:
            return "BLOCKED: LIVE lost this session (invariant 14)"
        per_strategy = r.positions_per_underlying == "one_per_strategy"
        key = (book, self.last_bar[u].ts if u in self.last_bar else now)
        if (
            not per_strategy
            and key in self.taken_this_candle
            and self.taken_this_candle[key] != slot.id
        ):
            return f"SUPERSEDED by {self.taken_this_candle[key]}"
        mine = [p for p in self.positions.values() if p.book == book]
        on_u = [
            p
            for p in mine
            if p.signal.underlying == u and (not per_strategy or p.slot.id == slot.id)
        ]
        if on_u:
            other = on_u[0].slot.id
            return "BLOCKED: position open" if other == slot.id else f"SUPERSEDED by {other}"
        if len(mine) >= r.max_concurrent_positions:
            return f"SUPERSEDED: max {r.max_concurrent_positions} concurrent position(s)"
        last = self.last_exit.get(f"{book}|{slot.id}" if per_strategy else book)
        if last is not None and now - last < dt.timedelta(minutes=r.cooldown_minutes_after_exit):
            return "BLOCKED: cooldown after exit"
        pct = slot.entry.capital_pct
        pct = r.strategy_capital_pct if pct is None else pct
        cap = r.capital_inr * Decimal(str(pct)) / 100
        used = self._strategy_premium(slot.id, book)
        if used + cost > cap:  # D96: one strategy can't take the whole account
            return (
                f"BLOCKED: strategy capital cap ₹{cap:,.0f} ({pct:g}% of capital): "
                f"₹{used:,.0f} in use + ₹{cost:,.0f} new"
            )
        br = self._breakers(book).check(now, self._unrealized(book))
        if br.tripped:
            return "BLOCKED: breaker: " + "; ".join(br.reasons)
        self.taken_this_candle[key] = slot.id
        return None

    def _mode_for(
        self,
        slot: Slot,
        row: StrategyRow | None,
        track: bool = True,
        direction: str | None = None,
    ) -> tuple[Mode, tuple[str, ...]]:
        """`track=False` for views (dashboard): no invariant-14 bookkeeping or alerts."""
        now = self.now()
        req = Mode(row.requested_mode) if row else Mode.PAPER
        gate = GateStatus(row.gate_status) if row else GateStatus.NOT_RUN
        data_ok = self.health.data_login
        exec_ok = self.health.exec_login and self.live is not None
        res = resolve_mode(
            ModeInputs(
                requested=req,
                ceiling=self.ceiling,
                allow_semi=slot.entry.allow_semi,
                gate=gate,
                armed_today=self.arming.is_armed(now),
                data_token_ok=data_ok,
                role=self.cfg.instance.instance_role,
                static_ip_ok=self.health.static_ip_ok,
                exec_token_ok=exec_ok,
            )
        )
        mode, reasons = res.mode, res.reasons
        allow = self.cfg.modes.live_strategies
        # D149: only listed strategies may use real money; an empty list allows none
        # (Codex on PR #101 and #102: fail closed)
        if mode.is_real_money and slot.id not in allow:
            mode, reasons = Mode.PAPER, (*reasons, "not in modes.live_strategies")
        if mode is Mode.SEMI and self.semi is None:
            mode, reasons = Mode.PAPER, (*reasons, "no SEMI task channel running")
        if not track:
            return self._side_only(slot, mode, reasons, direction)
        if mode is Mode.LIVE:
            slot.was_live = True
        elif slot.was_live and not slot.live_lost:
            action = live_loss_action(
                slot.plugin.segment.value == "options", slot.entry.semi_fallback
            )
            if action == "no_new_entries":
                slot.live_lost = True
                self.alerts.emit(
                    "critical",
                    "MODE",
                    f"{slot.id}: LIVE lost mid-session ({'; '.join(reasons)}). No new entries; "
                    "open positions stay protected by their broker-side stops",
                )
        # after the LIVE-loss bookkeeping: a side restriction is not a loss of LIVE
        # (Codex on PR #113: it latched live_lost and stopped both books)
        return self._side_only(slot, mode, reasons, direction)

    def _side_only(
        self, slot: Slot, mode: Mode, reasons: tuple[str, ...], direction: str | None
    ) -> tuple[Mode, tuple[str, ...]]:
        """D156: a side not listed in modes.live_sides for this strategy trades on paper."""
        sides = self.cfg.modes.live_sides.get(slot.id)
        if not (mode.is_real_money and sides and direction is not None):
            return mode, reasons
        side = {"LONG_CE": "CE", "LONG_PE": "PE"}.get(direction)
        if side in sides:
            return mode, reasons
        return Mode.PAPER, (*reasons, f"{side or direction}: paper only (modes.live_sides)")

    async def _open(
        self,
        book: str,
        mode: Mode,
        slot: Slot,
        sig: Signal,
        key: InstrumentKey,
        depth: Depth,
        lots: int,
        trigger: Decimal,
        signal_uid: str,
    ) -> None:
        now = self.now()
        info = self._info(key)
        router = self._router(book, mode)
        mech = semi_mechanics(self.cfg.execution) if mode is Mode.SEMI else self.cfg.execution
        puid = f"P{uuid.uuid4().hex[:15]}"
        m = PositionMachine(
            puid, info.lot_size, info.tick_size, lots * info.lot_size, trigger, mech, self.tags
        )
        meta = PositionMeta(
            self.iid,
            book,
            mode.value,
            router.broker.name,
            slot.id,
            signal_uid,
            Product.MIS.value,
            sig.stop_underlying,
            sig.target_underlying,
            sig.config_hash,
            self_reported=mode is Mode.SEMI,
        )
        self.store.open_position(m, key.canonical, meta, now)
        router.track(m, key, Product.MIS)
        entry_px = float(sig.reference_price)
        stop = float(sig.stop_underlying)
        target = None if sig.target_underlying is None else float(sig.target_underlying)
        self.positions[puid] = LivePos(
            puid,
            book,
            mode,
            slot,
            sig,
            key,
            router,
            m,
            stop,
            target,
            entry_px,
            abs(entry_px - stop),
            now,
        )
        self.positions[puid].quote_bid, self.positions[puid].quote_ask = depth.bid, depth.ask
        cmds = m.start_entry(now, Quote(depth.bid, depth.ask, depth.ltp, depth.at))
        if mode is Mode.SEMI and self.semi is not None and cmds:
            first = cmds[0]
            self.semi.plan_stop(getattr(first, "tag", ""), trigger, m._sl_limit())
        if not virtual_book(book):
            self._breakers(book).record_entry(now)
        await router.execute(puid, cmds)
        # the "opened" message goes out when the entry fills, with the fill price (D111)

    def _record(
        self, uid: str, slot: Slot, sig: Signal, checklist: dict[str, object], outcome: str
    ) -> None:
        self.state.decisions.append(Decision(slot.id, outcome))
        if len(self.state.decisions) > 500:
            del self.state.decisions[:100]
        with Session(self.db) as s:
            s.add(
                SignalRow(
                    signal_uid=uid,
                    strategy_id=slot.id,
                    config_hash=sig.config_hash,
                    instance_id=self.iid,
                    created_at=self.now(),
                    underlying=sig.underlying,
                    direction=sig.direction,
                    inputs={
                        "reference": str(sig.reference_price),
                        "stop": str(sig.stop_underlying),
                        "target": None
                        if sig.target_underlying is None
                        else str(sig.target_underlying),
                        "signal_at": sig.at.isoformat(),
                    },
                    checklist=_jsonable(checklist),
                    outcome=outcome[:200],
                )
            )
            s.commit()
        if self.on_signal is not None and not slot.plugin.paper_only:
            snap: dict[str, object] = {
                "strategy": slot.id,
                "underlying": sig.underlying,
                "direction": sig.direction,
                "at_ist": to_ist(sig.at).isoformat(),
                "reference": float(sig.reference_price),
                "stop": float(sig.stop_underlying),
                "target": None if sig.target_underlying is None else float(sig.target_underlying),
                "india_vix": self.vix,
                "checklist": _jsonable(checklist),
                "outcome": outcome,
            }
            try:
                self.on_signal(uid, snap)  # only schedules a task; never awaited here
            except Exception:
                log.exception("AI hook failed (ignored: advisory only)")

    # ------------------------------------------------------------ exits
    async def _check_levels(self, u: str, low: float, high: float) -> None:
        for p in [p for p in self.positions.values() if p.signal.underlying == u]:
            if p.exit_sent:
                continue
            if p.long:
                if low <= p.stop:
                    await self._exit(p, "strategy stop")
                elif p.target is not None and high >= p.target:
                    await self._exit(p, "target")
            else:
                if high >= p.stop:
                    await self._exit(p, "strategy stop")
                elif p.target is not None and low <= p.target:
                    await self._exit(p, "target")

    # ---------------------------------------------------------------- trade messages
    def _trade_head(self, p: LivePos | None, sid: str | None, book: str, uid: str) -> str:
        mode = p.mode.value if p else book
        where = book if mode == book else f"{book} · {mode}"
        return f"{sid or '?'} · #{trade_ref(uid)} · {where}"

    def _announce_open(self, p: LivePos) -> None:
        p.announced = True
        m, k = p.machine, p.key
        info = self.instruments.get(k)
        qty = m.long_qty or sum(o.filled for o in m.orders.values() if o.side.value == "BUY")
        lots = f"{qty // info.lot_size} lot ({qty})" if info and info.lot_size else f"{qty} qty"
        px = _avg_fill(m, "BUY")
        first = _first(m, "BUY")
        order_px = (first.first_limit or first.limit) if first else None
        reprices = sum(o.reprices for o in m.orders.values() if o.side.value == "BUY")
        ask = p.quote_ask
        u = k.underlying or ""
        spot = self.spot.get(u)
        side = "BUY CALL" if p.signal.direction == "LONG_CE" else "BUY PUT"
        tgt = f" · target {p.target:.2f}" if p.target is not None else ""
        slip = (px - ask) if ask else None
        order_line = (
            (f"Order ₹{order_px:.2f}" if order_px is not None else "Order ?")
            + (f" (ask ₹{ask:.2f})" if ask else "")
            + f" → filled ₹{px:.2f}"
            + (
                f" · slippage {slip:+.2f} ({slip / ask * 100:+.2f}%)"
                if slip is not None and ask
                else ""
            )
            + (f" · repriced {reprices}x" if reprices else "")
        )
        self.alerts.emit(
            "info",
            "TRADE",
            f"🟢 OPENED {self._trade_head(p, p.slot.id, p.book, p.uid)}\n"
            f"{side} {contract_label(k)} · {lots}\n"
            f"{order_line}\n" + (f"{u} {spot:.2f} · " if spot else "") + f"stop {p.stop:.2f}{tgt}",
            {
                "book": p.book,
                "uid": p.uid,
                "strategy": p.slot.id,
                "event": "opened",
                "contract": contract_label(k),
                "side": side,
                "qty": qty,
                "order": _s(order_px),
                "ask": _s(ask),
                "fill": _s(px),
                "reprices": reprices,
                "index": spot,
                "stop": p.stop,
                "target": p.target,
            },
        )

    def _announce_close(self, p: LivePos | None, sid: str | None, book: str, t: Any) -> None:
        win = t.net_pnl > 0
        m = p.machine if p else None
        if p is None:
            why = ""
        elif p.exit_reason:
            why = p.exit_reason
        else:  # nothing asked the engine to exit: the resting stop-loss order filled
            why = "stop-loss order filled"
        held = ""
        if t.entry_at and t.exit_at:
            mins = int((t.exit_at - t.entry_at).total_seconds() // 60)
            held = f" · held {mins // 60}h {mins % 60:02d}m" if mins >= 60 else f" · held {mins}m"
        key = p.key if p else InstrumentKey.from_canonical(t.instrument_key)
        u = key.underlying or ""
        spot = self.spot.get(u)
        xo = _first(m, "SELL") if m else None
        exit_order = (xo.first_limit or xo.limit) if xo else None
        stop_order = xo is not None and xo.order_type is OrderType.SL_LMT
        bid = p.exit_bid if p else None
        xslip = (bid - t.exit_price) if bid else None  # + = received less than the bid
        exit_line = (
            ("Stop order" if stop_order else "Exit order")
            + (f" ₹{exit_order:.2f}" if exit_order is not None else "")
            + (f" (bid ₹{bid:.2f})" if bid else "")
            + f" → filled ₹{t.exit_price:.2f}"
            + (f" · slippage {xslip:+.2f}" if xslip is not None else "")
        )
        self.alerts.emit(
            "info",
            "TRADE",
            f"{'✅' if win else '❌'} CLOSED {self._trade_head(p, sid, book, t.position_uid)}\n"
            + (f"Reason: {why}" + (f" · {u} {spot:.2f}" if spot else "") + "\n" if why else "")
            + f"{contract_label(key)} x {t.qty}: ₹{t.entry_price:.2f} → ₹{t.exit_price:.2f}\n"
            + f"{exit_line}\n"
            + f"Net {'+' if win else ''}₹{t.net_pnl:,.2f} (gross {t.gross_pnl:+,.2f}, "
            f"charges {t.charges_total:.2f}){held}",
            {
                "book": book,
                "uid": t.position_uid,
                "strategy": sid,
                "event": "closed",
                "reason": why,
                "contract": contract_label(key),
                "qty": t.qty,
                "entry": _s(t.entry_price),
                "exit_order": _s(exit_order),
                "exit_bid": _s(bid),
                "exit_fill": _s(t.exit_price),
                "index": spot,
                "net": _s(t.net_pnl),
                "gross": _s(t.gross_pnl),
                "charges": _s(t.charges_total),
            },
        )

    async def _exit(self, p: LivePos, reason: str) -> None:
        p.exit_reason = p.exit_reason or reason
        if p.exit_bid is None and (q := self.depth.get(p.key)) is not None:
            p.exit_bid = q.bid
        p.exit_sent = True
        # recorded so the daily check (D90) can tell a stop from a target or square-off
        self.alerts.emit(
            "info",
            "EXIT",
            f"{p.book}: {p.slot.id} {p.key.canonical} exit requested: {reason}",
            {
                "uid": p.uid,
                "reason": reason,
                "spot": self.spot.get(p.signal.underlying),
                "bid": None if (q := self.depth.get(p.key)) is None else str(q.bid),
            },
        )
        await p.router.execute(p.uid, p.machine.request_exit(self.now(), reason))

    async def _square_off(self, now: dt.datetime) -> None:
        for p in list(self.positions.values()):
            if not p.exit_sent and must_square_off(now, self.cfg.time_guards, p.product):
                await self._exit(p, "square-off 15:10")

    async def flatten_all(self, reason: str, by: str) -> int:
        """Invariant 11: exit everything, from any state, and stop new entries."""
        self._halt(f"flatten-all by {by}: {reason}")
        n = 0
        for r in self.routers.values():
            for t in list(r.positions.values()):
                m = t.machine
                if m.state in (PositionState.CLOSED, PositionState.REJECTED):
                    continue
                await r.execute(m.position_uid, m.request_exit(self.now(), "flatten"))
                n += 1
        for p in self.positions.values():
            p.exit_sent = True
        return n

    def adjust_stop(self, uid: str, action: str, by: str) -> float:
        """Dashboard / Telegram stop buttons: "cost", "trail", "+5", "-5" (index points).
        A manual change is a rule override: logged and counted in the compliance score.
        A stop is never moved away from the price (that would add risk)."""
        p = self.positions.get(uid)
        if p is None or p.exit_sent:
            raise ValueError("no open position with that id")
        spot = self.spot.get(p.signal.underlying)
        sign = 1 if p.long else -1
        if action == "cost":
            new = p.entry_underlying
        elif action == "trail":
            if spot is None:
                raise ValueError("no live price to trail from")
            new = spot - sign * p.initial_risk
        elif action in ("+5", "-5"):
            new = p.stop + (5 if action == "+5" else -5)
        else:
            raise ValueError(f"unknown stop action {action}")
        tighter = (new > p.stop) if p.long else (new < p.stop)
        if not tighter:
            raise ValueError(f"refused: {new:.2f} would move the stop away from the price")
        if spot is not None and ((p.long and new >= spot) or (not p.long and new <= spot)):
            raise ValueError("refused: the stop would be through the current price")
        old, p.stop = p.stop, new
        self.store.update_stop(p.uid, new)
        p.overrides.append(
            {
                "at": self.now().isoformat(),
                "by": by,
                "what": f"stop {action}",
                "from": old,
                "to": new,
            }
        )
        self.alerts.emit(
            "warn",
            "RISK",
            f"{p.book} {p.slot.id}: stop {old:.2f} -> {new:.2f} "
            f"({action}, by {by}) - rule override",
        )
        return new

    def _live_unavailable(self, why: str) -> None:
        self.health.exec_login = False
        self.alerts.emit(
            "critical",
            "RECONCILE",
            f"real account unavailable ({why}): no LIVE "
            "today; check open positions in the broker app",
        )

    async def _poll_live(self) -> None:
        """Order updates from the execution broker (D64). An expired session takes LIVE
        away at once (invariant 14 then stops new LIVE entries and alerts)."""
        assert self.live_poller is not None
        try:
            await self.live_poller.poll()
        except AuthExpiredError:
            if self.health.exec_login:
                self.health.exec_login = False
                self.alerts.emit(
                    "critical",
                    "LOGIN",
                    "execution broker session expired: "
                    "no new LIVE entries; open positions keep their broker stops",
                )

    def set_ceiling(self, mode: Mode, by: str) -> None:
        """The dashboard's global mode switch. It can never go above the configured
        ceiling, and a real-money ceiling needs a strategy whose gate has passed."""
        if mode.rank > self.cfg.modes.global_ceiling.rank:
            raise ValueError(
                f"config ceiling is {self.cfg.modes.global_ceiling.value}; raise it in config first"
            )
        if mode.is_real_money:
            with Session(self.db) as s:
                passed = s.scalar(
                    select(StrategyRow.id).where(
                        StrategyRow.gate_status.in_(("passed", "overridden"))
                    )
                )
            if passed is None:
                raise ValueError("no strategy has passed its gate: real money stays off")
        self.ceiling = mode
        self.alerts.emit("warn", "RISK", f"global mode ceiling set to {mode.value} by {by}")

    def arming_summary(self) -> dict[str, object]:
        """What the trader sees before arming real money (section 12 step 5)."""
        with Session(self.db) as s:
            strategies = {
                r.id: {"active": r.active, "requested": r.requested_mode, "gate": r.gate_status}
                for r in s.scalars(select(StrategyRow))
            }
        return {
            "host": self.cfg.instance.host_label,
            "role": self.cfg.instance.instance_role.value,
            "static_ip_ok": self.health.static_ip_ok,
            "ceiling": self.ceiling.value,
            "strategies": strategies,
            "breakers": {
                b: self._breakers(b).check(self.now(), self._unrealized(b)).reasons
                for b in ("PAPER", "REAL")
            },
        }

    def pause(self, by: str) -> None:
        self._halt(f"paused by {by}")

    def _halt(self, why: str) -> None:
        if self.state.halted is None:
            self.state.halted = why
            self.alerts.emit("critical", "RISK", f"new entries stopped: {why}")

    def resume(self, by: str) -> None:
        if self.state.halted:
            self.alerts.emit("warn", "RISK", f"entries resumed by {by} (was: {self.state.halted})")
        self.state.halted = None

    # ------------------------------------------------------------ settlement
    def _settle(self, now: dt.datetime) -> None:
        for r in self.routers.values():
            # a recently closed position re-opened by a late broker fill: manage it again
            for puid, tracked in r.positions.items():
                m = tracked.machine
                if (
                    puid not in self.positions
                    and puid in self._recent
                    and (m.working() or m.long_qty > 0)
                ):
                    p = self._recent.pop(puid)
                    p.exit_sent = False
                    self.positions[puid] = p
            for p_open in self.positions.values():
                if not p_open.announced and p_open.machine.long_qty > 0:
                    self._announce_open(p_open)
            for m in r.untrack_closed():
                lp: LivePos | None = self.positions.pop(m.position_uid, None)
                lp = lp or self._recent.get(m.position_uid)
                if lp is not None:
                    self._recent[m.position_uid] = lp
                book = lp.book if lp else self.store.meta[m.position_uid].book
                broker = self.cfg.research.execution_broker
                ovr = (lp.overrides if lp else []) + self._adopt_overrides.pop(m.position_uid, [])
                t = self.store.record_trade(m, self.charges, broker, ovr)
                if t is None:
                    if lp is not None and not lp.announced and lp.mode is not Mode.LIVE:
                        lp.announced = True  # nothing filled: say so once
                        self.alerts.emit(
                            "info",
                            "TRADE",
                            f"⚪ NOT FILLED {self._trade_head(lp, lp.slot.id, book, lp.uid)}\n"
                            f"{contract_label(lp.key)}: the price ran away from the entry "
                            "limit; no trade",
                            {
                                "book": book,
                                "uid": lp.uid,
                                "strategy": lp.slot.id,
                                "event": "not_filled",
                            },
                        )
                    continue
                if lp is not None and not lp.announced:
                    self._announce_open(lp)  # filled and closed within one pass
                # book only the change if this trade was booked before (late re-open)
                delta = t.net_pnl - self._booked.get(m.position_uid, Decimal(0))
                self._booked[m.position_uid] = t.net_pnl
                self._breakers(book).record_close(now, delta)
                self.last_exit[book] = now
                sid = lp.slot.id if lp else self.store.meta[m.position_uid].strategy_id
                if sid:
                    self.last_exit[f"{book}|{sid}"] = now  # per-strategy cooldown
                self._announce_close(lp, sid, book, t)
        # forget positions the routers have dropped (after their grace period)
        live = {puid for r in self.routers.values() for puid in r.positions}
        for puid in [x for x in self._recent if x not in live]:
            self.store.forget(self._recent.pop(puid).machine)
            self._booked.pop(puid, None)
        # unrealized P&L can trip a breaker while a trade is open
        for book in {p.book for p in self.positions.values() if not virtual_book(p.book)}:
            self._breakers(book).check(now, self._unrealized(book))

    def _unrealized(self, book: str) -> Decimal:
        tot = Decimal(0)
        for p in self.positions.values():
            if p.book != book or p.machine.long_qty <= 0:
                continue
            d = self.depth.get(p.key)
            buys = [o for o in p.machine.orders.values() if o.side.value == "BUY" and o.filled]
            q = sum(o.filled for o in buys)
            if d is None or d.bid is None or not q:
                continue
            avg = sum(((o.avg_price or Decimal(0)) * o.filled for o in buys), Decimal(0)) / q
            tot += (d.bid - avg) * p.machine.long_qty
        return tot

    # ------------------------------------------------------------ housekeeping
    async def _foreign_check(self, now: dt.datetime) -> None:
        every = self.cfg.execution.foreign_instance_check_s
        if self._last_foreign_check and (now - self._last_foreign_check).total_seconds() < every:
            return
        self._last_foreign_check = now
        brokers: list[BaseExecutionBroker] = list(self.paper.values())
        if self.live is not None:
            brokers.append(self.live)
        for b in brokers:
            try:
                book = await b.order_book()
            except Exception as e:  # a failed check is itself a reason to stop entries
                self._halt(f"order book check failed on {b.name}: {type(e).__name__}")
                continue
            f = foreign_orders(book, self.iid)
            if f:
                self._halt(
                    f"{len(f)} order(s) from another instance on {b.name}: "
                    + ", ".join(o.client_tag or "?" for o in f[:3])
                )

    def _heartbeat(self, now: dt.datetime) -> None:
        if self._last_heartbeat and (now - self._last_heartbeat).total_seconds() < 5:
            return
        self._last_heartbeat = now
        heartbeat(
            self.db,
            self.iid,
            self.cfg.instance.instance_role.value,
            self.cfg.instance.host_label,
            self.cfg.instance.registered_static_ip,
            self.health.static_ip_ok,
            self.process_id,
            now,
        )

    def is_exposed(self, sid: str) -> bool:
        """Invariant 17: open positions or working orders for this strategy (any book
        except its shadow book, which follows the strategy automatically)."""
        return any(
            p.slot.id == sid and not p.book.startswith("SHADOW:") for p in self.positions.values()
        )

    def snapshot(self) -> dict[str, object]:
        """Plain data for the dashboard / Telegram status."""
        return {
            "halted": self.state.halted,
            "signals": self.state.signals,
            "armed": self.arming.is_armed(self.now()),
            "positions": [
                {
                    "uid": p.uid,
                    "book": p.book,
                    "mode": p.mode.value,
                    "strategy": p.slot.id,
                    "key": p.key.canonical,
                    "state": p.machine.state.value,
                    "qty": p.machine.long_qty,
                    "stop": p.stop,
                    "target": p.target,
                    **self._pos_live(p),
                }
                for p in self.positions.values()
            ],
        }

    def _pos_live(self, p: LivePos) -> dict[str, object]:
        """Prices for the dashboard's live trade view (premium in rupees per unit)."""
        d = self.depth.get(p.key)
        avg = self.entry_avg(p)
        ltp = None if d is None or d.ltp is None else float(d.ltp)
        bid = None if d is None or d.bid is None else float(d.bid)
        q = p.machine.long_qty
        return {
            "direction": p.signal.direction,
            "underlying": p.signal.underlying,
            "opened_at": to_ist(p.opened_at).isoformat(timespec="seconds"),
            "entry": None if avg is None else round(float(avg), 2),
            "ltp": ltp,
            # marked at the bid: what a sale would get now (same as the breakers)
            "unrealized": None if avg is None or bid is None else round((bid - float(avg)) * q, 2),
            "backstop": float(p.machine.backstop_trigger),
        }


async def _sync(fn: Callable[[dt.datetime], None], now: dt.datetime) -> None:
    """Lets a synchronous step sit in the timer's list of awaitables."""
    fn(now)


def _jsonable(d: dict[str, object]) -> dict[str, object]:
    out: dict[str, object] = {}
    for k, v in d.items():
        if isinstance(v, (str, int, float, bool)) or v is None:
            out[k] = v
        elif isinstance(v, dict):
            out[k] = _jsonable({str(a): b for a, b in v.items()})
        elif isinstance(v, (list, tuple)):
            out[k] = [
                x if isinstance(x, (str, int, float, bool)) or x is None else str(x) for x in v
            ]
        else:
            out[k] = str(v)
    return out


# ---------------------------------------------------------------- message helpers (D111)
def trade_ref(uid: str) -> str:
    """The short trade number shown in Telegram and on the dashboard."""
    return uid[-5:].upper()


def contract_label(k: InstrumentKey) -> str:
    """NIFTY 15 Dec 25900 PE (an option), else the instrument key."""
    if k.kind == "OPT" and k.expiry is not None and k.strike is not None:
        strike = f"{float(k.strike):g}"
        ot = k.option_type.value if k.option_type else ""
        return f"{k.underlying} {k.expiry:%d %b} {strike} {ot}"
    return k.canonical


def _avg_fill(m: PositionMachine, side: str) -> Decimal:
    legs = [o for o in m.orders.values() if o.side.value == side and o.filled]
    q = sum(o.filled for o in legs)
    if not q:
        return Decimal(0)
    return sum(((o.avg_price or Decimal(0)) * o.filled for o in legs), Decimal(0)) / q


def _first(m: PositionMachine, side: str) -> Any:
    """The first order of a side (its first limit is the price first asked)."""
    xs = [o for o in m.orders.values() if o.side.value == side and (side == "BUY" or o.filled)]
    if not xs:
        return None
    return min(xs, key=lambda o: o.created_at or dt.datetime.max.replace(tzinfo=dt.UTC))


def _s(v: object) -> str | None:
    return None if v is None else str(v)
