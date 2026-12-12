"""Backtest Lab service: an always-on, read-only web app (default port 8601). It also
serves the after-hours view (D82): the dashboard's Ledger, Events, Strategies, Review and
Charts pages read straight from the database, so they can be looked at in the evening
and at weekends while the trading engine (and its dashboard on 8600) is off.

The trading dashboard lives inside the engine and stops after the close; backtests are
wanted in the evening and at weekends, so the lab has its own small service. It:
  * serves the same dashboard page in "lab mode" (only the Backtest screen)
  * lists the strategy catalog, starts a backtest as a separate low-priority process
    (`nice`), never during market hours on weekdays (08:30-15:45 IST: such a request is
    queued and starts by itself at 15:45), one at a time
  * lists finished reports and downloads the spreadsheets
It never touches orders, brokers or the vault; it only reads the candle database.
Login: the dashboard password (its own session cookie, `lab_sid`).
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import os
import re
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from sqlalchemy import Engine
from starlette.middleware.trustedhost import TrustedHostMiddleware

from app.api.auth import Auth
from app.api.server import NO_CACHE, add_app_files
from app.config.loader import REPO_ROOT, load_config
from app.config.schema import PlatformConfig
from app.core.timeutil import IST

log = logging.getLogger("lab")
STATIC = REPO_ROOT / "app" / "api" / "static"
REPORTS = REPO_ROOT / "reports" / "lab"
STATUS = REPO_ROOT / "data" / "lab" / "status.json"
NAME_RE = re.compile(r"^lab_[0-9A-Za-z_\-]+\.(xlsx|json)$")
COOKIE = "lab_sid"


class Pw(BaseModel):
    password: str


class RunReq(BaseModel):
    ids: list[str]
    date_from: dt.date | None = None
    date_to: dt.date | None = None


def market_hours(now: dt.datetime) -> bool:
    t = now.astimezone(IST)
    return t.weekday() < 5 and dt.time(8, 30) <= t.time() < dt.time(15, 45)


class Jobs:
    """One running backtest at a time, plus at most one queued for after the close."""

    def __init__(self, now: Any = lambda: dt.datetime.now(dt.UTC), anytime: bool = False) -> None:
        self.now = now
        # a research laptop (D121) runs backtests at once; the trading server waits for
        # the close so a backtest never competes with the engine
        self.anytime = anytime
        self.proc: subprocess.Popen[bytes] | None = None
        self.pending: dict[str, Any] | None = None
        self.current: dict[str, Any] | None = None

    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def submit(self, ids: list[str], a: dt.date | None, b: dt.date | None) -> dict[str, Any]:
        if self.running():
            raise HTTPException(409, "a backtest is already running; wait for it to finish")
        job = {
            "job": uuid.uuid4().hex[:8],
            "ids": ids,
            "from": a.isoformat() if a else None,
            "to": b.isoformat() if b else None,
            "requested": self.now().astimezone(IST).isoformat(timespec="seconds"),
        }
        if market_hours(self.now()) and not self.anytime:
            self.pending = job
            return {**job, "state": "queued", "note": "market hours: starts by itself at 15:45 IST"}
        self._start(job)
        return {**job, "state": "started"}

    def _start(self, job: dict[str, Any]) -> None:
        cmd = [
            sys.executable,
            "-m",
            "app.tools.lab",
            "run",
            "--ids",
            ",".join(job["ids"]),
            "--job",
            job["job"],
        ]
        if job["from"]:
            cmd += ["--from", job["from"]]
        if job["to"]:
            cmd += ["--to", job["to"]]
        if os.name != "nt":
            cmd = ["nice", "-n", "19", *cmd]  # never compete with anything else on the box
        REPORTS.mkdir(parents=True, exist_ok=True)
        out = open(REPORTS / "last_run.log", "wb")  # noqa: SIM115 - handed to the child
        self.proc = subprocess.Popen(cmd, cwd=REPO_ROOT, stdout=out, stderr=subprocess.STDOUT)  # noqa: S603 - fixed argv, validated ids
        self.current, self.pending = job, None
        log.info("backtest job %s started: %d strategies", job["job"], len(job["ids"]))

    def tick(self) -> None:
        """Called every 30 s: start a queued job once the market has closed."""
        if self.pending and not self.running() and (self.anytime or not market_hours(self.now())):
            self._start(self.pending)

    def status(self) -> dict[str, Any]:
        st: dict[str, Any] = {}
        if STATUS.exists():
            try:
                st = json.loads(STATUS.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                st = {}
        if self.current and not self.running() and st.get("job") != self.current["job"]:
            st = {
                "state": "failed",
                "error": "the backtest process ended early; see reports/lab/last_run.log",
            }
        return {
            "running": self.running(),
            "pending": self.pending,
            "market_hours": market_hours(self.now()),
            "progress": st,
        }


def reports_list() -> list[dict[str, Any]]:
    out = []
    for j in sorted(REPORTS.glob("lab_*.json"), reverse=True)[:30]:
        try:
            s = json.loads(j.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        out.append(s)
    return out


def create_lab_app(
    cfg: PlatformConfig,
    auth: Auth,
    jobs: Jobs,
    db: Engine | None = None,
    gateway: bool = False,
) -> FastAPI:
    from app.api.history import register_after_hours, register_history, register_strategy_chart
    from app.db.session import make_engine
    from app.research.lab.catalog import full_catalog

    app = FastAPI(title="algo-lab", docs_url=None, redoc_url=None, openapi_url=None)
    # DNS rebinding protection, as on the dashboard
    hosts = [
        cfg.dashboard.bind_host,
        *cfg.dashboard.extra_bind_hosts,
        "localhost",
        "127.0.0.1",
        "testserver",
        # `tailscale serve` (D87): the server's https name on the trader's own tailnet,
        # e.g. algo-server.tail1234.ts.net - only the trader's devices can reach it
        "*.ts.net",
    ]
    # one app address (D120): while the engine runs, its live API and status feed are
    # passed through. Added before the host check so that check still runs first.
    from app.api.gateway import EngineProbe, install

    probe = EngineProbe(cfg.dashboard.port).up if gateway else (lambda: False)
    install(
        app,
        cfg.dashboard.port,
        COOKIE,
        probe=probe,
        valid=lambda sid: auth.valid(sid) is not None,
    )
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=hosts)
    catalog = full_catalog(cfg)
    known = {d.id for d in catalog}

    def who(request: Request) -> str:
        if auth.required and auth.valid(request.cookies.get(COOKIE)) is None:
            raise HTTPException(401, "login required")
        return "owner"

    def csrf(request: Request) -> None:
        if request.headers.get("X-Algo") != "1":
            raise HTTPException(403, "missing X-Algo header")

    @app.post("/api/login")
    async def login(body: Pw, response: Response, _: None = Depends(csrf)) -> dict[str, Any]:
        sid = auth.login(body.password)
        if sid is None:
            raise HTTPException(401, "wrong password (5 failures lock login for 5 minutes)")
        response.set_cookie(COOKIE, sid, httponly=True, samesite="strict", max_age=12 * 3600)
        return {"ok": True}

    @app.post("/api/logout")
    async def logout(
        request: Request, response: Response, _: None = Depends(csrf)
    ) -> dict[str, Any]:
        auth.logout(request.cookies.get(COOKIE))
        response.delete_cookie(COOKIE)
        return {"ok": True}

    @app.get("/api/me")
    async def me(request: Request) -> dict[str, Any]:
        return {
            "mode": "lab",
            "logged_in": not auth.required or auth.valid(request.cookies.get(COOKIE)) is not None,
            "engine": probe(),  # the live dashboard is reachable through this address
        }

    # the after-hours view (D82): the dashboard's history pages, read-only, 24x7
    hdb = db or make_engine(cfg.database.url, cfg.database.sqlite_busy_timeout_ms)

    def now() -> dt.datetime:
        return dt.datetime.now(dt.UTC)

    register_history(app, hdb, who)
    from app.api.journal_routes import register_journal

    register_journal(app, hdb, who)  # the detailed journal (D114)
    from app.api.system_routes import register_system

    register_system(app, cfg, who)  # server health (D115)
    from app.api.sync_routes import register_sync

    register_sync(app, REPORTS)  # laptop research node (D121), sync key only
    register_strategy_chart(app, hdb, cfg, who, now)
    register_after_hours(app, hdb, cfg, who, now)

    @app.get("/fyers/callback", response_class=HTMLResponse)
    async def fyers_callback(request: Request) -> HTMLResponse:
        """Where Fyers sends the phone's browser after the trader's daily login (D87):
        finishes the login on THIS server, so nothing is copied or pasted. No lab login
        needed: only a redirect carrying the state of a link we issued in the last 15
        minutes is accepted (single use)."""
        from app.adapters.fyers import login_state

        q = request.query_params
        if q.get("s", "ok").lower() != "ok":
            return _page("Fyers did not log you in", str(q.get("message") or "")[:200], 400)
        if not login_state.consume(q.get("state"), dt.datetime.now(dt.UTC)):
            return _page(
                "This login link is no longer valid",
                "Ask the bot for a new one (/login) and use it within 15 minutes.",
                400,
            )
        try:
            exp = await asyncio.to_thread(_finish_fyers, cfg, str(request.url))
        except Exception as e:
            log.warning("fyers callback: %s", type(e).__name__)
            return _page("Login failed", f"{type(e).__name__}: {str(e)[:160]}", 502)
        when = exp.astimezone(IST).strftime("%a %d %b %H:%M")
        await _notify(cfg, f"✅ Fyers logged in from your phone, valid until {when} IST.")
        return _page("✅ Logged in to Fyers", f"Valid until {when} IST. You can close this page.")

    @app.get("/api/lab/catalog")
    async def cat(_: str = Depends(who)) -> list[dict[str, Any]]:
        return [
            {
                "id": d.id,
                "name": d.name,
                "family": d.family,
                "description": d.description,
                "production": d.production,
                "bucket": d.bucket,
            }
            for d in catalog
        ]

    @app.get("/api/lab/status")
    async def status(_: str = Depends(who)) -> dict[str, Any]:
        return jobs.status()

    @app.post("/api/lab/run")
    async def run(body: RunReq, _: str = Depends(who), __: None = Depends(csrf)) -> dict[str, Any]:
        ids = [i for i in body.ids if i in known]
        if not ids:
            raise HTTPException(400, "select at least one strategy")
        if body.date_from and body.date_to and body.date_from > body.date_to:
            raise HTTPException(400, "'from' is after 'to'")
        return jobs.submit(ids, body.date_from, body.date_to)

    @app.get("/api/lab/reports")
    async def reports(_: str = Depends(who)) -> list[dict[str, Any]]:
        return reports_list()

    @app.get("/api/lab/file/{name}")
    async def file(name: str, _: str = Depends(who)) -> FileResponse:
        p = REPORTS / name
        if not NAME_RE.match(name) or not p.is_file():
            raise HTTPException(404, "no such report")
        return FileResponse(p, filename=name)

    @app.exception_handler(HTTPException)
    async def http_err(_: Request, exc: HTTPException) -> JSONResponse:
        return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)

    if STATIC.exists():
        app.mount("/assets", StaticFiles(directory=STATIC / "assets"), name="assets")

        @app.get("/")
        async def index() -> FileResponse:
            return FileResponse(STATIC / "index.html", headers=NO_CACHE)

        add_app_files(app, STATIC)

    return app


def _page(title: str, text: str, status: int = 200) -> HTMLResponse:
    import html

    body = (
        "<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'>"
        f"<title>{html.escape(title)}</title><body style='font-family:system-ui;padding:24px;"
        f"background:#0f172a;color:#e2e8f0'><h2>{html.escape(title)}</h2>"
        f"<p>{html.escape(text)}</p></body>"
    )
    return HTMLResponse(body, status_code=status)


def _finish_fyers(cfg: PlatformConfig, url: str) -> dt.datetime:
    from app.config.secrets import Secrets
    from app.tools.login import finish_login

    # the state was already checked (and used up) by the callback
    return finish_login(cfg, Secrets(), url, None)


async def _notify(cfg: PlatformConfig, text: str) -> None:
    from app.config.secrets import Secrets
    from app.tools.boot_alert import _send

    sec = Secrets()
    chat = cfg.telegram.owner_chat_id
    if cfg.telegram.enabled and sec.telegram_bot_token is not None and chat is not None:
        try:
            await _send(sec.telegram_bot_token.get_secret_value(), chat, text)
        except Exception:
            log.warning("telegram notice failed")


def main() -> int:  # pragma: no cover - a long-running service
    import uvicorn

    from app.config.secrets import Secrets
    from app.core.logsetup import setup_logging

    setup_logging(Path("logs") / f"lab-{dt.datetime.now(IST):%Y%m%d}.log")
    cfg = load_config()
    sec = Secrets()
    h = sec.dashboard_password_hash.get_secret_value() if sec.dashboard_password_hash else None
    auth = Auth(h, key_path=Path("data") / "session.key")  # shared with the engine (D120)
    jobs = Jobs(anytime=cfg.instance.instance_role.value == "research" and os.name == "nt")
    app = create_lab_app(cfg, auth, jobs, gateway=True)
    d = cfg.dashboard
    hosts = [d.bind_host, *(d.extra_bind_hosts if h else ())]

    async def serve() -> None:
        servers = [
            uvicorn.Server(uvicorn.Config(app, host=x, port=d.lab_port, log_level="warning"))
            for x in hosts
        ]

        async def ticker() -> None:
            while True:
                jobs.tick()
                await asyncio.sleep(30)

        await asyncio.gather(*(s.serve() for s in servers), ticker())

    log.info("Backtest Lab on %s port %d", ", ".join(hosts), d.lab_port)
    asyncio.run(serve())
    return 0


if __name__ == "__main__":
    sys.exit(main())
