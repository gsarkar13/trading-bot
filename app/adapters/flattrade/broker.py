"""Flattrade execution adapter (`BaseExecutionBroker`), docs sections 1.1-1.11, 2.1-2.2.

Requests: POST {base}/{Endpoint}, body `jData=<json>&jKey=<token>`. Replies carry
`stat: Ok | Not_Ok` and `emsg` on failure; an empty book comes back as Not_Ok with
"no data" and is treated as empty. Rate limits (docs 11-12): orders 10/s and 40/min,
other calls 40/s and 200/min; the engine's order limiter is set from config to stay
under the order limits, reads use their own limiter here.

Our client tag goes in `remarks` (docs: "Any tag by user to mark order"); Flattrade
does not state a length limit; ours are 14-16 letters/digits. Order updates come from
polling the order book (`app.brokers.poller`); the order-update WebSocket and the
postback URL are not used (one less moving part; the poller also serves Fyers).
"""

from __future__ import annotations

import datetime as dt
import json
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx2 as httpx

from app.adapters.base import (
    AdapterError,
    AuthExpiredError,
    BaseExecutionBroker,
    BrokerHolding,
    BrokerOrder,
    BrokerOrderStatus,
    BrokerPosition,
    Capability,
    Funds,
    InstrumentInfo,
    OrderRequest,
    PlaceResult,
)
from app.adapters.flattrade.symbols import FlattradeSymbols
from app.core.net import ipv4_async_transport
from app.core.ratelimit import RateLimiter
from app.core.types import InstrumentKey, OrderType, Product, Side

log = logging.getLogger(__name__)
BASE_URL = "https://piconnect.flattrade.in/PiConnectAPI"
PRD = {Product.MIS: "I", Product.CNC: "C", Product.NRML: "M"}
PRD_BACK = {"I": Product.MIS, "C": Product.CNC, "M": Product.NRML}


class FlattradeError(AdapterError):
    pass


def _d(v: Any) -> Decimal | None:
    try:
        x = Decimal(str(v))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return x if x.is_finite() else None


def _i(v: Any) -> int:
    try:
        return int(Decimal(str(v)))
    except (InvalidOperation, ValueError, TypeError):
        return 0


def _px(p: Decimal) -> str:
    return f"{p.normalize():f}"


def map_status(status: str, filled: int) -> BrokerOrderStatus:
    """Flattrade/Noren status text -> ours. The docs show "Open", "REJECT", "COMPLETE"
    and name "New, Replaced, Complete, Rejected"; there is no full list, so anything
    else is UNKNOWN (the engine then looks the order up instead of guessing)."""
    s = status.strip().upper().replace(" ", "_")
    if s.startswith("REJECT"):
        return BrokerOrderStatus.REJECTED
    if s == "COMPLETE":
        return BrokerOrderStatus.FILLED
    if "CANCEL" in s:
        return BrokerOrderStatus.CANCELLED
    if "TRIGGER" in s:
        return BrokerOrderStatus.TRIGGER_PENDING
    if s in (
        "OPEN",
        "PENDING",
        "NEW",
        "REPLACED",
        "VALIDATION_PENDING",
        "PUT_ORDER_REQ_RECEIVED",
        "MODIFIED",
    ):
        return BrokerOrderStatus.PARTIAL if filled > 0 else BrokerOrderStatus.PENDING
    return BrokerOrderStatus.UNKNOWN


@dataclass
class _Meta:
    """What ModifyOrder needs again (it requires tsym, qty, prc, prctyp, ret, exch)."""

    exch: str
    tsym: str
    qty: int
    prc: Decimal
    prctyp: str
    trg: Decimal | None


