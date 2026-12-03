"""FastAPI app: the dashboard's JSON API, a WebSocket status push and the static UI.

Runs on the engine's event loop. Handlers only read engine state or call short engine
methods; nothing here blocks tick processing for long (section 14.1).

Security (section 15):
  * binds to 127.0.0.1 by default; Tailscale IP via `dashboard.extra_bind_hosts`
  * login with a scrypt-hashed password; real-money actions need a fresh login
  * every POST needs the `X-Algo: 1` header (no CORS is enabled, so another site
    can't send it: CSRF guard)
  * secrets are never returned: the settings view shows only whether a key is set and
    its last 4 characters
"""

from __future__ import annotations

import asyncio
import datetime as dt
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fastapi import Depends, FastAPI, HTTPException, Request, Response, WebSocket
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session
from starlette.middleware.trustedhost import TrustedHostMiddleware

import app.strategies.plugins  # noqa: F401 - registers implemented strategies
from app.ai.advisor import what_if
from app.api.auth import Auth
from app.config.schema import PlatformConfig
from app.config.secrets import Secrets
from app.core.timeutil import IST, in_session, to_ist
from app.core.types import InstrumentKey, Mode
from app.data.bars import Bar
from app.data.resample import daily, resample
from app.data.store import load_bars
from app.db.models import (
    AIVerdict,
    EventLog,
    JournalEOD,
    RiskState,
    SignalRow,
    StrategyGateReport,
    Trade,
)
from app.db.models import Position as PositionRow
from app.engine.engine import TradingEngine
from app.engine.gate import evaluate_all, override_phrase
from app.engine.gate import override as gate_override_fn
from app.engine.journal import book_stats
from app.engine.risk import Breakers
from app.engine.strategy_table import ChangeRefused, StrategyTable
from app.indicators.core import EMA
from app.research.dataset import SOURCES
from app.strategies.registry import code_status

STATIC = Path(__file__).parent / "static"


@dataclass
class ApiContext:
    cfg: PlatformConfig
    db: Engine
    engine: TradingEngine
    auth: Auth
    feeds: Callable[[], dict[str, Any]] = lambda: {}
    # today's 1-minute candles of one option from the data broker (None: memory only)
    option_history: Callable[[InstrumentKey, dt.date], list[Bar]] | None = None
    # the option chain view for (underlying, expiry epoch or None, strikes each side)
    option_chain: Callable[[str, int | None, int], dict[str, Any]] | None = None
    started_at: dt.datetime = field(default_factory=lambda: dt.datetime.now(dt.UTC))


class Pw(BaseModel):
    password: str


class Code(BaseModel):
    code: str


class Phrase(BaseModel):
    phrase: str


class StopAction(BaseModel):
    action: str


class Price(BaseModel):
    price: Decimal


class Active(BaseModel):
    active: bool


class ModeBody(BaseModel):
    mode: Mode


class Move(BaseModel):
    up: bool


def _ist(t: dt.datetime | None) -> str | None:
    return None if t is None else to_ist(t).isoformat(timespec="seconds")


CHAIN_TTL_S = 5.0  # option chain cache, shared by every viewer


def _f(v: Any) -> float | None:
    try:
        return None if v is None else float(v)
    except (TypeError, ValueError):
        return None


def _today_bounds(now: dt.datetime) -> tuple[dt.datetime, dt.datetime]:
    a = dt.datetime.combine(to_ist(now).date(), dt.time(0), IST).astimezone(dt.UTC)
    return a, a + dt.timedelta(days=1)


def _mask(v: Any) -> str | None:
    if v is None:
        return None
    # never any part of a secret, not even its last characters (invariant 18)
    return "set"


