"""Regression tests for the Phase 3 fresh-eyes review findings (2026-11-30)."""

from __future__ import annotations

import asyncio
import datetime as dt
import itertools
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx2 as httpx
import pytest
from sqlalchemy import Engine

from app.adapters.base import (
    AdapterError,
    BrokerOrder,
    BrokerOrderStatus,
    OrderRequest,
    PlaceResult,
)
from app.adapters.flattrade.broker import FlattradeBroker, FlattradeError
from app.adapters.fyers.execution import FyersExecutionBroker
from app.brokers.paper import Depth, PaperBroker, PaperConfig
from app.brokers.poller import OrderPoller
from app.config.schema import ExecutionMechanics
from app.core.types import OrderType, PositionState, Product, Side
from app.engine.oms import Alert, PositionMachine, Quote
from app.engine.router import MemoryStore, OrderRouter
from app.tools.flatten import flatten_broker
from tests.test_flattrade import KEY, NOW, FakePi, symbols
from tests.test_fyers_execution import FakeSdk
from tests.test_paper_router import INFO
from tests.test_paper_router import KEY as PKEY

D = Decimal


# ------------------------------------------------------------ 1: errors are not "empty"
def test_broker_errors_on_reads_raise_instead_of_looking_empty() -> None:
    def failing(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"stat": "Not_Ok", "emsg": "Server Timeout :  "})

    ft = FlattradeBroker(
        "FT0001", "J", symbols(), lambda: NOW, transport=httpx.MockTransport(failing)
    )
    for call in (ft.order_book(), ft.positions(), ft.find_by_tag("LAP1261202000001")):
        with pytest.raises(FlattradeError):
            asyncio.run(call)

    class BadSdk(FakeSdk):
        def orderbook(self, data: Any = None) -> dict[str, Any]:
            return {"s": "error", "code": -99, "message": "connection reset"}

        def positions(self) -> dict[str, Any]:
            return {"s": "error", "code": 500, "message": "server error"}

    from tests.engine_harness import smap

    fy = FyersExecutionBroker("A", "T", smap(), lambda: NOW, model=BadSdk())
    for call2 in (fy.order_book(), fy.positions(), fy.find_by_tag("LAP1261202000001")):
        with pytest.raises(AdapterError):
            asyncio.run(call2)


# ------------------------------------------------------------ 2: Fyers network error
def test_fyers_network_error_on_place_is_uncertain_not_rejected() -> None:
    from tests.engine_harness import smap

    class Sdk(FakeSdk):
        code = -99

        def place_order(self, data: dict[str, Any]) -> dict[str, Any]:
            return {"s": "error", "code": self.code, "message": "x"}

    sdk = Sdk()
    b = FyersExecutionBroker("A", "T", smap(), lambda: NOW, model=sdk)
    r = OrderRequest(
        client_tag="LAP1261202000001",
        key=KEY,
        side=Side.BUY,
        qty=65,
        order_type=OrderType.LMT,
        limit_price=D("120.60"),
        product=Product.MIS,
    )
    assert asyncio.run(b.place_order(r)).outcome == "UNCERTAIN"
    sdk.code = -50  # documented "invalid parameters": certainly not placed
    assert asyncio.run(b.place_order(r)).outcome == "REJECTED"


# ------------------------------------------------------------ 3: no early re-send
class LaggyLive(PaperBroker):
    """A real broker: the reply is lost and the order shows in the book only later."""

    lookup_settle_s = 15.0

    def __post_init__(self) -> None:
        super().__post_init__()
        self.visible_after: dt.datetime | None = None
        self.places = 0

    async def place_order(self, req: OrderRequest) -> PlaceResult:
        self.places += 1
        self.place_sync(req)
        if self.places == 1:
            self.visible_after = self.now() + dt.timedelta(seconds=10)
            raise TimeoutError("reply lost")
        return PlaceResult(outcome="ACCEPTED")

    async def find_by_tag(self, client_tag: str) -> BrokerOrder | None:
        if self.visible_after and self.now() < self.visible_after:
            return None  # book lag
        return await super().find_by_tag(client_tag)


def test_lookup_waits_for_a_lagging_book_and_never_resends() -> None:
    t = [dt.datetime(2026, 12, 2, 4, 30, tzinfo=dt.UTC)]

    def now() -> dt.datetime:
        return t[0]

    b = LaggyLive(INFO, now, PaperConfig(latency_s=0.0))
    b.on_market(PKEY, Depth(D("120.00"), D("120.50"), 650, 650, D("120.2"), now()))
    r = OrderRouter(b, MemoryStore(), now, lambda a: None)
    seq = itertools.count(1)
    m = PositionMachine(
        "P1",
        65,
        D("0.05"),
        65,
        D("100.00"),
        ExecutionMechanics(),
        lambda: f"PC1261202{next(seq):06d}",
    )
    r.track(m, PKEY)

    async def go() -> None:
        await r.execute("P1", m.start_entry(now(), Quote(D("120.00"), D("120.50"), None, now())))
        for _ in range(8):
            t[0] += dt.timedelta(seconds=2)
            await r.tick()

    asyncio.run(go())
    assert len([o for o in b._orders.values() if o.req.side is Side.BUY]) == 1  # one entry
    assert m.long_qty == 65 and m.state is PositionState.OPEN_PROTECTED