class FlattradeBroker(BaseExecutionBroker):
    name = "flattrade"
    supports_modify_to_exit = True  # docs 1.2: prctyp (LMT / SL-LMT) can be modified
    lookup_settle_s = 15.0  # an order may take a moment to appear in the book

    def __init__(
        self,
        client_id: str,
        token: str,
        symbols: FlattradeSymbols,
        now: Any,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout_s: float = 5.0,
        base_url: str = BASE_URL,
    ) -> None:
        self.uid = client_id
        self._token = token
        self.symbols = symbols
        self.now = now
        self.base_url = base_url
        # orders must come from the registered static IPv4 (D98)
        self._client = httpx.AsyncClient(
            timeout=timeout_s, transport=transport or ipv4_async_transport()
        )
        self._reads = RateLimiter(20, 180)  # docs: 40/s, 200/min for non-order calls
        self._meta: dict[str, _Meta] = {}
        self.session_ok = True

    def capabilities(self) -> frozenset[Capability]:
        return frozenset({Capability.EXECUTION})

    async def health(self) -> bool:
        return self.session_ok

    # ------------------------------------------------------------ transport
    async def _post(self, endpoint: str, data: dict[str, Any], *, read: bool = True) -> Any:
        if read:
            await self._reads.acquire()
        body = "jData=" + json.dumps(data, separators=(",", ":")) + "&jKey=" + self._token
        try:
            r = await self._client.post(
                f"{self.base_url}/{endpoint}",
                content=body,
                headers={"Content-Type": "application/json"},
            )
        except httpx.TimeoutException:
            raise TimeoutError(f"flattrade {endpoint}: timeout") from None
        except httpx.HTTPError as e:
            raise FlattradeError(f"flattrade {endpoint}: {type(e).__name__}") from None
        try:
            d = r.json()
        except ValueError:
            raise FlattradeError(f"flattrade {endpoint}: HTTP {r.status_code}") from None
        if isinstance(d, dict) and d.get("stat") == "Not_Ok":
            emsg = str(d.get("emsg") or "")
            if "session" in emsg.lower() and (
                "expired" in emsg.lower() or "invalid" in emsg.lower()
            ):
                self.session_ok = False
                raise AuthExpiredError("Flattrade session expired: log in again")
            if "no data" in emsg.lower():
                return []
            if read:
                # never read an error as "empty": that would re-send orders, lose
                # positions at restart and make the flatten think we are flat
                raise FlattradeError(f"flattrade {endpoint}: {emsg[:120]}")
            return d  # order endpoints: Not_Ok is the broker refusing the order
        return d

    # ------------------------------------------------------------ orders
    def _exch(self, key: InstrumentKey) -> str:
        return "NSE" if key.kind == "EQ" else "NFO"

    async def place_order(self, req: OrderRequest) -> PlaceResult:
        info = self.symbols.info(req.key)
        typ = "SL-LMT" if req.order_type is OrderType.SL_LMT else "LMT"
        data: dict[str, Any] = {
            "uid": self.uid,
            "actid": self.uid,
            "exch": self._exch(req.key),
            "tsym": info.broker_symbol,
            "qty": str(req.qty),
            "prc": _px(req.limit_price),
            "dscqty": "0",
            "prd": PRD[req.product],
            "trantype": "B" if req.side is Side.BUY else "S",
            "prctyp": typ,
            "ret": "DAY",
            "remarks": req.client_tag,
            "ordersource": "API",
        }
        if req.trigger_price is not None:
            data["trgprc"] = _px(req.trigger_price)
        try:
            d = await self._post("PlaceOrder", data, read=False)
        except FlattradeError as e:  # it may or may not have reached Flattrade
            return PlaceResult(outcome="UNCERTAIN", message=str(e))
        if isinstance(d, dict) and d.get("stat") == "Ok" and d.get("norenordno"):
            oid = str(d["norenordno"])
            self._meta[oid] = _Meta(
                data["exch"], info.broker_symbol, req.qty, req.limit_price, typ, req.trigger_price
            )
            return PlaceResult(outcome="ACCEPTED", broker_order_id=oid)
        msg = str(d.get("emsg") if isinstance(d, dict) else "unexpected reply")[:200]
        return PlaceResult(outcome="REJECTED", message=msg)

    async def _meta_for(self, oid: str) -> _Meta | None:
        m = self._meta.get(oid)
        if m is None:  # after a restart: rebuild from the order book
            for o in await self._raw_book():
                if str(o.get("norenordno")) == oid:
                    m = _Meta(
                        str(o.get("exch")),
                        str(o.get("tsym")),
                        _i(o.get("qty")),
                        _d(o.get("prc")) or Decimal(0),
                        str(o.get("prctyp") or "LMT"),
                        _d(o.get("trgprc")),
                    )
                    self._meta[oid] = m
        return m

    async def modify_order(
        self,
        broker_order_id: str,
        *,
        limit_price: Decimal | None = None,
        trigger_price: Decimal | None = None,
        qty: int | None = None,
        order_type: OrderType | None = None,
    ) -> PlaceResult:
        m = await self._meta_for(broker_order_id)
        if m is None:
            return PlaceResult(outcome="REJECTED", message="order not found")
        typ = (
            m.prctyp
            if order_type is None
            else ("SL-LMT" if order_type is OrderType.SL_LMT else "LMT")
        )
        prc = limit_price if limit_price is not None else m.prc
        trg = None if typ == "LMT" else (trigger_price if trigger_price is not None else m.trg)
        data: dict[str, Any] = {
            "uid": self.uid,
            "exch": m.exch,
            "norenordno": broker_order_id,
            "tsym": m.tsym,
            # docs: qty is the TOTAL order quantity (open + already filled), never just
            # the pending part
            "qty": str(qty if qty is not None else m.qty),
            "prc": _px(prc),
            "prctyp": typ,
            "ret": "DAY",
        }
        if trg is not None:
            data["trgprc"] = _px(trg)
        d = await self._post("ModifyOrder", data, read=False)
        if isinstance(d, dict) and d.get("stat") == "Ok":
            m.prc, m.prctyp, m.trg = prc, typ, trg
            if qty is not None:
                m.qty = qty
            return PlaceResult(outcome="ACCEPTED", broker_order_id=broker_order_id)
        return PlaceResult(
            outcome="REJECTED",
            broker_order_id=broker_order_id,
            message=str(d.get("emsg") if isinstance(d, dict) else "?")[:200],
        )

    async def cancel_order(self, broker_order_id: str) -> PlaceResult:
        d = await self._post(
            "CancelOrder", {"uid": self.uid, "norenordno": broker_order_id}, read=False
        )
        if isinstance(d, dict) and d.get("stat") == "Ok":
            return PlaceResult(outcome="ACCEPTED", broker_order_id=broker_order_id)
        return PlaceResult(
            outcome="REJECTED",
            broker_order_id=broker_order_id,
            message=str(d.get("emsg") if isinstance(d, dict) else "?")[:200],
        )

    # ------------------------------------------------------------ books
    async def _raw_book(self) -> list[dict[str, Any]]:
        d = await self._post("OrderBook", {"uid": self.uid})
        return [x for x in d if isinstance(x, dict)] if isinstance(d, list) else []

    async def order_book(self) -> Sequence[BrokerOrder]:
        out = []
        for o in await self._raw_book():
            filled = _i(o.get("fillshares"))
            tsym = str(o.get("tsym") or "")
            out.append(
                BrokerOrder(
                    broker_order_id=str(o.get("norenordno")),
                    client_tag=(str(o.get("remarks")).strip() or None)
                    if o.get("remarks")
                    else None,
                    key=self.symbols.key_for(tsym),
                    side=Side.BUY if o.get("trantype") == "B" else Side.SELL,
                    qty=_i(o.get("qty")),
                    filled_qty=filled,
                    avg_fill_price=_d(o.get("avgprc")) if filled else None,
                    limit_price=_d(o.get("prc")),
                    trigger_price=_d(o.get("trgprc")),
                    order_type=str(o.get("prctyp") or ""),
                    status=map_status(str(o.get("status") or ""), filled),
                    reject_reason=str(o.get("rejreason"))[:200] if o.get("rejreason") else None,
                    updated_at=self.now(),
                )
            )
        return out

    async def positions(self) -> Sequence[BrokerPosition]:
        d = await self._post("PositionBook", {"uid": self.uid, "actid": self.uid})
        out = []
        for p in d if isinstance(d, list) else []:
            q = _i(p.get("netqty"))
            if not q:
                continue
            tsym = str(p.get("tsym") or "")
            out.append(
                BrokerPosition(
                    key=self.symbols.key_for(tsym),
                    broker_symbol=tsym,
                    # the docs' sample has no `prd`; we only ever trade MIS, and selling a
                    # MIS long as NRML would open a separate short leg
                    product=PRD_BACK.get(str(p.get("prd")), Product.MIS),
                    net_qty=q,
                    avg_price=_d(p.get("netavgprc")),
                    realized_pnl=_d(p.get("rpnl")),
                )
            )
        return out

    async def holdings(self) -> Sequence[BrokerHolding]:
        d = await self._post("Holdings", {"uid": self.uid, "actid": self.uid, "prd": "C"})
        out = []
        for h in d if isinstance(d, list) else []:
            syms = h.get("exch_tsym") or []
            nse: dict[str, Any] = next(
                (x for x in syms if x.get("exch") == "NSE"), syms[0] if syms else {}
            )
            tsym = str(nse.get("tsym") or "")
            out.append(
                BrokerHolding(
                    key=self.symbols.key_for(tsym),
                    broker_symbol=tsym,
                    qty=_i(h.get("holdqty")) + _i(h.get("btstqty")),
                    avg_price=_d(h.get("upldprc")),
                )
            )
        return out

    async def funds(self) -> Funds:
        d = await self._post("Limits", {"uid": self.uid, "actid": self.uid})
        if not isinstance(d, dict) or d.get("stat") != "Ok":
            raise FlattradeError("limits unavailable")
        return Funds(
            available_cash=_d(d.get("cash")) or Decimal(0), used_margin=_d(d.get("marginused"))
        )

    async def instrument_master(self, trading_date: dt.date) -> Sequence[InstrumentInfo]:
        return self.symbols.infos()

    def instrument_info(self, key: InstrumentKey) -> InstrumentInfo:
        return self.symbols.info(key)

    async def close(self) -> None:
        await self._client.aclose()
