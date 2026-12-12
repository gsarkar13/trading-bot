"""One app address (D120): the always-on service passes the live dashboard through.

While the engine runs (port 8600 on this host), requests to the always-on service that
belong to the live dashboard - `/api/...` except the ones it answers itself, and the
`/ws` status feed - are forwarded to the engine with the browser's own session (both
processes share the session key, `app/api/auth.py`). So the trader keeps ONE address,
one login and one installed app: live while the market is open, history and the Lab
otherwise. Real-money actions still need the engine's own fresh-login check.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import socket
import time
from collections.abc import Callable
from typing import Any

from fastapi import FastAPI, Request, WebSocket
from fastapi.responses import Response
from starlette.types import ASGIApp, Receive, Scope, Send

log = logging.getLogger("gateway")

# answered by the always-on service itself, engine or not (heavy or lab-only work stays
# out of the trading process)
LOCAL = (
    "/api/login",
    "/api/logout",
    "/api/me",
    "/api/lab",
    "/api/journal",
    "/api/system",
    "/api/sync",
    "/fyers/",
)
HOP = {"host", "content-length", "connection", "keep-alive", "transfer-encoding", "cookie"}


class EngineProbe:
    """Is the engine's dashboard up? A cheap TCP connect, cached for a few seconds."""

    def __init__(self, port: int, host: str = "127.0.0.1", ttl: float = 3.0) -> None:
        self.port, self.host, self.ttl = port, host, ttl
        self._at, self._up = 0.0, False

    def up(self) -> bool:
        now = time.monotonic()
        if now - self._at > self.ttl:
            self._at = now
            try:
                with socket.create_connection((self.host, self.port), timeout=0.3):
                    self._up = True
            except OSError:
                self._up = False
        return self._up


def forwarded(path: str) -> bool:
    return (path.startswith("/api/") or path == "/ws") and not path.startswith(LOCAL)


class Gateway:
    def __init__(
        self,
        engine_port: int,
        cookie: str,
        probe: Callable[[], bool] | None = None,
        transport: Any = None,
        valid: Callable[[str | None], bool] = lambda sid: bool(sid),
    ) -> None:
        self.base = f"http://127.0.0.1:{engine_port}"
        self.ws_base = f"ws://127.0.0.1:{engine_port}"
        self.cookie = cookie  # the always-on service's session cookie name
        self.probe = probe or EngineProbe(engine_port).up
        self._transport = transport
        self.valid = valid  # the always-on service's own session check

    def _headers(self, headers: Any, sid: str | None) -> dict[str, str]:
        out = {k: v for k, v in headers.items() if k.lower() not in HOP}
        if sid:
            out["cookie"] = f"sid={sid}"  # the engine's cookie name; same signed token
        return out

    async def http(self, request: Request) -> Response:
        import httpx2 as httpx

        body = await request.body()
        async with httpx.AsyncClient(
            base_url=self.base, timeout=30.0, transport=self._transport
        ) as c:
            r = await c.request(
                request.method,
                request.url.path,
                params=list(request.query_params.multi_items()),
                content=body,
                headers=self._headers(request.headers, request.cookies.get(self.cookie)),
            )
        keep = {
            k: v
            for k, v in r.headers.items()
            if k.lower() in ("content-type", "content-disposition", "cache-control")
        }
        return Response(r.content, status_code=r.status_code, headers=keep)

    async def ws(self, socket_: WebSocket) -> None:  # pragma: no cover - needs a live engine
        from urllib.parse import urlparse

        import websockets

        origin = socket_.headers.get("origin")
        if origin is not None and urlparse(origin).netloc != socket_.headers.get("host"):
            await socket_.close(code=4403)  # another website trying to read our status
            return
        sid = socket_.cookies.get(self.cookie)
        await socket_.accept()
        if not self.valid(sid):
            await socket_.close(code=4401)  # the app shows its login page
            return
        try:
            upstream = await websockets.connect(
                f"{self.ws_base}/ws",
                additional_headers={"Cookie": f"sid={sid}"} if sid else None,
                open_timeout=5,
            )
        except Exception:
            await socket_.close(code=1013)  # engine gone: the app reconnects / switches
            return

        async def down() -> None:
            async for msg in upstream:
                await socket_.send_text(msg if isinstance(msg, str) else msg.decode())

        async def up() -> None:
            while True:
                m = await socket_.receive_text()
                await upstream.send(m)

        tasks = [asyncio.create_task(down()), asyncio.create_task(up())]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in tasks:
                t.cancel()
            await upstream.close()
            with contextlib.suppress(Exception):
                await socket_.close(code=getattr(upstream, "close_code", None) or 1000)


class GatewayMiddleware:
    """ASGI middleware: forwards live-dashboard paths while the engine is up; everything
    else (and everything while it is down) goes to the always-on service's own routes."""

    def __init__(self, app: ASGIApp, gateway: Gateway) -> None:
        self.app, self.gw = app, gateway

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket") or not forwarded(scope["path"]):
            await self.app(scope, receive, send)
            return
        if not self.gw.probe():
            await self.app(scope, receive, send)
            return
        if scope["type"] == "websocket":
            await self.gw.ws(WebSocket(scope, receive, send))
            return
        resp = await self.gw.http(Request(scope, receive))
        await resp(scope, receive, send)


def install(app: FastAPI, engine_port: int, cookie: str, **kw: Any) -> Gateway:
    gw = Gateway(engine_port, cookie, **kw)
    app.add_middleware(GatewayMiddleware, gateway=gw)
    return gw
