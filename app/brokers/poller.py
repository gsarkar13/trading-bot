"""Order events for REST brokers by polling the order book.

The engine's router consumes `BrokerEvent`s (ack, cumulative fill, cancelled, rejected).
The paper and SEMI brokers emit them directly; Flattrade and Fyers report order state
in their order books, so this compares each poll with the last and emits the change.
Only orders tagged by this instance are reported (others are the foreign-order scan's
business, invariant 16). Fills are cumulative, so a missed poll loses nothing.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable

from app.adapters.base import BaseExecutionBroker, BrokerEvent, BrokerOrder, BrokerOrderStatus
from app.core.tags import parse_tag

_ACKED = (
    BrokerOrderStatus.PENDING,
    BrokerOrderStatus.TRIGGER_PENDING,
    BrokerOrderStatus.PARTIAL,
    BrokerOrderStatus.FILLED,
    BrokerOrderStatus.CANCELLED,
)


class OrderPoller:
    def __init__(
        self, broker: BaseExecutionBroker, instance_id: str, now: Callable[[], dt.datetime]
    ) -> None:
        self.broker, self.instance_id, self.now = broker, instance_id, now
        # keyed by BROKER ORDER ID: two orders can carry the same tag (a re-send)
        self._seen: dict[str, tuple[BrokerOrderStatus, int, bool]] = {}

    def seed(self, book: list[BrokerOrder] | tuple[BrokerOrder, ...]) -> None:
        """At start: what the book already shows is history, not news (no replayed
        fills, no false 'untracked fill' alerts after a restart)."""
        for o in book:
            if self._ours(o):
                self._seen[o.broker_order_id] = (o.status, o.filled_qty, True)

    def _ours(self, o: BrokerOrder) -> bool:
        p = parse_tag(o.client_tag) if o.client_tag else None
        return p is not None and p[0] == self.instance_id

    async def poll(self) -> int:
        """One pass; returns the number of events emitted."""
        n = 0
        now = self.now()
        for o in await self.broker.order_book():
            if not self._ours(o) or o.client_tag is None:
                continue
            tag = o.client_tag
            prev_status, prev_filled, acked = self._seen.get(
                o.broker_order_id, (BrokerOrderStatus.UNKNOWN, 0, False)
            )
            # a fill whose average the broker didn't report: use the order's limit
            avg = o.avg_fill_price or (o.limit_price if o.filled_qty else None)
            evs: list[BrokerEvent] = []
            if not acked and o.status in _ACKED:
                evs.append(
                    BrokerEvent(
                        kind="ack", client_tag=tag, broker_order_id=o.broker_order_id, at=now
                    )
                )
                acked = True
            if o.filled_qty > prev_filled and o.status is not BrokerOrderStatus.CANCELLED:
                evs.append(
                    BrokerEvent(
                        kind="fill",
                        client_tag=tag,
                        broker_order_id=o.broker_order_id,
                        at=now,
                        cum_filled=o.filled_qty,
                        avg_price=avg,
                    )
                )
            if (
                o.status is BrokerOrderStatus.CANCELLED
                and prev_status is not BrokerOrderStatus.CANCELLED
            ):
                evs.append(
                    BrokerEvent(
                        kind="cancelled",
                        client_tag=tag,
                        broker_order_id=o.broker_order_id,
                        at=now,
                        cum_filled=o.filled_qty,
                        avg_price=avg,
                    )
                )
            if (
                o.status is BrokerOrderStatus.REJECTED
                and prev_status is not BrokerOrderStatus.REJECTED
            ):
                evs.append(
                    BrokerEvent(
                        kind="rejected",
                        client_tag=tag,
                        broker_order_id=o.broker_order_id,
                        at=now,
                        reason=o.reject_reason or "rejected",
                    )
                )
            self._seen[o.broker_order_id] = (o.status, max(prev_filled, o.filled_qty), acked)
            for ev in evs:
                self.broker._emit(ev)
            n += len(evs)
        return n
