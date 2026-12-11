"""Fyers REST data calls through the official SDK (`fyers-apiv3`), rate limited.

Only data endpoints live here (history, option chain, quotes). Order endpoints come in
Phase 3. Every response is checked: Fyers returns HTTP 200 with {"s": "error"} for many
failures, so status codes alone are not enough.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from app.adapters.base import (
    AdapterError,
    AuthExpiredError,
    InstrumentMappingError,
    RateLimitedError,
)
from app.core.ratelimit import RateLimiter
from app.core.timeutil import from_epoch
from app.data.bars import Bar

AUTH_CODES = {-8, -15, -16, -17}
RATE_CODES = {-429, 429, -360}  # -360: plan limit ("5 requests/second"), seen 2026-12-02
SYMBOL_CODES = {-300}
MAX_INTRADAY_DAYS = 100  # per request (BROKER_NOTES.md)
MAX_DAILY_DAYS = 366


def check(resp: Any, what: str) -> dict[str, Any]:
    if not isinstance(resp, dict):
        raise AdapterError(f"{what}: unexpected response type {type(resp).__name__}")
    if resp.get("s") == "ok":
        return resp
    code = resp.get("code")
    msg = str(resp.get("message", ""))[:200]
    if code in AUTH_CODES:
        raise AuthExpiredError(f"{what}: Fyers auth error {code}: {msg}")
    if code in RATE_CODES or "requests/second" in msg or "rate limit" in msg.lower():
        raise RateLimitedError(f"{what}: Fyers rate limit: {msg}")
    if code in SYMBOL_CODES or "invalid symbol" in msg.lower():
        raise InstrumentMappingError(f"{what}: {msg}")
    raise AdapterError(f"{what}: Fyers error {code}: {msg}")


def parse_candles(resp: dict[str, Any]) -> list[Bar]:
    out = []
    for row in resp.get("candles") or []:
        ts, o, h, low, c, v = row[:6]
        oi = int(row[6]) if len(row) > 6 and row[6] is not None else None
        out.append(Bar(from_epoch(ts), float(o), float(h), float(low), float(c), int(v or 0), oi))
    return out


def chunks(start: dt.date, end: dt.date, days: int) -> list[tuple[dt.date, dt.date]]:
    out, a = [], start
    while a <= end:
        b = min(end, a + dt.timedelta(days=days - 1))
        out.append((a, b))
        a = b + dt.timedelta(days=1)
    return out


class FyersClient:
    """Thin synchronous wrapper. The recorder runs it in a worker thread."""

    def __init__(
        self,
        app_id: str,
        access_token: str,
        limiter: RateLimiter,
        log_dir: Path = Path("logs"),
        model_factory: Callable[..., Any] | None = None,
    ) -> None:
        log_dir.mkdir(parents=True, exist_ok=True)
        if model_factory is None:
            from fyers_apiv3 import fyersModel

            model_factory = fyersModel.FyersModel
        self._m = model_factory(
            client_id=app_id,
            token=access_token,
            is_async=False,
            log_path=str(log_dir),
            log_level="ERROR",
        )
        self._limiter = limiter

    # requests the dashboard may make only while this many per-minute slots stay free
    background_reserve_per_minute = 15

    def _call(
        self,
        what: str,
        fn: Callable[[dict[str, Any]], Any],
        data: dict[str, Any],
        background: bool = False,
    ) -> dict[str, Any]:
        if background:
            if not self._limiter.try_acquire(self.background_reserve_per_minute):
                raise RateLimitedError(f"{what}: skipped, keeping request headroom for trading")
        else:
            self._limiter.acquire_blocking()
        return check(fn(data), what)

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
        limit = MAX_DAILY_DAYS if resolution in ("D", "1D") else MAX_INTRADAY_DAYS
        if (end - start).days + 1 > limit:
            raise ValueError(f"history range > {limit} days; split it with chunks()")
        data = {
            "symbol": symbol,
            "resolution": resolution,
            "date_format": "1",
            "range_from": start.isoformat(),
            "range_to": end.isoformat(),
            "cont_flag": "1" if cont_flag else "0",
            "oi_flag": "1" if oi_flag else "0",
        }
        return parse_candles(
            self._call(f"history {symbol}", self._m.history, data, background=background)
        )

    # ---------------------------------------------------- expired F&O data (D117)
    def expired_expiries(self, underlying: str, a: dt.date, b: dt.date) -> list[dt.date]:
        """Option expiry dates of an underlying (e.g. NSE:NIFTY50-INDEX), <= 366 days."""
        data = {
            "symbol": underlying,
            "range_from": a.isoformat(),
            "range_to": b.isoformat(),
            "date_format": "1",
        }
        r = self._call(f"expiry dates {underlying}", self._m.expiry_dates, data)
        opts = ((r.get("data") or {}).get("expiry_dates") or {}).get("options") or []
        return sorted({dt.date.fromisoformat(str(x)[:10]) for x in opts})

    def expired_contracts(self, underlying: str, expiry: dt.date) -> list[str]:
        data = {"symbol": underlying, "expiry_date": expiry.isoformat()}
        r = self._call(
            f"expired contracts {underlying} {expiry}", self._m.history_underlying_symbols, data
        )
        return list(((r.get("data") or {}).get("contracts") or {}).get("options") or [])

    def expired_candles(
        self, symbol: str, a: dt.date, b: dt.date, resolution: str = "1"
    ) -> dict[str, Any]:
        """Candles of one expired contract: {"columns": [...], "candles": [[...], ...]}.
        `s: no_data` is returned as an empty candle list, not an error."""
        data = {
            "symbol": symbol,
            "resolution": resolution,
            "date_format": "1",
            "range_from": a.isoformat(),
            "range_to": b.isoformat(),
            "include_oi": "1",
        }
        self._limiter.acquire_blocking()
        r = self._m.fno_historical_data(data)
        if isinstance(r, dict) and r.get("s") == "no_data":
            return {"columns": r.get("columns") or [], "candles": []}
        return check(r, f"expired candles {symbol}")

    def option_chain(
        self,
        symbol: str,
        strikecount: int,
        expiry_epoch: int | None = None,
        greeks: bool = False,
        background: bool = False,
    ) -> dict[str, Any]:
        data: dict[str, Any] = {
            "symbol": symbol,
            "strikecount": strikecount,
            "timestamp": str(expiry_epoch) if expiry_epoch else "",
        }
        if greeks:
            data["greeks"] = "1"
        return self._call(f"optionchain {symbol}", self._m.optionchain, data, background=background)

    def quotes(self, symbols: Sequence[str]) -> dict[str, Any]:
        return self._call("quotes", self._m.quotes, {"symbols": ",".join(symbols)})