def test_poller_tracks_orders_by_id_and_seeds_from_history() -> None:
    pi = FakePi()
    b = FlattradeBroker(
        "FT0001", "J", symbols(), lambda: NOW, transport=httpx.MockTransport(pi.handler)
    )
    ev: list[Any] = []
    b.set_event_sink(ev.append)

    async def go() -> None:
        from tests.test_flattrade import req

        await b.place_order(req("LAP1261202000001", Side.BUY))
        pi.book[0].update({"status": "COMPLETE", "fillshares": "65", "avgprc": "120.5"})
        p = OrderPoller(b, "LAP1", lambda: NOW)
        p.seed(list(await b.order_book()))  # restart: yesterday's/earlier fills are history
        assert await p.poll() == 0 and ev == []
        await b.place_order(req("LAP1261202000001", Side.BUY))  # same tag, second order
        pi.book[1].update({"fillshares": "65", "avgprc": "121", "status": "COMPLETE"})
        await p.poll()
        assert [(e.kind, e.broker_order_id) for e in ev] == [
            ("ack", pi.book[1]["norenordno"]),
            ("fill", pi.book[1]["norenordno"]),
        ]

    asyncio.run(go())


# ------------------------------------------------------------ 4 + 5: flatten
def test_flatten_never_sells_after_a_stop_fills_during_the_cancel() -> None:
    class StopFillsOnCancel(PaperBroker):
        """The resting stop fills in the instant we try to cancel it."""

        def cancel_sync(self, broker_order_id: str) -> PlaceResult:
            o = self._orders[broker_order_id]
            if o.req.side is Side.SELL and o.working:
                o.filled, o.value = o.qty, o.limit * o.qty
                o.status = BrokerOrderStatus.FILLED
                return PlaceResult(outcome="REJECTED", message="already filled")
            return super().cancel_sync(broker_order_id)

    t = dt.datetime(2026, 12, 2, 4, 30, tzinfo=dt.UTC)
    b = StopFillsOnCancel(INFO, lambda: t, PaperConfig(latency_s=0.0))
    b.on_market(PKEY, Depth(D("120.00"), D("120.50"), 650, 650, D("120.2"), t))
    b.place_sync(
        OrderRequest(
            client_tag="LAP1261202000001",
            key=PKEY,
            side=Side.BUY,
            qty=65,
            order_type=OrderType.LMT,
            limit_price=D("121"),
            product=Product.MIS,
        )
    )
    b.place_sync(
        OrderRequest(
            client_tag="LAP1261202000002",
            key=PKEY,
            side=Side.SELL,
            qty=65,
            order_type=OrderType.SL_LMT,
            limit_price=D("99.5"),
            trigger_price=D("100"),
            product=Product.MIS,
        )
    )

    async def q(k: Any) -> Depth:
        return Depth(D("119.00"), D("119.50"), 650, 650, D("119.2"), t)

    rep = asyncio.run(flatten_broker(b, "REAL", "LAP1", t.date(), q, INFO, pause_s=0))
    assert b._long(PKEY) == 0  # flat, and never short
    assert rep.sold == [] and rep.still_open == []


def test_fyers_broker_gives_instrument_info_for_flatten() -> None:
    from tests.engine_harness import smap

    fy = FyersExecutionBroker("A", "T", smap(), lambda: NOW, model=FakeSdk())
    assert fy.instrument_info(KEY).lot_size == 65


# ------------------------------------------------------------ 6: start-up failure
def test_live_failure_at_start_does_not_take_the_engine_down(
    migrated_engine: Engine, tmp_path: Path
) -> None:
    from tests.engine_harness import Harness, activate

    class Down(PaperBroker):
        async def order_book(self):  # type: ignore[no-untyped-def]
            raise FlattradeError("Server Timeout")

        async def positions(self):  # type: ignore[no-untyped-def]
            raise FlattradeError("Server Timeout")

    activate(migrated_engine)
    t = dt.datetime(2026, 12, 2, 4, 30, tzinfo=dt.UTC)
    h = Harness(migrated_engine, tmp_path, live=Down(INFO, lambda: t, PaperConfig()))
    h.health.exec_login = True
    asyncio.run(h.engine.start())  # must not raise
    assert h.health.exec_login is False
    assert any("real account unavailable" in a.message for a in h.alerts.recent)


# ------------------------------------------------------------ 8: broker errors in the router
def test_cancel_that_errors_is_retried() -> None:
    t = [dt.datetime(2026, 12, 2, 4, 30, tzinfo=dt.UTC)]

    class Flaky(PaperBroker):
        fails = 1

        async def cancel_order(self, broker_order_id: str) -> PlaceResult:
            if self.fails:
                self.fails -= 1
                raise TimeoutError("cancel lost")
            return self.cancel_sync(broker_order_id)

    b = Flaky(INFO, lambda: t[0], PaperConfig(latency_s=0.0))
    b.on_market(PKEY, Depth(D("120.00"), D("120.50"), 650, 650, D("120.2"), t[0]))
    alerts: list[Alert] = []
    r = OrderRouter(b, MemoryStore(), lambda: t[0], alerts.append)
    seq = itertools.count(1)
    m = PositionMachine(
        "P1",
        65,
        D("0.05"),
        65,
        D("100.00"),
        ExecutionMechanics(),
        lambda: f"PC1261202{next(seq):06d}",
    )
    r.track(m, PKEY)

    async def go() -> None:
        b.on_market(PKEY, Depth(D("119.00"), D("125.00"), 650, 650, D("120.2"), t[0]))
        await r.execute("P1", m.start_entry(t[0], Quote(D("119.00"), D("119.50"), None, t[0])))
        entry = next(iter(m.orders.values()))
        await r.execute("P1", [m._cancel(t[0], entry)])  # cancel lost in transit
        assert entry.working
        t[0] += dt.timedelta(seconds=6)
        await r.tick()  # retried

    asyncio.run(go())
    assert m.state is PositionState.CLOSED  # the entry was cancelled on the retry
