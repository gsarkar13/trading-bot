"""Flattrade as the MARKET-DATA broker (D102): live ticks, 1-minute history, quotes and
the option chain, so the server needs no Fyers login on a trading day.

Why: Fyers stopped its refresh-token API (SEBI daily 2FA) and put its web login behind a
Cloudflare anti-bot check (D85/D86), so Fyers needs a person every morning. Flattrade's
documented login runs unattended on the server at 07:00 (D101), so data from Flattrade
means no tap at all. Fyers stays the backup (`routing.live_ticks: [flattrade, fyers]`).

The engine and the recorder were written against the Fyers client; this module speaks
the same small interface (`history`, `quotes`, `option_chain` returning the Fyers
response shape, and a tick stream with `subscribe/start/stop` taking Fyers symbols). The
Fyers symbol master (public, no login) stays the instrument map; Flattrade's own public
scrip master gives each contract's token.

Docs (pi.flattrade.in/docs, read 2026-12-08, BROKER_NOTES.md):
  * TPSeries {uid, exch, token, st, et, intrv} -> [{time "DD-MM-YYYY hh:mm:ss", into,
    inth, intl, intc, intv, oi, ...}] newest first
  * GetQuotes {uid, exch, token} -> {lp, bp1, sp1, bq1, sq1, ...}, one scrip per call
  * GetIndexList {uid, exch} -> {values: [{idxname, token}]}; Nifty 50 26000,
    Nifty Bank 26009, India VIX 26017 in the docs' sample
  * WebSocket wss://piconnect.flattrade.in/PiConnectWSAPI/: connect {t:a, uid, actid,
    source:API, accesstoken} -> {t:ak, s:OK}; touchline {t:t, k:"NSE|26000#NFO|43210"}
    -> acks "tk" then updates "tf" carrying only the fields that changed (lp, bp1, sp1,
    bq1, sq1, v, oi, poi, ft = feed time in epoch seconds); heartbeat {t:h} every 30 s.
The option chain has no prices in Flattrade's GetOptionChain, so it is built from the
live touchline of the contracts around the money (subscribed on demand); IV and delta
are computed here (Black-Scholes) when asked for, as the dashboard does.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import math
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import replace
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx2 as httpx

from app.adapters.base import (
    AdapterError,
    AuthExpiredError,
    InstrumentMappingError,
    RateLimitedError,
    TickData,
)
from app.adapters.flattrade.symbols import FlattradeSymbols
from app.adapters.fyers.symbols import SymbolMap
from app.core.net import ipv4_transport
from app.core.ratelimit import RateLimiter
from app.core.timeutil import IST, from_epoch, ist_dt, to_ist
from app.core.types import InstrumentKey, OptionType
from app.data.bars import Bar

log = logging.getLogger(__name__)
BASE_URL = "https://piconnect.flattrade.in/PiConnectAPI"
WS_URL = "wss://piconnect.flattrade.in/PiConnectWSAPI/"
# docs' GetIndexList sample; checked against the live list at start (`index_tokens`)
INDEX_TOKENS = {"NIFTY": "26000", "BANKNIFTY": "26009", "INDIAVIX": "26017"}
INDEX_NAMES = {"nifty 50": "NIFTY", "nifty bank": "BANKNIFTY", "india vix": "INDIAVIX"}
RISK_FREE = 0.065
HIST_SOURCE, WS_SOURCE = "flattrade_hist", "flattrade_ws"
# A feed time outside [received - 1 day, received + 5 min] is not a real exchange time.
# Seen on the first server run (2026-12-08, after the close): snapshots carried a feed
# time of ~315,513,000 = 1 Jan 1980 00:00 IST, i.e. an EMPTY NSE timestamp (NSE counts
# seconds from 1980). Such a tick would build a candle in 1980: it is dropped instead.
FT_PAST_S, FT_FUTURE_S = 86_400, 300


class FlattradeDataError(AdapterError):
    pass


def _f(v: Any) -> float | None:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def _dec(v: Any) -> Decimal | None:
    try:
        x = Decimal(str(v))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return x if x.is_finite() else None


def _int(v: Any) -> int | None:
    x = _f(v)
    return None if x is None else int(x)


# ------------------------------------------------------------------ instrument map
class FeedMap:
    """InstrumentKey <-> Flattrade (exchange, token)."""

    def __init__(
        self,
        smap: SymbolMap,
        ft: FlattradeSymbols,
        index_tokens: dict[str, str] | None = None,
    ) -> None:
        self.smap, self.ft = smap, ft
        self.index_tokens = dict(index_tokens or INDEX_TOKENS)
        self._back: dict[tuple[str, str], InstrumentKey] = {
            ("NSE", t): InstrumentKey.index(u) for u, t in self.index_tokens.items()
        }
        for i in ft.infos():
            if i.broker_token:
                self._back[("NFO", i.broker_token)] = i.key

    def scrip(self, key: InstrumentKey) -> tuple[str, str]:
        if key.kind == "INDEX":
            t = self.index_tokens.get(str(key.underlying))
            if t is None:
                raise InstrumentMappingError(f"no Flattrade index token for {key.canonical}")
            return "NSE", t
        if key.kind in ("OPT", "FUT"):
            tok = self.ft.info(key).broker_token
            if not tok:
                raise InstrumentMappingError(f"{key.canonical}: no Flattrade token")
            return "NFO", tok
        raise InstrumentMappingError(f"{key.canonical}: not streamed from Flattrade")

    def for_symbol(self, fyers_symbol: str) -> tuple[str, str]:
        return self.scrip(self.smap.key_for(fyers_symbol))

    def key(self, exch: str, token: str) -> InstrumentKey | None:
        return self._back.get((exch, token))


class QuoteCache:
    """Latest touchline fields per scrip (the feed sends only what changed)."""

    def __init__(self) -> None:
        self._d: dict[tuple[str, str], dict[str, Any]] = {}
        self._lock = threading.Lock()

    def update(self, exch: str, token: str, msg: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            cur = self._d.setdefault((exch, token), {})
            cur.update({k: v for k, v in msg.items() if k not in ("t", "e", "tk")})
            return dict(cur)

    def get(self, exch: str, token: str) -> dict[str, Any] | None:
        with self._lock:
            v = self._d.get((exch, token))
            return dict(v) if v is not None else None


# ------------------------------------------------------------------ REST
def parse_tpseries(rows: Any) -> list[Bar]:
    """TPSeries rows -> 1-minute bars, oldest first. `time` is the candle's minute in IST
    (DD-MM-YYYY hh:mm:ss); `ssboe` (epoch) is used when present. Zero-price filler rows
    are dropped."""
    out: dict[dt.datetime, Bar] = {}
    for r in rows if isinstance(rows, list) else []:
        if not isinstance(r, dict) or r.get("stat", "Ok") != "Ok":
            continue
        o, h, lo, c = (_f(r.get(x)) for x in ("into", "inth", "intl", "intc"))
        if not o or not h or not lo or not c:
            continue
        if r.get("ssboe"):
            ts = from_epoch(int(float(r["ssboe"])))
        else:
            try:
                local = dt.datetime.strptime(str(r["time"]) + " +0530", "%d-%m-%Y %H:%M:%S %z")
            except (KeyError, ValueError):
                continue
            ts = local.astimezone(dt.UTC)
        ts = ts.replace(second=0, microsecond=0)
        oi = _int(r.get("oi"))
        out[ts] = Bar(ts, o, h, lo, c, _int(r.get("intv")) or 0, oi or None)
    return [out[t] for t in sorted(out)]


def daily_from_minutes(bars: Sequence[Bar], day: dt.date) -> list[Bar]:
    """One daily bar from the day's 1-minute bars, stamped 00:00 UTC like Fyers'."""
    xs = [b for b in bars if to_ist(b.ts).date() == day]
    if not xs:
        return []
    ts = dt.datetime.combine(day, dt.time(0, 0), dt.UTC)
    return [
        Bar(
            ts,
            xs[0].open,
            max(b.high for b in xs),
            min(b.low for b in xs),
            xs[-1].close,
            sum(b.volume for b in xs),
            xs[-1].oi,
        )
    ]


def implied_vol(price: float, spot: float, strike: float, t: float, call: bool) -> float | None:
    from app.research.options import bs_price

    if price <= 0 or spot <= 0 or t <= 0:
        return None
    intrinsic = max(0.0, spot - strike if call else strike - spot)
    if price <= intrinsic:
        return None
    lo, hi = 0.005, 5.0
    for _ in range(60):
        mid = (lo + hi) / 2
        if bs_price(spot, strike, t, mid, RISK_FREE, call) > price:
            hi = mid
        else:
            lo = mid
    return (lo + hi) / 2


class FlattradeData:
    """Synchronous REST calls (the recorder runs them in a worker thread)."""

    name = "flattrade"
    background_reserve_per_minute = 30
    wait_for_feed_s = 2.0

    def __init__(
        self,
        uid: str,
        token: str,
        fmap: FeedMap,
        cache: QuoteCache,
        limiter: RateLimiter,
        http: httpx.Client | None = None,
        now: Callable[[], dt.datetime] = lambda: dt.datetime.now(dt.UTC),
        base_url: str = BASE_URL,
    ) -> None:
        self.uid, self._token, self.fmap, self.cache = uid, token, fmap, cache
        self._limiter, self.now, self.base_url = limiter, now, base_url
        self._http = http or httpx.Client(timeout=10, transport=ipv4_transport())
        # set by the tick stream: subscribe contracts (Fyers symbols) for the chain
        self.subscribe: Callable[[Sequence[str]], None] | None = None

    # -------------------------------------------------------------- transport
    def _post(self, endpoint: str, data: dict[str, Any], background: bool = False) -> Any:
        if background:
            if not self._limiter.try_acquire(self.background_reserve_per_minute):
                raise RateLimitedError(f"{endpoint}: skipped, keeping request headroom")
        else:
            self._limiter.acquire_blocking()
        body = "jData=" + json.dumps(data, separators=(",", ":")) + "&jKey=" + self._token
        try:
            r = self._http.post(
                f"{self.base_url}/{endpoint}",
                content=body,
                headers={"Content-Type": "application/json"},
            )
        except httpx.HTTPError as e:
            raise FlattradeDataError(f"flattrade {endpoint}: {type(e).__name__}") from None
        try:
            d = r.json()
        except ValueError:
            raise FlattradeDataError(f"flattrade {endpoint}: HTTP {r.status_code}") from None
        if isinstance(d, dict) and d.get("stat") == "Not_Ok":
            emsg = str(d.get("emsg") or "")
            low = emsg.lower()
            if "session" in low and ("expired" in low or "invalid" in low):
                raise AuthExpiredError("Flattrade session expired: log in again")
            if "no data" in low:
                return []
            raise FlattradeDataError(f"flattrade {endpoint}: {emsg[:120]}")
        return d

    # -------------------------------------------------------------- calls
    def index_tokens(self) -> dict[str, str]:
        """NIFTY/BANKNIFTY/INDIAVIX tokens from the live index list (docs' sample values
        if a name is missing)."""
        d = self._post("GetIndexList", {"uid": self.uid, "exch": "NSE"})
        out = dict(INDEX_TOKENS)
        for v in (d.get("values") if isinstance(d, dict) else None) or []:
            u = INDEX_NAMES.get(str(v.get("idxname", "")).strip().lower())
            if u and v.get("token"):
                out[u] = str(v["token"])
        return out

    def history(
        self,
        symbol: str,
        resolution: str,
        start: dt.date,
        end: dt.date,
        cont_flag: bool = False,
        oi_flag: bool = False,
        background: bool = False,
    ) -> list[Bar]:
        """1-minute ("1") or daily ("D", built from the day's minutes) bars. `cont_flag`
        is ignored: the caller already passes the front future's own symbol."""
        exch, tok = self.fmap.for_symbol(symbol)
        st = int(ist_dt(start, dt.time(9, 0)).timestamp())
        et = int(ist_dt(end, dt.time(15, 45)).timestamp())
        rows = self._post(
            "TPSeries",
            {
                "uid": self.uid,
                "exch": exch,
                "token": tok,
                "st": str(st),
                "et": str(et),
                "intrv": "1",
            },
            background=background,
        )
        bars = parse_tpseries(rows)
        if resolution in ("D", "1D"):
            out: list[Bar] = []
            d = start
            while d <= end:
                out += daily_from_minutes(bars, d)
                d += dt.timedelta(days=1)
            return self._official_close(exch, tok, out)
        if resolution != "1":
            raise ValueError(f"resolution {resolution!r} not supported from Flattrade")
        return bars

    def _official_close(self, exch: str, tok: str, daily: list[Bar]) -> list[Bar]:
        """An index's official close is NSE's closing value, not the last minute's close
        (e.g. 8 Dec 2026: 25935.35 vs 25931.25), and pivot/Camarilla/CPR levels are built
        on it (D106). After 15:30 the index quote's `lp` is that value: today's daily bar
        takes it. Past days keep the minute close (the stored official Fyers daily bar,
        where there is one, wins over it in the backtest data)."""
        now = to_ist(self.now())
        if exch != "NSE" or not daily or now.time() < dt.time(15, 31):
            return daily
        last = daily[-1]
        if to_ist(last.ts).date() != now.date():
            return daily
        try:
            lp = _f(self._quote(exch, tok).get("lp"))
        except Exception as e:
            log.warning("official close for %s|%s unavailable: %s", exch, tok, e)
            return daily
        if not lp:
            return daily
        fixed = replace(last, close=lp, high=max(last.high, lp), low=min(last.low, lp))
        return [*daily[:-1], fixed]

    def _quote(self, exch: str, tok: str, background: bool = False) -> dict[str, Any]:
        d = self._post("GetQuotes", {"uid": self.uid, "exch": exch, "token": tok}, background)
        return d if isinstance(d, dict) else {}

    def quotes(self, symbols: Sequence[str]) -> dict[str, Any]:
        """Fyers-shaped {"d": [{"n": symbol, "v": {bid, ask, lp}}]}: the live cache first,
        one GetQuotes call for anything not streamed yet."""
        out = []
        for s in symbols:
            exch, tok = self.fmap.for_symbol(s)
            q = self.cache.get(exch, tok)
            if q is None or _f(q.get("sp1")) in (None, 0.0):
                q = self._quote(exch, tok)
            bid, ask = _f(q.get("bp1")), _f(q.get("sp1"))
            out.append(
                {"n": s, "v": {"bid": bid or None, "ask": ask or None, "lp": _f(q.get("lp"))}}
            )
        return {"s": "ok", "d": out}

    def _price(self, key: InstrumentKey) -> float | None:
        exch, tok = self.fmap.scrip(key)
        q = self.cache.get(exch, tok)
        lp = _f(q.get("lp")) if q else None
        if not lp:
            lp = _f(self._quote(exch, tok).get("lp"))
        return lp or None

    def option_chain(
        self,
        symbol: str,
        strikecount: int,
        expiry_epoch: int | None = None,
        greeks: bool = False,
        background: bool = False,
    ) -> dict[str, Any]:
        """Fyers-shaped option chain from the live touchline: `strikecount` strikes each
        side of the money for one expiry (the nearest if `expiry_epoch` is None)."""
        ukey = self.fmap.smap.key_for(symbol)
        u = str(ukey.underlying)
        now = self.now()
        today = to_ist(now).date()
        expiries = [e for e in self.fmap.smap.option_expiries(u) if e >= today]
        if not expiries:
            raise InstrumentMappingError(f"no option expiries for {u}")
        if expiry_epoch:
            exp = dt.datetime.fromtimestamp(int(expiry_epoch), IST).date()
        else:
            exp = expiries[0]
        spot = self._price(ukey)
        if spot is None:
            raise FlattradeDataError(f"no {u} price yet")
        strikes = self.fmap.smap.strikes(u, exp)
        if not strikes:
            raise InstrumentMappingError(f"no strikes for {u} {exp}")
        atm = min(range(len(strikes)), key=lambda i: abs(float(strikes[i]) - spot))
        keys: list[InstrumentKey] = []
        for k in strikes[max(0, atm - strikecount) : atm + strikecount + 1]:
            for ot in (OptionType.CE, OptionType.PE):
                key = InstrumentKey.option(u, exp, k, ot)
                try:
                    self.fmap.scrip(key)
                    self.fmap.smap.info(key)
                except InstrumentMappingError:
                    continue
                keys.append(key)
        missing = [k for k in keys if self.cache.get(*self.fmap.scrip(k)) is None]
        if missing and self.subscribe is not None:
            self.subscribe([self.fmap.smap.symbol(k) for k in missing])
            until = time.monotonic() + self.wait_for_feed_s
            while time.monotonic() < until and any(
                self.cache.get(*self.fmap.scrip(k)) is None for k in missing
            ):
                time.sleep(0.1)
        t_exp = max(
            1e-6,
            (dt.datetime.combine(exp, dt.time(15, 30), IST) - now).total_seconds()
            / (365 * 24 * 3600),
        )
        rows: list[dict[str, Any]] = [
            {"strike_price": -1, "symbol": symbol, "ltp": spot, "fp": self._future_price(u)}
        ]
        for key in keys:
            q = self.cache.get(*self.fmap.scrip(key))
            if q is None:
                continue
            lp, oi, poi = _f(q.get("lp")), _int(q.get("oi")), _int(q.get("poi"))
            row: dict[str, Any] = {
                "symbol": self.fmap.smap.symbol(key),
                "strike_price": float(key.strike or 0),
                "option_type": key.option_type.value if key.option_type else "",
                "ltp": lp,
                "bid": _f(q.get("bp1")) or None,
                "ask": _f(q.get("sp1")) or None,
                "volume": _int(q.get("v")),
                "oi": oi,
                "oich": (oi - poi) if oi is not None and poi is not None else None,
                "prev_oi": poi,
            }
            if greeks and lp:
                from app.research.options import bs_delta

                call = key.option_type is OptionType.CE
                iv = implied_vol(lp, spot, float(key.strike or 0), t_exp, call)
                if iv is not None:
                    row["greeks"] = {
                        "iv": round(iv * 100, 2),  # percent, as Fyers sends it
                        "delta": round(
                            bs_delta(spot, float(key.strike or 0), t_exp, iv, RISK_FREE, call), 4
                        ),
                    }
            rows.append(row)
        if len(rows) == 1:
            raise FlattradeDataError(f"no live option prices for {u} {exp} yet")
        vix = self.cache.get("NSE", self.fmap.index_tokens.get("INDIAVIX", ""))
        return {
            "s": "ok",
            "data": {
                "optionsChain": rows,
                "expiryData": [
                    {
                        "date": e.strftime("%d-%m-%Y"),
                        "expiry": int(ist_dt(e, dt.time(15, 30)).timestamp()),
                    }
                    for e in expiries[:8]
                ],
                "indiavixData": {"ltp": _f(vix.get("lp")) if vix else None},
            },
        }

    def _future_price(self, u: str) -> float | None:
        try:
            fut = self.fmap.smap.front_future(u, to_ist(self.now()).date(), 0)
            q = self.cache.get(*self.fmap.scrip(fut))
        except Exception:
            return None
        return _f(q.get("lp")) if q else None


# ------------------------------------------------------------------ live ticks
def feed_time_ok(ft: int | None, received: dt.datetime) -> bool:
    if not ft:
        return False
    r = received.timestamp()
    return r - FT_PAST_S <= ft <= r + FT_FUTURE_S


def parse_feed(
    msg: dict[str, Any], fmap: FeedMap, cache: QuoteCache, received: dt.datetime
) -> TickData | None:
    """A touchline ack ("tk") or update ("tf") -> a tick with the exchange feed time.
    Fields not in the update are taken from the cache (the feed sends only changes); an
    update without a price change or a feed time gives no tick (fail closed)."""
    if msg.get("t") not in ("tk", "tf"):
        return None
    exch, tok = str(msg.get("e", "")), str(msg.get("tk", ""))
    key = fmap.key(exch, tok)
    if key is None:
        return None
    q = cache.update(exch, tok, msg)
    if not any(f in msg for f in ("lp", "bp1", "sp1", "v")):
        return None
    ltp, ft = _dec(q.get("lp")), _int(q.get("ft"))
    if not feed_time_ok(ft, received):
        return None
    if ltp is None or ltp <= 0 or not ft:
        return None
    bid, ask = _dec(q.get("bp1")), _dec(q.get("sp1"))
    return TickData(
        key=key,
        exchange_ts=from_epoch(ft),
        received_ts=received,
        ltp=ltp,
        bid=bid if bid else None,
        ask=ask if ask else None,
        bid_qty=_int(q.get("bq1")),
        ask_qty=_int(q.get("sq1")),
        cum_volume=_int(q.get("v")),
        oi=_int(q.get("oi")),
    )


def day_extreme_ticks(
    msg: dict[str, Any], prev: dict[str, Any] | None, fmap: FeedMap, received: dt.datetime
) -> list[TickData]:
    """The touchline sends price SNAPSHOTS (~0.5-1 s apart), so a brief print can be
    missed; it also sends the day's high/low when they change. A new day high (low) that
    is beyond this update's price is a real print the snapshots missed: give it to the
    index's candles as a tick, so a target or stop touched only by that wick is seen
    live as it is in the official candle (D112). Index only; never on the first ack."""
    if msg.get("t") != "tf" or not prev:
        return []
    exch, tok = str(msg.get("e", "")), str(msg.get("tk", ""))
    key = fmap.key(exch, tok)
    if key is None or key.kind != "INDEX":
        return []
    ft = _int(msg.get("ft")) or _int(prev.get("ft"))
    if not feed_time_ok(ft, received):
        return []
    lp = _f(msg.get("lp")) or _f(prev.get("lp"))
    out = []
    for f, up in (("h", True), ("l", False)):
        new, old = _f(msg.get(f)), _f(prev.get(f))
        if new is None or old is None or lp is None:
            continue
        if (up and new > old and new > lp) or (not up and new < old and new < lp):
            out.append(
                TickData(
                    key=key,
                    exchange_ts=from_epoch(ft or 0),
                    received_ts=received,
                    ltp=Decimal(str(new)),
                )
            )
    return out


class FlattradeTickStream:
    """One Flattrade market-data WebSocket in its own thread; reconnects and
    re-subscribes by itself. Callbacks run on that thread: keep them quick."""

    heartbeat_s = 30.0

    def __init__(
        self,
        uid: str,
        token: str,
        fmap: FeedMap,
        cache: QuoteCache,
        on_tick: Callable[[TickData], None],
        on_status: Callable[[str, dict[str, Any]], None],
        url: str = WS_URL,
        app_factory: Any = None,
    ) -> None:
        self.uid, self._token, self.fmap, self.cache = uid, token, fmap, cache
        self._on_tick, self._on_status, self.url = on_tick, on_status, url
        self._scrips: list[str] = []  # "NFO|43210"
        # D116: the per-second archive rides on this connection. Scrips the engine asked
        # for (subscribe) are always passed on; those only the archive added
        # (subscribe_keys) go to `tap` alone, never to the trading loop.
        self._engine_scrips: set[str] = set()
        self._tap_scrips: set[str] = set()
        self.tap: Callable[[TickData], None] | None = None
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._ready = False
        self._ws: Any = None
        self._thread: threading.Thread | None = None
        if app_factory is None:
            import websocket  # type: ignore[import-untyped]

            app_factory = websocket.WebSocketApp
        self._factory = app_factory
        self.auth_failures = 0

    # -------------------------------------------------------------- public
    def subscribe(self, symbols: Sequence[str]) -> None:
        new: list[str] = []
        for s in symbols:
            try:
                exch, tok = self.fmap.for_symbol(s)
            except InstrumentMappingError:
                log.warning("not on Flattrade's feed: %s", s)
                continue
            sc = f"{exch}|{tok}"
            with self._lock:
                self._engine_scrips.add(sc)
                if sc not in self._scrips:
                    self._scrips.append(sc)
                    new.append(sc)
        if new and self._ready:
            self._send({"t": "t", "k": "#".join(new)})

    def subscribe_keys(self, keys: Sequence[InstrumentKey]) -> None:
        """Subscribe for the archive, by instrument key (D116). Scrips the engine has not
        asked for are archive-only: their ticks go to `tap`, not to the engine."""
        new: list[str] = []
        for k in keys:
            try:
                exch, tok = self.fmap.scrip(k)
            except InstrumentMappingError:
                log.warning("not on Flattrade's feed: %s", k.canonical)
                continue
            sc = f"{exch}|{tok}"
            with self._lock:
                if sc not in self._engine_scrips:
                    self._tap_scrips.add(sc)
                if sc not in self._scrips:
                    self._scrips.append(sc)
                    new.append(sc)
        if new and self._ready:
            self._send({"t": "t", "k": "#".join(new)})

    def unsubscribe_keys(self, keys: Sequence[InstrumentKey]) -> None:
        """Drop archive-only scrips; anything the engine asked for stays subscribed."""
        gone: list[str] = []
        for k in keys:
            try:
                exch, tok = self.fmap.scrip(k)
            except InstrumentMappingError:
                continue
            sc = f"{exch}|{tok}"
            with self._lock:
                self._tap_scrips.discard(sc)
                if sc in self._engine_scrips or sc not in self._scrips:
                    continue
                self._scrips.remove(sc)
                gone.append(sc)
        if gone and self._ready:
            self._send({"t": "u", "k": "#".join(gone)})

    def _for_engine(self, msg: dict[str, Any]) -> bool:
        sc = f"{msg.get('e', '')}|{msg.get('tk', '')}"
        with self._lock:
            return sc in self._engine_scrips or sc not in self._tap_scrips

    def _to_tap(self, t: TickData) -> None:
        if self.tap is None:
            return
        try:
            self.tap(t)
        except Exception:  # the archive must never disturb the feed (D116)
            log.exception("archive tap failed")

    @property
    def connected(self) -> bool:
        return self._ready

    @property
    def scrips(self) -> list[str]:
        return list(self._scrips)

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="flattrade-feed", daemon=True)
        self._thread.start()
        threading.Thread(target=self._beat, name="flattrade-beat", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()
        try:
            if self._ws is not None:
                self._ws.close()
        except Exception:
            log.exception("error closing the Flattrade feed")

    # -------------------------------------------------------------- internals
    def _send(self, obj: dict[str, Any]) -> None:
        try:
            if self._ws is not None:
                self._ws.send(json.dumps(obj))
        except Exception as e:
            self._on_status("error", {"send": type(e).__name__})

    def _run(self) -> None:
        backoff = 1.0
        while not self._stop.is_set():
            self._ready = False
            self._ws = self._factory(
                self.url,
                on_open=self._opened,
                on_message=self._message,
                on_error=lambda _ws, e: self._on_status("error", {"error": type(e).__name__}),
                on_close=lambda _ws, *_a: self._on_status("close", {}),
            )
            started = time.monotonic()
            try:
                self._ws.run_forever()
            except Exception as e:
                self._on_status("error", {"error": type(e).__name__})
            if self._stop.is_set():
                break
            if self.auth_failures >= 3:
                self._on_status("error", {"error": "feed login refused 3 times; stopped"})
                break
            backoff = 1.0 if time.monotonic() - started > 60 else min(30.0, backoff * 2)
            self._stop.wait(backoff)

    def _beat(self) -> None:
        while not self._stop.wait(self.heartbeat_s):
            if self._ready:
                self._send({"t": "h"})

    def _opened(self, _ws: Any) -> None:
        self._send(
            {
                "t": "a",
                "uid": self.uid,
                "actid": self.uid,
                "source": "API",
                "accesstoken": self._token,
            }
        )

    def _message(self, _ws: Any, raw: str) -> None:
        try:
            msg = json.loads(raw)
        except ValueError:
            return
        if not isinstance(msg, dict):
            return
        t = msg.get("t")
        if t == "ak":
            if str(msg.get("s", "")).lower() == "ok":
                self.auth_failures = 0
                self._ready = True
                self._on_status("connect", {})
                with self._lock:
                    scrips = list(self._scrips)
                if scrips:  # resubscribe after every (re)connect
                    self._send({"t": "t", "k": "#".join(scrips)})
            else:
                self.auth_failures += 1
                self._on_status("error", {"error": "feed login refused"})
                if self._ws is not None:
                    self._ws.close()
            return
        now = dt.datetime.now(dt.UTC)
        prev = self.cache.get(str(msg.get("e", "")), str(msg.get("tk", ""))) if t == "tf" else None
        tick = parse_feed(msg, self.fmap, self.cache, now)
        engine = self._for_engine(msg)
        for x in day_extreme_ticks(msg, prev, self.fmap, now):
            self._to_tap(x)
            if engine:
                self._on_tick(x)  # before the snapshot, so the minute still closes on it
        if tick is not None:
            self._to_tap(tick)
            if engine:
                self._on_tick(tick)
        elif t not in ("tk", "tf", "hk"):
            self._on_status("message", {"t": t})
