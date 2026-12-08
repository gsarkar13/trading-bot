"""Pick and open the day's market-data broker (D102).

`routing.live_ticks` lists the data brokers in order of preference, e.g.
[flattrade, fyers]: the first one with a valid login today is used for live ticks,
history, quotes and the option chain. Flattrade logs in by itself at 07:00 (D101), so on
a normal day no one has to touch anything; Fyers (a manual daily login) is the backup.
"""

from __future__ import annotations

import datetime as dt
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.adapters.base import AuthExpiredError, TickData
from app.adapters.fyers.symbols import SymbolMap
from app.config.schema import PlatformConfig
from app.core.ratelimit import RateLimiter

log = logging.getLogger(__name__)

StreamFactory = Callable[[Callable[[TickData], None], Callable[[str, dict[str, Any]], None]], Any]


@dataclass
class DataFeed:
    name: str
    client: Any
    stream_factory: StreamFactory
    expires_at: dt.datetime
    hist_source: str
    ws_source: str
    fyers_token: Any = None  # for Fyers execution, if that is ever routed
    skipped: list[str] = field(default_factory=list)  # why earlier choices were not used


class NoDataLogin(RuntimeError):
    pass


def open_data_feed(
    cfg: PlatformConfig,
    vault: Any,
    smap: SymbolMap,
    now: Callable[[], dt.datetime],
    download: Callable[[str], str] | None = None,
) -> DataFeed:
    skipped: list[str] = []
    fyers_token = _fyers_token(vault, now)
    for name in cfg.routing.live_ticks or ("fyers",):
        try:
            if name == "flattrade":
                feed = _flattrade(cfg, vault, smap, now, download)
            elif name == "fyers":
                feed = _fyers(cfg, smap, fyers_token)
            else:
                skipped.append(f"{name}: unknown data broker")
                continue
        except Exception as e:  # no login today, master unavailable, ...
            skipped.append(f"{name}: {e}"[:200])
            log.warning("data broker %s not used: %s", name, e)
            continue
        feed.fyers_token = fyers_token
        feed.skipped = skipped
        log.info("market data from %s (until %s)", name, feed.expires_at)
        return feed
    raise NoDataLogin("no data broker logged in today: " + "; ".join(skipped))


def _fyers_token(vault: Any, now: Callable[[], dt.datetime]) -> Any:
    from app.adapters.fyers.session import load_token

    try:
        return load_token(vault, now())
    except AuthExpiredError:
        return None


def _fyers(cfg: PlatformConfig, smap: SymbolMap, token: Any) -> DataFeed:
    from app.adapters.fyers.session import make_client
    from app.adapters.fyers.ws import FyersTickStream

    if token is None:
        raise AuthExpiredError("no Fyers login today")

    def factory(
        on_tick: Callable[[TickData], None], on_status: Callable[[str, dict[str, Any]], None]
    ) -> Any:
        return FyersTickStream(
            token.app_id, token.access_token, smap, on_tick, on_status, Path("logs") / "fyers"
        )

    return DataFeed(
        "fyers", make_client(cfg, token), factory, token.expires_at, "fyers_hist", "fyers_ws"
    )


def _flattrade(
    cfg: PlatformConfig,
    vault: Any,
    smap: SymbolMap,
    now: Callable[[], dt.datetime],
    download: Callable[[str], str] | None,
) -> DataFeed:
    from app.adapters.flattrade.auth import VAULT_KEY, FlattradeToken
    from app.adapters.flattrade.data import (
        HIST_SOURCE,
        WS_SOURCE,
        FeedMap,
        FlattradeData,
        FlattradeTickStream,
        QuoteCache,
    )
    from app.adapters.flattrade.symbols import (
        MASTER_URLS,
        FlattradeSymbols,
        parse_nfo_master,
        with_ticks,
    )
    from app.services.execution_setup import _download

    raw = vault.get(VAULT_KEY) if vault is not None else None
    if not raw:
        raise AuthExpiredError("no Flattrade login today")
    tok = FlattradeToken.from_json(raw).require_valid(now())
    get = download or _download
    ft = with_ticks(FlattradeSymbols(parse_nfo_master(get(MASTER_URLS["NFO_INDEX"]))), smap)
    cache = QuoteCache()
    limiter = RateLimiter(10, 120)  # docs: 40/s, 200/min shared with the order-book reads
    client = FlattradeData(tok.client_id, tok.token, FeedMap(smap, ft), cache, limiter, now=now)
    try:  # the session is checked here: a stale token fails now, not at 09:15
        client.fmap = FeedMap(smap, ft, client.index_tokens())
    except AuthExpiredError:
        raise
    except Exception as e:
        log.warning("Flattrade index list unavailable (%s); using the documented tokens", e)

    def factory(
        on_tick: Callable[[TickData], None], on_status: Callable[[str, dict[str, Any]], None]
    ) -> Any:
        stream = FlattradeTickStream(
            tok.client_id, tok.token, client.fmap, cache, on_tick, on_status
        )
        client.subscribe = stream.subscribe  # the option chain subscribes on demand
        return stream

    return DataFeed("flattrade", client, factory, tok.expires_at, HIST_SOURCE, WS_SOURCE)
