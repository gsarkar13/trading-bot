"""Flattrade adapter against fixtures built from the Pi v2 docs (no network)."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import httpx2 as httpx
import pytest

from app.adapters.base import AuthExpiredError, BrokerOrderStatus, OrderRequest
from app.adapters.flattrade import auth
from app.adapters.flattrade.broker import FlattradeBroker, map_status
from app.adapters.flattrade.symbols import FlattradeSymbols, cross_check, parse_nfo_master
from app.brokers.poller import OrderPoller
from app.core.types import InstrumentKey, OptionType, OrderType, Product, Side
from tests.engine_harness import smap

D = Decimal
FIX = Path(__file__).parent / "fixtures" / "flattrade"
KEY = InstrumentKey.option("NIFTY", dt.date(2026, 12, 8), 24000, OptionType.CE)
NOW = dt.datetime(2026, 12, 2, 4, 30, tzinfo=dt.UTC)


def symbols() -> FlattradeSymbols:
    return FlattradeSymbols(
        parse_nfo_master((FIX / "Nfo_Index_Derivatives_sample.csv").read_text())
    )


# ------------------------------------------------------------ login (docs + token doc)
def test_security_hash_matches_the_official_worked_example() -> None:
    # Flattrade's "Document to get token using API": the three values, concatenated,
    # SHA-256 hashed (example values from that public document, not real keys)
    k, rc = (
        "18efcbf33b13434d98928d06106b85",
        "16f5673c4018ff20.132d5a6daacaeb11ddcdb95abe68bb8ea646f5d7d7d46",
    )
    sec = "2022.7af7d7232dcf4bc39c4ddfb22d388813ab1c7"
    assert auth.security_hash(k, rc, sec) == (
        __import__("hashlib").sha256((k + rc + sec).encode()).hexdigest()
    )
    assert auth.login_url("KEY123") == "https://auth.flattrade.in/?app_key=KEY123"
    assert auth.parse_redirect("https://my.app/cb?request_code=abc123def456ghi789") == (
        "abc123def456ghi789"
    )
    with pytest.raises(auth.FlattradeLoginError):
        auth.parse_redirect("https://my.app/cb?code=200")


def test_token_exchange_and_expiry() -> None:
    seen: dict[str, Any] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen.update(json.loads(req.content))
        return httpx.Response(
            200, json={"token": "T0K", "client": "FT0001", "status": "Ok", "emsg": ""}
        )

    tok, cid = auth.exchange("K", "RC", "S", httpx.Client(transport=httpx.MockTransport(handler)))
    assert (tok, cid) == ("T0K", "FT0001") and seen["api_secret"] == auth.security_hash(
        "K", "RC", "S"
    )

    def refused(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": "Not_Ok", "emsg": "Invalid IP"})

    with pytest.raises(auth.FlattradeLoginError, match="Invalid IP"):
        auth.exchange("K", "RC", "S", httpx.Client(transport=httpx.MockTransport(refused)))
    ist = dt.timezone(dt.timedelta(hours=5, minutes=30))
    assert auth.token_expiry(dt.datetime(2026, 12, 2, 8, 50, tzinfo=ist)) == dt.datetime(
        2026, 12, 3, 5, 0, tzinfo=ist
    ).astimezone(dt.UTC)


# ------------------------------------------------------------ scrip master
def test_master_maps_by_key_and_cross_checks_with_fyers() -> None:
    s = symbols()
    assert s.info(KEY).broker_symbol == "NIFTY08DEC26C24000" and s.info(KEY).lot_size == 65
    assert s.key_for("NIFTY29DEC26F") == InstrumentKey.future("NIFTY", dt.date(2026, 12, 29))
    exps = [dt.date(2026, 12, 1), dt.date(2026, 12, 8)]
    assert cross_check(smap(), s, "NIFTY", 24010.0, exps) == []
    broken = FlattradeSymbols([i for i in s.infos() if i.key != KEY])
    assert cross_check(smap(), broken, "NIFTY", 24010.0, exps) == [
        f"{KEY.canonical}: missing at the execution broker"
    ]


# ------------------------------------------------------------ REST (docs sections 1-2)
class FakePi:
    """Answers like the docs' samples; records every request body."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any], str]] = []
        self.book: list[dict[str, Any]] = []
        self.expired = False

    def handler(self, req: httpx.Request) -> httpx.Response:
        ep = req.url.path.rsplit("/", 1)[-1]
        body = req.content.decode()
        jdata, jkey = body.split("&jKey=")
        data = json.loads(unquote(jdata.removeprefix("jData=")))
        self.calls.append((ep, data, jkey))
        if self.expired:
            return httpx.Response(
                200, json={"stat": "Not_Ok", "emsg": "Session Expired : Invalid Session Key"}
            )
        if ep == "PlaceOrder":
            if data["prctyp"] not in ("LMT", "SL-LMT"):
                return httpx.Response(200, json={"stat": "Not_Ok", "emsg": "bad prctyp"})
            oid = f"2612020000{len(self.book) + 1:04d}"
            self.book.append(
                {
                    "stat": "Ok",
                    "exch": "NFO",
                    "tsym": data["tsym"],
                    "norenordno": oid,
                    "prc": data["prc"],
                    "qty": data["qty"],
                    "prd": "I",
                    "status": "OPEN",
                    "trantype": data["trantype"],
                    "prctyp": data["prctyp"],
                    "fillshares": "0",
                    "avgprc": "0",
                    "remarks": data.get("remarks", ""),
                    "trgprc": data.get("trgprc"),
                }
            )
            return httpx.Response(
                200, json={"stat": "Ok", "norenordno": oid, "request_time": "10:48:03 02-12-2026"}
            )
        if ep == "ModifyOrder":
            o = next(x for x in self.book if x["norenordno"] == data["norenordno"])
            o.update({"prc": data["prc"], "qty": data["qty"], "prctyp": data["prctyp"]})
            return httpx.Response(200, json={"stat": "Ok", "result": data["norenordno"]})
        if ep == "CancelOrder":
            o = next((x for x in self.book if x["norenordno"] == data["norenordno"]), None)
            if o is None:
                return httpx.Response(
                    200, json={"stat": "Not_Ok", "emsg": "Rejected : ORA:Order not found to Cancel"}
                )
            o["status"] = "CANCELED"
            return httpx.Response(200, json={"stat": "Ok", "result": data["norenordno"]})
        if ep == "OrderBook":
            if not self.book:
                return httpx.Response(
                    200, json={"stat": "Not_Ok", "emsg": 'Error Occurred : 5 "no data"'}
                )
            return httpx.Response(200, json=self.book)
        if ep == "PositionBook":
            return httpx.Response(
                200,
                json=[
                    {
                        "stat": "Ok",
                        "exch": "NFO",
                        "tsym": "NIFTY08DEC26C24000",
                        "prd": "I",
                        "netqty": "65",
                        "netavgprc": "120.50",
                        "rpnl": "0.00",
                    }
                ],
            )
        if ep == "Holdings":
            return httpx.Response(
                200,
                json=[
                    {
                        "stat": "Ok",
                        "exch_tsym": [{"exch": "NSE", "token": "22", "tsym": "ACC-EQ"}],
                        "holdqty": "5",
                        "btstqty": "0",
                        "upldprc": "1400.00",
                    }
                ],
            )
        if ep == "Limits":
            return httpx.Response(
                200, json={"stat": "Ok", "cash": "50000.00", "marginused": "7832.50"}
            )
        return httpx.Response(404)