def create_app(ctx: ApiContext) -> FastAPI:
    app = FastAPI(title="algo", docs_url=None, redoc_url=None, openapi_url=None)
    # DNS rebinding: a page on evil.example resolving to 127.0.0.1 sends Host: evil.example
    hosts = [
        ctx.cfg.dashboard.bind_host,
        *ctx.cfg.dashboard.extra_bind_hosts,
        "localhost",
        "127.0.0.1",
        "testserver",
    ]
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=hosts)
    eng, db, cfg, auth = ctx.engine, ctx.db, ctx.cfg, ctx.auth
    table = StrategyTable(db, eng.is_exposed, cfg.instance.instance_id)

    # ------------------------------------------------------------ auth plumbing
    def who(request: Request) -> str:
        host = request.client.host if request.client else None
        if auth.local_ok(request.headers.get("x-local-token"), host):
            return "telegram"
        if auth.valid(request.cookies.get("sid")) is None:
            raise HTTPException(401, "log in first")
        if request.method == "POST" and request.headers.get("x-algo") != "1":
            raise HTTPException(403, "missing X-Algo header")
        return "dashboard"

    def fresh(request: Request) -> None:
        if who(request) == "telegram":
            return
        if not auth.fresh(request.cookies.get("sid")):
            raise HTTPException(403, "real-money actions need a fresh login (password again)")

    @app.post("/api/login")
    async def login(body: Pw, response: Response) -> dict[str, Any]:
        sid = auth.login(body.password)
        if sid is None:
            raise HTTPException(401, "wrong password, or locked for 5 minutes")
        response.set_cookie("sid", sid, httponly=True, samesite="strict", max_age=12 * 3600)
        return {"ok": True}

    @app.post("/api/logout")
    async def logout(request: Request, response: Response) -> dict[str, Any]:
        auth.logout(request.cookies.get("sid"))
        response.delete_cookie("sid")
        return {"ok": True}

    @app.get("/api/me")
    async def me(request: Request) -> dict[str, Any]:
        sid = request.cookies.get("sid")
        return {
            "logged_in": auth.valid(sid) is not None,
            "password_set": auth.required,
            "fresh": auth.fresh(sid),
        }

    # ------------------------------------------------------------ status
    def breakers(book: str) -> dict[str, Any]:
        b = Breakers(db, cfg.risk, book, cfg.instance.instance_id)
        st = b.check(eng.now(), eng._unrealized(book))
        with Session(db) as s:
            rows = list(s.scalars(select(RiskState).where(RiskState.book == book)))
        day = max(
            (r for r in rows if r.period == "day"), key=lambda r: r.period_start, default=None
        )
        return {
            "tripped": st.tripped,
            "reasons": st.reasons,
            "today_realized": str(day.realized_pnl) if day else "0",
            "trades_today": day.trades if day else 0,
        }

    def status() -> dict[str, Any]:
        now = eng.now()
        a, b = _today_bounds(now)
        with Session(db) as s:
            trades = list(s.scalars(select(Trade).where(Trade.exit_at >= a, Trade.exit_at < b)))

        def pnl(pred: Callable[[str], bool]) -> dict[str, Any]:
            ts = [t for t in trades if pred(t.book)]
            w = sum(1 for t in ts if t.net_pnl > 0)
            return {
                "net": str(sum((t.net_pnl for t in ts), Decimal(0))),
                "trades": len(ts),
                "win_rate": round(w / len(ts), 2) if ts else None,
            }

        h, ic = eng.health, cfg.instance
        live_why = []
        if ic.instance_role.value != "execution":
            live_why.append("research instance")
        if not h.static_ip_ok:
            live_why.append("static-IP check not passed")
        if eng.live is None:
            live_why.append("no execution broker in this build (Phase 3)")
        return {
            "now_ist": _ist(now),
            "engine": {"halted": eng.state.halted, "signals_today": eng.state.signals},
            "armed": eng.arming.is_armed(now),
            "ceiling": eng.ceiling.value,
            "config_ceiling": cfg.modes.global_ceiling.value,
            "host": {
                "label": ic.host_label,
                "role": ic.instance_role.value,
                "instance_id": ic.instance_id,
                "static_ip_ok": h.static_ip_ok,
                "clock_drift_ms": h.clock_drift_ms,
                "live_possible": not live_why,
                "live_blockers": live_why,
            },
            "feeds": ctx.feeds(),
            "last_tick": {u: _ist(t) for u, t in eng.last_tick_at.items()},
            "spot": eng.spot,
            "vix": eng.vix,
            "order_rate": {n: r.limiter.recent() for n, r in eng.routers.items()},
            "pnl": {
                "paper": pnl(lambda bk: bk == "PAPER"),
                "real": pnl(lambda bk: bk == "REAL"),
                "shadow": pnl(lambda bk: bk.startswith("SHADOW:")),
            },
            "breakers": {"PAPER": breakers("PAPER"), "REAL": breakers("REAL")},
            "positions": eng.snapshot()["positions"],
            "semi_tasks": [
                {
                    "uid": t.uid,
                    "symbol": t.symbol,
                    "qty": t.qty,
                    "limit": str(t.entry_limit),
                    "status": t.status,
                    "stop": [str(x) for x in t.planned_stop] if t.planned_stop else None,
                    "message": t.message(),
                    "created": _ist(t.created),
                }
                for t in (eng.semi.tasks.values() if eng.semi else [])
                if t.status not in ("EXITED", "SKIPPED", "EXPIRED")
            ],
            "alerts": [
                {"at": _ist(m.at), "level": m.level, "category": m.category, "message": m.message}
                for m in list(eng.alerts.recent)[-20:]
            ],
        }

    @app.get("/api/status")
    async def get_status(_: str = Depends(who)) -> dict[str, Any]:
        return status()

    @app.websocket("/ws")
    async def ws(socket: WebSocket) -> None:
        origin = socket.headers.get("origin")
        if origin is not None and urlparse(origin).hostname not in hosts:
            await socket.close(code=4403)  # another website trying to read our status
            return
        if auth.valid(socket.cookies.get("sid")) is None:
            await socket.close(code=4401)
            return
        await socket.accept()
        try:
            while True:
                await socket.send_json(status())
                await asyncio.sleep(1.0)
        except Exception:  # client went away
            return

    # ------------------------------------------------------------ controls
    @app.post("/api/engine/pause")
    async def pause(by: str = Depends(who)) -> dict[str, Any]:
        eng.pause(by)
        return {"halted": eng.state.halted}

    @app.post("/api/engine/resume")
    async def resume(by: str = Depends(who)) -> dict[str, Any]:
        eng.resume(by)
        return {"halted": eng.state.halted}

    @app.post("/api/flatten")
    async def flatten(body: Phrase, by: str = Depends(who)) -> dict[str, Any]:
        if body.phrase.strip().upper() != "FLATTEN":
            raise HTTPException(400, "type FLATTEN to confirm")
        n = await eng.flatten_all("emergency button", by)
        return {"positions": n}

    @app.post("/api/positions/{uid}/stop")
    async def stop(uid: str, body: StopAction, by: str = Depends(who)) -> dict[str, Any]:
        try:
            return {"stop": eng.adjust_stop(uid, body.action, by)}
        except ValueError as e:
            raise HTTPException(400, str(e)) from e

    @app.post("/api/ceiling")
    async def ceiling(body: ModeBody, request: Request, by: str = Depends(who)) -> dict[str, Any]:
        if body.mode.is_real_money:
            fresh(request)
        try:
            eng.set_ceiling(body.mode, by)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        return {"ceiling": eng.ceiling.value}

    @app.post("/api/arm/request")
    async def arm_request(request: Request, by: str = Depends(who)) -> dict[str, Any]:
        fresh(request)
        code = eng.arming.request(eng.now(), by)
        summary = eng.arming_summary()
        eng.alerts.emit("warn", "RISK", f"arming requested by {by}: confirm with the code")
        return {"code": code, "summary": summary, "expires_s": 120}

    @app.post("/api/arm/confirm")
    async def arm_confirm(body: Code, request: Request, by: str = Depends(who)) -> dict[str, Any]:
        fresh(request)
        ok = eng.arming.confirm(eng.now(), body.code, by, eng.arming_summary())
        if not ok:
            raise HTTPException(400, "wrong or expired code")
        return {"armed": True}

    @app.post("/api/arm/disarm")
    async def disarm(by: str = Depends(who)) -> dict[str, Any]:
        eng.arming.disarm(eng.now(), f"by {by}")
        return {"armed": False}

    @app.post("/api/breakers/{book}/reset")
    async def reset(
        book: str, body: Phrase, request: Request, by: str = Depends(who)
    ) -> dict[str, Any]:
        fresh(request)
        b = Breakers(db, cfg.risk, book, cfg.instance.instance_id)
        if not b.reset(eng.now(), body.phrase, by):
            raise HTTPException(400, f"type exactly: {Breakers.reset_phrase(eng.now())}")
        return {"ok": True}

    # ------------------------------------------------------------ SEMI tasks
    def semi() -> Any:
        if eng.semi is None:
            raise HTTPException(404, "SEMI is not running")
        return eng.semi

    async def pump() -> None:
        for r in eng.routers.values():
            await r.pump()

    @app.post("/api/semi/{uid}/placed")
    async def semi_placed(uid: str, body: Price, by: str = Depends(who)) -> dict[str, Any]:
        semi().confirm_entry(uid, body.price)
        await pump()
        return {"ok": True}

    @app.post("/api/semi/{uid}/stop-placed")
    async def semi_stop(uid: str, by: str = Depends(who)) -> dict[str, Any]:
        semi().confirm_stop(uid)
        await pump()
        return {"ok": True}

    @app.post("/api/semi/{uid}/exited")
    async def semi_exit(uid: str, body: Price, by: str = Depends(who)) -> dict[str, Any]:
        semi().confirm_exit(uid, body.price)
        await pump()
        return {"ok": True}

    @app.post("/api/semi/{uid}/skip")
    async def semi_skip(uid: str, by: str = Depends(who)) -> dict[str, Any]:
        semi().skip(uid)
        await pump()
        return {"ok": True}

    # ------------------------------------------------------------ strategies
    def rows() -> list[dict[str, Any]]:
        out = []
        for r in table.rows():
            slot = next((s for s in eng.slots if s.id == r.id), None)
            mode, why = eng._mode_for(slot, r, track=False) if slot else (Mode.PAPER, ("no code",))
            out.append(
                {
                    "id": r.id,
                    "priority": r.priority,
                    "name": r.name,
                    "segment": r.segment,
                    "stage": r.stage,
                    "code_status": code_status(r.id).value,  # derived live (D6)
                    "active": r.active,
                    "requested_mode": r.requested_mode,
                    "effective_mode": mode.value,
                    "effective_reasons": list(why),
                    "gate_status": r.gate_status,
                    "gate_passed_on": r.gate_passed_on.isoformat() if r.gate_passed_on else None,
                    "notes": r.notes,
                    "version": r.version,
                    "config_hash": r.config_hash,
                    "warm": None
                    if slot is None
                    else f"{min(slot.seen, slot.warm_1m)}/{slot.warm_1m}",
                    "exposed": eng.is_exposed(r.id),
                }
            )
        return out

    @app.get("/api/strategies")
    async def strategies(_: str = Depends(who)) -> list[dict[str, Any]]:
        return rows()

    def change(fn: Callable[[], Any]) -> list[dict[str, Any]]:
        try:
            fn()
        except ChangeRefused as e:
            raise HTTPException(400, str(e)) from e
        return rows()

    @app.post("/api/strategies/{sid}/active")
    async def set_active(sid: str, body: Active, by: str = Depends(who)) -> list[dict[str, Any]]:
        return change(lambda: table.set_active(sid, body.active, eng.now(), by))

    @app.post("/api/strategies/{sid}/mode")
    async def set_mode(
        sid: str, body: ModeBody, request: Request, by: str = Depends(who)
    ) -> list[dict[str, Any]]:
        if body.mode.is_real_money:
            fresh(request)
        return change(lambda: table.set_mode(sid, body.mode, eng.now(), by))

    @app.post("/api/strategies/{sid}/move")
    async def move(sid: str, body: Move, by: str = Depends(who)) -> list[dict[str, Any]]:
        return change(lambda: table.move(sid, body.up, eng.now(), by))

    # ------------------------------------------------------------ gate (Phase 3)
    @app.get("/api/gate")
    async def gate_reports(_: str = Depends(who)) -> list[dict[str, Any]]:
        with Session(db) as s:
            out: dict[str, dict[str, Any]] = {}
            for g in s.scalars(select(StrategyGateReport).order_by(StrategyGateReport.id.desc())):
                if g.strategy_id not in out:
                    out[g.strategy_id] = {
                        "strategy": g.strategy_id,
                        "passed": g.passed,
                        "overridden": g.overridden,
                        "evaluated_at": _ist(g.evaluated_at),
                        "metrics": g.metrics,
                    }
        return list(out.values())

    @app.post("/api/gate/evaluate")
    async def gate_evaluate(by: str = Depends(who)) -> list[dict[str, Any]]:
        rs = evaluate_all(db, cfg, eng.now())
        return [{"strategy": r.strategy_id, "passed": r.passed, "failures": r.failures} for r in rs]

    @app.post("/api/gate/{sid}/override")
    async def gate_override(
        sid: str, body: Phrase, request: Request, by: str = Depends(who)
    ) -> dict[str, Any]:
        fresh(request)
        if not gate_override_fn(db, sid, body.phrase, by, eng.now(), cfg.instance.instance_id):
            raise HTTPException(400, f"type exactly: {override_phrase(sid, eng.now())}")
        return {"overridden": True}

    # ------------------------------------------------------------ data views
    @app.get("/api/events")
    async def events(
        category: str | None = None, limit: int = 200, _: str = Depends(who)
    ) -> list[dict[str, Any]]:
        q = select(EventLog).order_by(EventLog.id.desc()).limit(min(limit, 1000))
        if category:
            q = q.where(EventLog.category == category.upper())
        with Session(db) as s:
            return [
                {
                    "at": _ist(e.at),
                    "category": e.category,
                    "severity": e.severity,
                    "message": e.message,
                }
                for e in s.scalars(q)
            ]

    @app.get("/api/signals")
    async def signals(limit: int = 100, _: str = Depends(who)) -> list[dict[str, Any]]:
        with Session(db) as s:
            sigs = list(
                s.scalars(select(SignalRow).order_by(SignalRow.id.desc()).limit(min(limit, 500)))
            )
            ai = {
                v.signal_uid: v
                for v in s.scalars(
                    select(AIVerdict).where(
                        AIVerdict.signal_uid.in_([x.signal_uid for x in sigs]),
                        AIVerdict.status == "OK",
                    )
                )
            }
        return [
            {
                "uid": x.signal_uid,
                "at": _ist(x.created_at),
                "strategy": x.strategy_id,
                "underlying": x.underlying,
                "direction": x.direction,
                "outcome": x.outcome,
                "checklist": x.checklist,
                "inputs": x.inputs,
                "ai": None
                if x.signal_uid not in ai
                else {
                    "approve": ai[x.signal_uid].approve,
                    "confidence": ai[x.signal_uid].confidence,
                    "reason": ai[x.signal_uid].reason,
                },
            }
            for x in sigs
        ]

    @app.get("/api/trades")
    async def trades(limit: int = 200, _: str = Depends(who)) -> list[dict[str, Any]]:
        with Session(db) as s:
            ts = list(s.scalars(select(Trade).order_by(Trade.id.desc()).limit(min(limit, 2000))))
        return [
            {
                "id": t.id,
                "strategy": t.strategy_id,
                "book": t.book,
                "instrument": t.instrument_key,
                "entry_at": _ist(t.entry_at),
                "exit_at": _ist(t.exit_at),
                "qty": t.qty,
                "entry": str(t.entry_price),
                "exit": str(t.exit_price),
                "gross": str(t.gross_pnl),
                "charges": t.charges,
                "charges_total": str(t.charges_total),
                "net": str(t.net_pnl),
                "compliance": t.compliance_score,
                "overrides": t.overrides,
                "self_reported": t.self_reported,
            }
            for t in ts
        ]

    @app.get("/api/books")
    async def books(_: str = Depends(who)) -> dict[str, Any]:
        return {"books": book_stats(db), "ai_what_if": what_if(db)}

    @app.get("/api/journal")
    async def journal(_: str = Depends(who)) -> list[dict[str, Any]]:
        with Session(db) as s:
            js = list(
                s.scalars(select(JournalEOD).order_by(JournalEOD.trading_date.desc()).limit(30))
            )
        return [
            {
                "date": j.trading_date.isoformat(),
                "stats": j.stats,
                "ai_review": j.ai_review,
                "ai_provider": j.ai_provider,
                "notes": j.trader_notes,
            }
            for j in js
        ]

    @app.get("/api/candles")
    async def candles(
        u: str = "NIFTY", tf: int = 1, days: int = 2, _: str = Depends(who)
    ) -> dict[str, Any]:
        if u not in cfg.recorder.underlyings or tf not in (1, 15):
            raise HTTPException(400, "unknown underlying or timeframe")
        today = to_ist(eng.now()).date()
        a = today - dt.timedelta(days=max(1, min(days, 30)) + (40 if tf == 15 else 0))
        bars = [b for b in load_bars(db, f"INDEX|{u}", "1m", SOURCES, a, today) if in_session(b.ts)]
        if tf == 15:
            bars = [b for b, complete in resample(bars, 15) if complete]
        ema, out_ema = EMA(200), []
        for b in bars:
            v = ema.update(b.close)
            if ema.ready:
                out_ema.append({"time": int(b.ts.timestamp()), "value": round(v, 2)})
        keep = int(
            dt.datetime.combine(today - dt.timedelta(days=days), dt.time(0), IST).timestamp()
        )
        pd = eng.history.prior_day(u, today)
        return {
            "bars": [
                {
                    "time": int(b.ts.timestamp()),
                    "open": b.open,
                    "high": b.high,
                    "low": b.low,
                    "close": b.close,
                }
                for b in bars
                if b.ts.timestamp() >= keep
            ],
            "ema200": [e for e in out_ema if e["time"] >= keep],
            "pdh": pd.high if pd else None,
            "pdl": pd.low if pd else None,
        }

    # ------------------------------------------------------------ live trade view
    @app.get("/api/live")
    async def live(shadow: bool = False, _: str = Depends(who)) -> list[dict[str, Any]]:
        """Today's trades for the Live tab: open ones first, newest first. Read-only."""
        a, b = _today_bounds(eng.now())
        with Session(db) as s:
            q = select(PositionRow).where(PositionRow.opened_at >= a, PositionRow.opened_at < b)
            rows = [
                r
                for r in s.scalars(q.order_by(PositionRow.opened_at.desc()).limit(60))
                if shadow or not r.book.startswith("SHADOW")
            ]
            uids = [r.position_uid for r in rows]
            trades = {
                t.position_uid: t
                for t in s.scalars(select(Trade).where(Trade.position_uid.in_(uids)))
            }
            sigs = {
                x.signal_uid: x
                for x in s.scalars(
                    select(SignalRow).where(
                        SignalRow.signal_uid.in_([r.signal_uid for r in rows if r.signal_uid])
                    )
                )
            }
            ai = {
                v.signal_uid: v
                for v in s.scalars(
                    select(AIVerdict).where(
                        AIVerdict.signal_uid.in_(list(sigs)), AIVerdict.status == "OK"
                    )
                )
            }
        out: list[dict[str, Any]] = []
        for r in rows:
            p = eng.positions.get(r.position_uid)
            t = trades.get(r.position_uid)
            sig = sigs.get(r.signal_uid or "")
            v = ai.get(r.signal_uid or "")
            lv: dict[str, Any] = eng._pos_live(p) if p is not None else {}
            key = InstrumentKey.from_canonical(r.instrument_key)
            out.append(
                {
                    "uid": r.position_uid,
                    "open": p is not None,
                    "book": r.book,
                    "mode": r.mode,
                    "strategy": r.strategy_id,
                    "key": r.instrument_key,
                    "underlying": key.underlying,
                    "direction": sig.direction if sig else lv.get("direction"),
                    "state": p.machine.state.value if p is not None else r.state,
                    "qty": p.machine.long_qty if p is not None else r.qty_open,
                    "opened_at": int(r.opened_at.timestamp()) if r.opened_at else None,
                    "entry": lv.get("entry")
                    if lv.get("entry") is not None
                    else _f(r.avg_entry_price if r.avg_entry_price else (t and t.entry_price)),
                    "ltp": lv.get("ltp"),
                    "unrealized": lv.get("unrealized"),
                    "backstop": lv.get("backstop", _f(r.backstop_sl_price)),
                    "stop_underlying": p.stop if p is not None else _f(r.strategy_stop_underlying),
                    "target_underlying": p.target if p is not None else _f(r.target_underlying),
                    "reference": _f(sig.inputs.get("reference")) if sig else None,
                    "exit": None
                    if t is None
                    else {
                        "at": int(t.exit_at.timestamp()),
                        "price": float(t.exit_price),
                        "qty": t.qty,
                        "gross": float(t.gross_pnl),
                        "charges": float(t.charges_total),
                        "net": float(t.net_pnl),
                    },
                    "checklist": sig.checklist if sig else {},
                    "ai": None
                    if v is None
                    else {"approve": v.approve, "confidence": v.confidence, "reason": v.reason},
                }
            )
        out.sort(key=lambda x: (not x["open"], -int(str(x["opened_at"] or 0))))
        return out

    hist_cache: dict[InstrumentKey, tuple[float, list[Bar]]] = {}

    @app.get("/api/option-candles")
    async def option_candles(key: str, _: str = Depends(who)) -> dict[str, Any]:
        """Today's 1-minute candles of one option: the data broker's history (cached
        30 s, so a chart left open costs ~2 requests a minute) merged with the candles
        the engine builds from live quotes. Read-only; never touches orders."""
        try:
            k = InstrumentKey.from_canonical(key)
        except (ValueError, KeyError) as e:
            raise HTTPException(400, "not an instrument key") from e
        if k.kind != "OPT":
            raise HTTPException(400, "options only")
        today = to_ist(eng.now()).date()
        bars: dict[int, list[float]] = {}
        if ctx.option_history is not None:
            loop_now = asyncio.get_running_loop().time()
            hit = hist_cache.get(k)
            if hit is None or loop_now - hit[0] > 30:
                try:
                    got = await asyncio.to_thread(ctx.option_history, k, today)
                except Exception:  # charts are best effort; trading never waits on them
                    got = hit[1] if hit else []
                hist_cache[k] = (loop_now, got)
                if len(hist_cache) > 40:
                    hist_cache.pop(next(iter(hist_cache)))
            for bar in hist_cache[k][1]:
                bars[int(bar.ts.timestamp())] = [bar.open, bar.high, bar.low, bar.close]
        newest = max(bars) if bars else 0
        for m, ohlc in eng.opt_bars.get(k, {}).items():
            if m not in bars or m >= newest:  # live candles win for the newest minute
                bars[m] = list(ohlc)
        d = eng.depth.get(k)
        return {
            "key": key,
            "bars": [
                {"time": m, "open": o, "high": h, "low": lo, "close": c}
                for m, (o, h, lo, c) in sorted(bars.items())
            ],
            "ltp": None if d is None or d.ltp is None else float(d.ltp),
            "bid": None if d is None or d.bid is None else float(d.bid),
            "ask": None if d is None or d.ask is None else float(d.ask),
        }

    chain_cache: dict[tuple[str, int | None, int], tuple[float, dict[str, Any]]] = {}

    @app.get("/api/option-chain")
    async def option_chain(
        u: str = "NIFTY", expiry: int | None = None, n: int = 20, _: str = Depends(who)
    ) -> dict[str, Any]:
        """Live option chain with greeks, PCR and max pain. Shared 5 s cache; requests to
        the broker only while trading keeps its request headroom, else the last chain is
        shown marked stale. Read-only."""
        if u not in cfg.recorder.underlyings:
            raise HTTPException(400, "unknown underlying")
        if ctx.option_chain is None:
            raise HTTPException(503, "no data connection on this host")
        n = max(1, min(n, 50))  # Fyers allows up to 50 strikes each side
        ck = (u, expiry, n)
        now = asyncio.get_running_loop().time()
        hit = chain_cache.get(ck)
        if hit is not None and now - hit[0] < CHAIN_TTL_S:
            return {**hit[1], "stale": False}
        try:
            view = await asyncio.to_thread(ctx.option_chain, u, expiry, n)
        except Exception as e:
            if hit is None:
                raise HTTPException(503, f"option chain not available now: {e}") from e
            return {**hit[1], "stale": True, "note": str(e)[:160]}
        view["taken_at"] = _ist(eng.now())
        chain_cache[ck] = (now, view)
        if len(chain_cache) > 12:
            chain_cache.pop(next(iter(chain_cache)))
        return {**view, "stale": False}

    sc_cache: dict[tuple[str, str, int, int], tuple[float, dict[str, Any]]] = {}

    @app.get("/api/strategy-chart")
    async def strategy_chart_ep(
        sid: str, u: str = "NIFTY", tf: int = 1, days: int = 1, _: str = Depends(who)
    ) -> dict[str, Any]:
        """One strategy's chart: its own indicators replayed over stored candles, its
        signals and trades. Cached 15 s (the chart moves once a minute). Read-only."""
        from app.api.strategy_chart import strategy_chart
        from app.config.schema import STRATEGY_PARAMS

        if sid not in STRATEGY_PARAMS:
            raise HTTPException(400, "no chart for this strategy (not implemented yet)")
        if u not in cfg.recorder.underlyings or tf not in (1, 3, 5, 15):
            raise HTTPException(400, "unknown underlying or timeframe")
        days = max(1, min(days, 5))
        ck = (sid, u, tf, days)
        now_l = asyncio.get_running_loop().time()
        hit = sc_cache.get(ck)
        if hit is not None and now_l - hit[0] < 15:
            return hit[1]
        params = (
            cfg.strategy_params(sid)
            if any(x.id == sid for x in cfg.strategies)
            else STRATEGY_PARAMS[sid]()  # not in this config: its default settings
        )
        today = to_ist(eng.now()).date()
        # long EMAs need history: EMA200 on 15m candles ~50 days, on 30m candles ~70
        warm_days = {
            "ema200_hammer_rvol_oi": 50,
            "ema200_reversal": 70,
            "ema200_reversal_1m": 70,
        }.get(sid, 6)
        a = today - dt.timedelta(days=warm_days + days)

        def build() -> dict[str, Any]:
            bars = [
                b for b in load_bars(db, f"INDEX|{u}", "1m", SOURCES, a, today) if in_session(b.ts)
            ]
            fut = {
                int(b.ts.timestamp()): b.volume
                for b in load_bars(db, f"FUTC|{u}", "1m", SOURCES, a, today)
            }
            trading_days = sorted({to_ist(b.ts).date() for b in bars})
            first = trading_days[-days] if len(trading_days) >= days else today
            show_from = dt.datetime.combine(first, dt.time(9, 15), IST).astimezone(dt.UTC)
            with Session(db) as s:
                sigs = [
                    {"at": x.created_at, "direction": x.direction, "outcome": x.outcome}
                    for x in s.scalars(
                        select(SignalRow).where(
                            SignalRow.strategy_id == sid,
                            SignalRow.underlying == u,
                            SignalRow.created_at >= show_from,
                        )
                    )
                ]
                pos = list(
                    s.scalars(
                        select(PositionRow).where(
                            PositionRow.strategy_id == sid,
                            PositionRow.opened_at >= show_from,
                            PositionRow.book == f"SHADOW:{sid}",
                        )
                    )
                )
                nets = {
                    t.position_uid: float(t.net_pnl)
                    for t in s.scalars(
                        select(Trade).where(Trade.position_uid.in_([x.position_uid for x in pos]))
                    )
                }
            trades = [
                {"exit_at": x.closed_at, "net": nets.get(x.position_uid)}
                for x in pos
                if InstrumentKey.from_canonical(x.instrument_key).underlying == u
            ]
            out = strategy_chart(sid, params, bars, fut, show_from, tf, sigs, trades)
            out["levels"] = [
                lv
                for p in eng.positions.values()
                if p.slot.id == sid and p.signal.underlying == u and not p.book.startswith("SHADOW")
                for lv in (
                    {"price": p.stop, "color": "#ef4444", "title": "stop"},
                    *(
                        []
                        if p.target is None
                        else [{"price": p.target, "color": "#22c55e", "title": "target"}]
                    ),
                )
            ]
            return out

        out = await asyncio.to_thread(build)
        sc_cache[ck] = (now_l, out)
        if len(sc_cache) > 24:
            sc_cache.pop(next(iter(sc_cache)))
        return out

    # ------------------------------------------------------------ free charts (A, C)
    def _bar_out(b: Bar) -> dict[str, Any]:
        return {
            "time": int(b.ts.timestamp()),
            "open": b.open,
            "high": b.high,
            "low": b.low,
            "close": b.close,
            "volume": b.volume,
        }

    opt_hist: dict[tuple[InstrumentKey, int], tuple[float, list[Bar]]] = {}

    @app.get("/api/bars")
    async def bars_ep(
        key: str, tf: str = "1", days: int = 2, _: str = Depends(who)
    ) -> dict[str, Any]:
        """Candles for any index or option, for the free charts. Index candles come from
        the database (volume from the near-month future, since an index has none); an
        option's from the data broker (background priority, cached 30 s) plus the live
        candles the engine builds. Read-only."""
        try:
            k = InstrumentKey.from_canonical(key)
        except (ValueError, KeyError) as e:
            raise HTTPException(400, "not an instrument key") from e
        if tf not in ("1", "3", "5", "15", "60", "D"):
            raise HTTPException(400, "timeframe must be 1, 3, 5, 15, 60 or D")
        today = to_ist(eng.now()).date()
        note = None
        if k.kind == "INDEX":
            u = k.underlying or ""
            if u not in (*cfg.recorder.underlyings, "INDIAVIX"):
                raise HTTPException(400, "unknown index")
            days = max(1, min(days, 120 if tf == "D" else 60))
            a = today - dt.timedelta(days=days)

            def load() -> list[Bar]:
                raw = [
                    b
                    for b in load_bars(db, f"INDEX|{u}", "1m", SOURCES, a, today)
                    if in_session(b.ts)
                ]
                vol = {b.ts: b.volume for b in load_bars(db, f"FUTC|{u}", "1m", SOURCES, a, today)}
                return [Bar(b.ts, b.open, b.high, b.low, b.close, vol.get(b.ts, 0)) for b in raw]

            one = await asyncio.to_thread(load)
        elif k.kind == "OPT":
            days = max(1, min(days, 5))
            one = []
            if ctx.option_history is not None:
                ck = (k, days)
                now_l = asyncio.get_running_loop().time()
                hit = opt_hist.get(ck)
                if hit is None or now_l - hit[0] > 30:
                    a = today - dt.timedelta(days=days - 1)

                    def fetch() -> list[Bar]:
                        out: list[Bar] = []
                        d = a
                        while d <= today:  # one request per day keeps each call small
                            if d.weekday() < 5:
                                assert ctx.option_history is not None
                                out += ctx.option_history(k, d)
                            d += dt.timedelta(days=1)
                        return out

                    try:
                        got = await asyncio.to_thread(fetch)
                    except Exception as e:  # best effort: trading never waits on charts
                        got, note = (hit[1] if hit else []), str(e)[:160]
                    opt_hist[ck] = (now_l, got)
                    if len(opt_hist) > 40:
                        opt_hist.pop(next(iter(opt_hist)))
                one = list(opt_hist[ck][1])
            seen = {b.ts for b in one}
            for m, (o, h, lo, c) in sorted(eng.opt_bars.get(k, {}).items()):
                ts = dt.datetime.fromtimestamp(m, dt.UTC)
                if ts not in seen:
                    one.append(Bar(ts, o, h, lo, c, 0))
            one.sort(key=lambda b: b.ts)
        else:
            raise HTTPException(400, "indices and options only")
        if tf == "D":
            out = daily(one)
        elif tf == "1":
            out = one
        else:
            out = [b for b, _ in resample(one, int(tf))]
        pd = None
        if k.kind == "INDEX" and k.underlying in cfg.recorder.underlyings and eng.history:
            p = eng.history.prior_day(k.underlying or "", today)
            pd = None if p is None else {"high": p.high, "low": p.low, "close": p.close}
        return {
            "key": key,
            "tf": tf,
            "bars": [_bar_out(b) for b in out],
            "prior_day": pd,
            "note": note,
        }

    @app.get("/api/option-strikes")
    async def option_strikes(u: str = "NIFTY", _: str = Depends(who)) -> dict[str, Any]:
        """Expiries and strikes near the money, for the option search and the ATM /
        ITM / OTM shortcuts (from today's instrument master)."""
        if u not in cfg.recorder.underlyings:
            raise HTTPException(400, "unknown underlying")
        today = to_ist(eng.now()).date()
        spot = eng.spot.get(u)
        exps = [e for e in eng.smap.option_expiries(u) if e >= today][:4]
        out = []
        for e in exps:
            ks = [float(x) for x in eng.smap.strikes(u, e)]
            if spot is not None and ks:
                i = min(range(len(ks)), key=lambda j: abs(ks[j] - spot))
                ks = ks[max(0, i - 40) : i + 41]
            out.append({"date": e.isoformat(), "strikes": ks})
        return {"underlying": u, "spot": spot, "expiries": out}

    @app.get("/api/settings")
    async def settings(_: str = Depends(who)) -> dict[str, Any]:
        sec = Secrets()
        keys = {
            k: _mask(getattr(sec, k))
            for k in (
                "fyers_app_id",
                "fyers_app_secret",
                "flattrade_api_key",
                "flattrade_api_secret",
                "telegram_bot_token",
                "gemini_api_key",
                "anthropic_api_key",
                "openai_api_key",
                "openrouter_api_key",
            )
        }
        c = cfg.model_dump(mode="json")
        return {
            "keys": keys,
            "slots": {
                "ai_1": c["ai"]["slot1"],
                "ai_2": c["ai"]["slot2"],
                "data_1": "fyers",
                "data_2": None,
                "exec_1": "flattrade (Phase 3)",
                "exec_2": "fyers (Phase 3)",
            },
            "routing": c["routing"],
            "risk": c["risk"],
            "time_guards": c["time_guards"],
            "contracts": c["contracts"],
            "gate": c["gate"],
            "strategies": c["strategies"],
            "notes": [
                "Settings are edited in config/*.yaml and .env, then the engine is "
                "restarted (D56). Keys are never sent to the browser.",
                "Ollama is unlikely to fit next to the engine in 1 GB of RAM.",
            ],
        }

    # ------------------------------------------------------------ static UI
    if (STATIC / "index.html").exists():
        app.mount("/assets", StaticFiles(directory=STATIC / "assets"), name="assets")

        @app.get("/")
        async def index() -> FileResponse:
            return FileResponse(STATIC / "index.html")
    else:

        @app.get("/")
        async def no_ui() -> JSONResponse:
            return JSONResponse({"error": "dashboard not built; see docs/DASHBOARD.md"})

    return app
