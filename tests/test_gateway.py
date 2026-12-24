"""One app address (D120): shared sessions, the gateway, installable-app files."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import httpx2 as httpx
from fastapi.testclient import TestClient

from app.api.auth import REAUTH_S, SESSION_S, Auth, hash_password
from app.api.gateway import forwarded
from app.config.loader import load_config
from app.services.lab_service import COOKIE, Jobs, create_lab_app

PW = "pw-1234567890"


class Clock:
    def __init__(self) -> None:
        self.t = 1_800_000_000.0

    def __call__(self) -> float:
        return self.t


def test_one_login_works_on_both_services(tmp_path: Path) -> None:
    clock = Clock()
    lab = Auth(hash_password(PW), key_path=tmp_path / "session.key", clock=clock)
    engine = Auth(hash_password(PW), tmp_path / "tok", tmp_path / "session.key", clock=clock)
    sid = lab.login(PW)
    assert sid and engine.valid(sid) is not None and engine.fresh(sid)
    clock.t += REAUTH_S + 1
    assert engine.valid(sid) is not None and not engine.fresh(sid)  # real money: log in again
    clock.t += SESSION_S
    assert engine.valid(sid) is None  # expired
    other = Auth(hash_password(PW), key_path=tmp_path / "other.key", clock=clock)
    assert other.valid(lab.login(PW)) is None  # a different key: not accepted
    assert lab.valid(sid[:-1] + ("0" if sid[-1] != "0" else "1")) is None  # tampered
    s2 = lab.login(PW)
    lab.logout(s2)
    assert lab.valid(s2) is None
    if os.name != "nt":  # Windows has no POSIX permission bits
        assert (tmp_path / "session.key").stat().st_mode & 0o077 == 0
    assert lab.login("wrong") is None


def test_which_paths_go_to_the_engine() -> None:
    assert forwarded("/api/status") and forwarded("/ws") and forwarded("/api/strategies")
    assert forwarded("/api/trades")  # the engine's live version while it runs
    for p in ("/api/login", "/api/me", "/api/lab/run", "/api/journal/xlsx", "/api/system", "/"):
        assert not forwarded(p), p
    assert not forwarded("/fyers/callback") and not forwarded("/assets/x.js")


def lab_client(
    tmp_path: Path, engine_up: bool, seen: list[Any], db: Any = None
) -> tuple[TestClient, str]:
    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(
            200, json={"from": "engine", "path": req.url.path}, headers={"x-other": "dropped"}
        )

    from app.api import gateway

    auth = Auth(hash_password(PW), key_path=tmp_path / "session.key")
    app = create_lab_app(load_config(), auth, Jobs(), db=db)
    # swap in a fake engine behind the gateway
    for m in app.user_middleware:
        if m.cls is gateway.GatewayMiddleware:
            gw = m.kwargs["gateway"]
            gw.probe = lambda: engine_up
            gw._transport = httpx.MockTransport(handler)
    c = TestClient(app)
    sid = auth.login(PW)
    assert sid
    c.cookies.set(COOKIE, sid)
    return c, sid


def test_gateway_passes_live_calls_through_with_the_same_session(tmp_path: Path) -> None:
    seen: list[Any] = []
    c, sid = lab_client(tmp_path, True, seen)
    r = c.post("/api/engine/pause?x=1", json={"a": 1}, headers={"X-Algo": "1"})
    assert r.status_code == 200 and r.json() == {"from": "engine", "path": "/api/engine/pause"}
    req = seen[-1]
    assert req.headers["cookie"] == f"sid={sid}"  # the engine's cookie name, same token
    assert req.headers["x-algo"] == "1" and req.url.params["x"] == "1"
    assert json.loads(req.content) == {"a": 1} and "x-other" not in r.headers
    me = c.get("/api/me").json()  # answered locally
    assert me["mode"] == "lab" and me["logged_in"] and len(seen) == 1


def test_gateway_serves_locally_while_the_engine_is_down(
    tmp_path: Path, migrated_engine: Any
) -> None:
    seen: list[Any] = []
    c, _ = lab_client(tmp_path, False, seen, migrated_engine)
    assert c.get("/api/strategies").status_code == 200 and seen == []
    assert c.get("/api/status").status_code == 404  # live-only: the app shows after-hours
    assert c.get("/api/me").json()["engine"] is False


def test_installable_app_files(tmp_path: Path) -> None:
    from app.api.server import STATIC

    if not (STATIC / "sw.js").exists():
        return  # dashboard not built in this checkout
    c, _ = lab_client(tmp_path, False, [])
    sw = c.get("/sw.js")
    assert sw.status_code == 200 and sw.headers["cache-control"] == "no-cache"
    assert "javascript" in sw.headers["content-type"]
    man = c.get("/manifest.webmanifest").json()
    assert man["display"] == "standalone" and man["start_url"] == "/"
    assert c.get("/icon-512.png").headers["content-type"] == "image/png"
    assert c.get("/").headers["cache-control"] == "no-cache"
