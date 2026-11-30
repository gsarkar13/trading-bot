"""Fyers execution adapter with an SDK stand-in shaped like the v3 docs' samples."""

from __future__ import annotations

import asyncio
import datetime as dt
from decimal import Decimal
from typing import Any

import pytest

from app.adapters.base import AuthExpiredError, BrokerOrderStatus, OrderRequest
from app.adapters.fyers.execution import FyersExecutionBroker, map_status
from app.brokers.poller import OrderPoller
from app.core.types import InstrumentKey, OptionType, OrderType, Product, Side
from tests.engine_harness import smap

D = Decimal
KEY = InstrumentKey.option("NIFTY", dt.date(2026, 12, 8), 24000, OptionType.CE)
NOW = dt.datetime(2026, 12, 2, 4, 30, tzinfo=dt.UTC)


class FakeSdk:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.book: list[dict[str, Any]] = []
        self.next_code: int | None = None
        self.expired = False

    def _r(self, d: dict[str, Any]) -> dict[str, Any]:
        if self.expired:
            return {"s": "error", "code": -16, "message": "token expired"}
        return d

    def place_order(self, data: dict[str, Any]) -> dict[str, Any]:
        self.calls.append(("place", data))
        if self.next_code == 201:
            self.next_code = None
            return {"s": "ok", "code": 201, "message": "not acknowledged"}
        oid = f"2612020000{len(self.book) + 1:04d}"
        self.book.append(
            {
                "id": oid,
                "symbol": data["symbol"],
                "qty": data["qty"],
                "filledQty": 0,
                "remainingQuantity": data["qty"],
                "limitPrice": data["limitPrice"],
                "stopPrice": data["stopPrice"],
                "type": data["type"],
                "side": data["side"],
                "status": 6,
                "tradedPrice": 0,
                "orderTag": "1:" + data["orderTag"],
                "productType": data["productType"],
                "message": "",
            }
        )
        return self._r({"s": "ok", "code": 1101, "message": "Successfully placed order", "id": oid})

    def modify_order(self, data: dict[str, Any]) -> dict[str, Any]:
        self.calls.append(("modify", data))
        return self._r({"s": "ok", "code": 1101, "id": data["id"]})

    def cancel_order(self, data: dict[str, Any]) -> dict[str, Any]:
        self.calls.append(("cancel", data))
        return self._r({"s": "ok", "code": 1103, "id": data["id"]})

    def orderbook(self, data: dict[str, Any] | None = None) -> dict[str, Any]:
        self.calls.append(("orderbook", data))
        book = self.book
        if data and data.get("order_tag"):
            book = [o for o in book if o["orderTag"] == data["order_tag"]]
        return self._r({"s": "ok", "code": 200, "orderBook": book})

    def positions(self) -> dict[str, Any]:
        return self._r(
            {
                "s": "ok",
                "code": 200,
                "netPositions": [
                    {
                        "symbol": "NSE:NIFTY26D0824000CE",
                        "netQty": 65,
                        "netAvg": 120.5,
                        "productType": "INTRADAY",
                        "realized_profit": 0,
                    }
                ],
            }
        )

    def holdings(self) -> dict[str, Any]:
        return self._r(
            {
                "s": "ok",
                "code": 200,
                "holdings": [
                    {
                        "symbol": "NSE:IDEA-EQ",
                        "quantity": 3,
                        "remainingQuantity": 3,
                        "costPrice": 6.48,
                    }
                ],
            }
        )

    def funds(self) -> dict[str, Any]:
        return self._r(
            {
                "s": "ok",
                "code": 200,
                "fund_limit": [
                    {"id": 2, "title": "Utilized Amount", "equityAmount": 7832.5},
                    {"id": 10, "title": "Available Balance", "equityAmount": 42167.5},
                ],
            }
        )


def broker(sdk: FakeSdk) -> FyersExecutionBroker:
    return FyersExecutionBroker("APP-200", "TOKEN", smap(), lambda: NOW, model=sdk)


def req(
    tag: str,
    side: Side,
    typ: OrderType = OrderType.LMT,
    trig: str | None = None,
    limit: str = "120.60",
) -> OrderRequest:
    return OrderRequest(
        client_tag=tag,
        key=KEY,
        side=side,
        qty=65,
        order_type=typ,
        limit_price=D(limit),
        trigger_price=D(trig) if trig else None,
        product=Product.MIS,
    )