def broker(pi: FakePi) -> FlattradeBroker:
    return FlattradeBroker(
        "FT0001", "JKEY", symbols(), lambda: NOW, transport=httpx.MockTransport(pi.handler)
    )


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


def test_place_modify_to_exit_cancel_follow_the_docs() -> None:
    pi = FakePi()
    b = broker(pi)

    async def go() -> None:
        r = await b.place_order(req("LAP1261202000001", Side.BUY))
        assert r.outcome == "ACCEPTED" and r.broker_order_id
        ep, data, jkey = pi.calls[-1]
        assert ep == "PlaceOrder" and jkey == "JKEY"
        assert data == {
            "uid": "FT0001",
            "actid": "FT0001",
            "exch": "NFO",
            "tsym": "NIFTY08DEC26C24000",
            "qty": "65",
            "prc": "120.6",
            "dscqty": "0",
            "prd": "I",
            "trantype": "B",
            "prctyp": "LMT",
            "ret": "DAY",
            "remarks": "LAP1261202000001",
            "ordersource": "API",
        }
        s = await b.place_order(
            req("LAP1261202000002", Side.SELL, OrderType.SL_LMT, "100.00", "99.50")
        )
        assert pi.calls[-1][1]["trgprc"] == "100" and pi.calls[-1][1]["prctyp"] == "SL-LMT"
        assert s.broker_order_id
        # the resting stop becomes the exit: type LMT, no trigger, total qty
        m = await b.modify_order(
            s.broker_order_id, limit_price=D("131.00"), order_type=OrderType.LMT
        )
        ep, data, _ = pi.calls[-1]
        assert m.outcome == "ACCEPTED" and ep == "ModifyOrder"
        assert data["prctyp"] == "LMT" and "trgprc" not in data and data["qty"] == "65"
        assert data["tsym"] == "NIFTY08DEC26C24000" and data["exch"] == "NFO"
        c = await b.cancel_order("nope")
        assert c.outcome == "REJECTED" and "not found" in (c.message or "")

    asyncio.run(go())