def test_place_modify_to_exit_and_201_is_uncertain() -> None:
    sdk = FakeSdk()
    b = broker(sdk)

    async def go() -> None:
        r = await b.place_order(req("LAP1261202000001", Side.BUY))
        assert r.outcome == "ACCEPTED"
        _, data = sdk.calls[-1]
        assert data["symbol"] == "NSE:NIFTY26D0824000CE" and data["type"] == 1
        assert data["side"] == 1 and data["productType"] == "INTRADAY"
        assert data["orderTag"] == "LAP1261202000001" and data["limitPrice"] == 120.6
        s = await b.place_order(
            req("LAP1261202000002", Side.SELL, OrderType.SL_LMT, "100.00", "99.50")
        )
        assert sdk.calls[-1][1]["type"] == 4 and sdk.calls[-1][1]["stopPrice"] == 100.0
        assert s.broker_order_id
        m = await b.modify_order(
            s.broker_order_id, limit_price=D("131.00"), order_type=OrderType.LMT
        )
        assert m.outcome == "ACCEPTED"
        assert sdk.calls[-1] == (
            "modify",
            {"id": s.broker_order_id, "type": 1, "limitPrice": 131.0},
        )
        sdk.next_code = 201
        u = await b.place_order(req("LAP1261202000003", Side.BUY))
        assert u.outcome == "UNCERTAIN"  # check the book before anything else

    asyncio.run(go())


def test_books_and_lookup_by_tag() -> None:
    sdk = FakeSdk()
    b = broker(sdk)

    async def go() -> None:
        await b.place_order(req("LAP1261202000001", Side.BUY))
        sdk.book.append(
            {
                "id": "X",
                "symbol": "NSE:NIFTY26D0824000CE",
                "qty": 65,
                "filledQty": 0,
                "type": 1,
                "side": 1,
                "status": 6,
                "orderTag": "2:Untagged",
            }
        )  # placed in the Fyers app
        sdk.book[0].update({"status": 2, "filledQty": 65, "tradedPrice": 120.55})
        book = await b.order_book()
        assert book[0].client_tag == "LAP1261202000001" and book[0].key == KEY
        assert book[0].status is BrokerOrderStatus.FILLED
        assert book[0].avg_fill_price == D("120.55") and book[1].client_tag is None
        f = await b.find_by_tag("LAP1261202000001")
        assert f is not None and sdk.calls[-1] == ("orderbook", {"order_tag": "1:LAP1261202000001"})
        [p] = await b.positions()
        assert p.key == KEY and p.net_qty == 65 and p.product is Product.MIS
        [h] = await b.holdings()
        assert h.broker_symbol == "NSE:IDEA-EQ" and h.qty == 3 and h.key is None
        fu = await b.funds()
        assert fu.available_cash == D("42167.5") and fu.used_margin == D("7832.5")

    asyncio.run(go())


@pytest.mark.parametrize(
    "code,otype,filled,want",
    [
        (6, 1, 0, BrokerOrderStatus.PENDING),
        (6, 4, 0, BrokerOrderStatus.TRIGGER_PENDING),
        (6, 1, 30, BrokerOrderStatus.PARTIAL),
        (4, 1, 0, BrokerOrderStatus.PENDING),
        (2, 1, 65, BrokerOrderStatus.FILLED),
        (1, 1, 0, BrokerOrderStatus.CANCELLED),
        (7, 1, 0, BrokerOrderStatus.CANCELLED),
        (5, 1, 0, BrokerOrderStatus.REJECTED),
        (3, 1, 0, BrokerOrderStatus.UNKNOWN),
        ("x", 1, 0, BrokerOrderStatus.UNKNOWN),
    ],
)
def test_status_codes(code: Any, otype: int, filled: int, want: BrokerOrderStatus) -> None:
    assert map_status(code, otype, filled) is want


def test_expired_token_and_poller() -> None:
    sdk = FakeSdk()
    b = broker(sdk)
    ev: list[Any] = []
    b.set_event_sink(ev.append)

    async def go() -> None:
        await b.place_order(req("LAP1261202000001", Side.BUY))
        await OrderPoller(b, "LAP1", lambda: NOW).poll()
        assert [e.kind for e in ev] == ["ack"]
        sdk.expired = True
        with pytest.raises(AuthExpiredError):
            await b.order_book()

    asyncio.run(go())
    assert b.session_ok is False