def test_books_positions_holdings_funds_and_empty_book() -> None:
    pi = FakePi()
    b = broker(pi)

    async def go() -> None:
        assert await b.order_book() == []  # "no data" is an empty book, not an error
        await b.place_order(req("LAP1261202000001", Side.BUY))
        pi.book[0].update({"status": "COMPLETE", "fillshares": "65", "avgprc": "120.55"})
        [o] = await b.order_book()
        assert o.client_tag == "LAP1261202000001" and o.key == KEY
        assert o.status is BrokerOrderStatus.FILLED and o.avg_fill_price == D("120.55")
        [p] = await b.positions()
        assert p.key == KEY and p.net_qty == 65 and p.product is Product.MIS
        [h] = await b.holdings()
        assert h.broker_symbol == "ACC-EQ" and h.qty == 5
        f = await b.funds()
        assert f.available_cash == D("50000.00") and f.used_margin == D("7832.50")
        found = await b.find_by_tag("LAP1261202000001")
        assert found is not None and found.filled_qty == 65

    asyncio.run(go())


def test_expired_session_is_reported_not_retried() -> None:
    pi = FakePi()
    pi.expired = True
    b = broker(pi)
    with pytest.raises(AuthExpiredError):
        asyncio.run(b.order_book())
    assert b.session_ok is False


@pytest.mark.parametrize(
    "status,filled,want",
    [
        ("Open", 0, BrokerOrderStatus.PENDING),
        ("OPEN", 30, BrokerOrderStatus.PARTIAL),
        ("TRIGGER_PENDING", 0, BrokerOrderStatus.TRIGGER_PENDING),
        ("COMPLETE", 65, BrokerOrderStatus.FILLED),
        ("CANCELED", 0, BrokerOrderStatus.CANCELLED),
        ("REJECT", 0, BrokerOrderStatus.REJECTED),
        ("REJECTED", 0, BrokerOrderStatus.REJECTED),
        ("SOMETHING_NEW", 0, BrokerOrderStatus.UNKNOWN),
    ],
)
def test_status_mapping_fails_safe(status: str, filled: int, want: BrokerOrderStatus) -> None:
    assert map_status(status, filled) is want


def test_poller_turns_book_changes_into_events() -> None:
    pi = FakePi()
    b = broker(pi)
    events: list[Any] = []
    b.set_event_sink(events.append)
    poll = OrderPoller(b, "LAP1", lambda: NOW)

    async def go() -> None:
        await b.place_order(req("LAP1261202000001", Side.BUY))
        pi.book.append(
            {
                "norenordno": "X",
                "tsym": "NIFTY08DEC26C24000",
                "qty": "65",
                "status": "OPEN",
                "trantype": "B",
                "prctyp": "LMT",
                "fillshares": "0",
                "remarks": "ZZ261202000001",
            }
        )  # another instance
        await poll.poll()
        assert [e.kind for e in events] == ["ack"]
        pi.book[0].update({"fillshares": "30", "avgprc": "120.5"})
        await poll.poll()
        await poll.poll()  # nothing new: no duplicate events
        pi.book[0].update({"fillshares": "65", "status": "COMPLETE"})
        await poll.poll()
        assert [(e.kind, e.cum_filled) for e in events] == [("ack", 0), ("fill", 30), ("fill", 65)]

    asyncio.run(go())


def test_flattrade_connects_over_ipv4_and_explains_invalid_ip() -> None:
    """D98: a server with IPv6 too must reach Flattrade from its registered IPv4; an
    INVALID_IP refusal names the address Flattrade saw."""
    from app.core.net import IPV4_ANY, ipv4_async_transport, ipv4_transport

    assert ipv4_transport()._pool._local_address == IPV4_ANY
    assert ipv4_async_transport()._pool._local_address == IPV4_ANY

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "checkip.amazonaws.com":
            return httpx.Response(200, text="13.127.250.122\n")
        return httpx.Response(200, json={"status": "Not_Ok", "emsg": "Invalid Input : INVALID_IP"})

    with pytest.raises(auth.FlattradeLoginError, match=r"from 13\.127\.250\.122;.*Primary IP"):
        auth.exchange("K", "RC", "S", httpx.Client(transport=httpx.MockTransport(handler)))


def test_a_reasonless_refusal_says_what_came_back_without_secrets() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": "Not_Ok", "token": "", "emsg": ""})

    with pytest.raises(auth.FlattradeLoginError) as e:
        auth.exchange(
            "K" * 32, "RC", "SECRETVALUE123", httpx.Client(transport=httpx.MockTransport(handler))
        )
    m = str(e.value)
    assert "status Not_Ok" in m and "API secret 14 chars" in m and "SECRETVALUE123" not in m


def test_token_reply_with_stat_instead_of_status_is_accepted() -> None:
    """D99: Flattrade's own client reads `stat`; a token under `stat: Ok` is a success."""

    def ok(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"token": "T0K", "client": "FT1", "stat": "Ok", "emsg": ""})

    assert auth.exchange("K", "RC", "S", httpx.Client(transport=httpx.MockTransport(ok))) == (
        "T0K",
        "FT1",
    )

    def bad(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"token": "T0K", "stat": "Not_Ok", "emsg": "x"})

    with pytest.raises(auth.FlattradeLoginError):
        auth.exchange("K", "RC", "S", httpx.Client(transport=httpx.MockTransport(bad)))
