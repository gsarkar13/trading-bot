"""Read-only history views, shared by the trading dashboard (inside the engine) and the
always-on after-hours view (inside the lab service, port 8601): trades, events, signals,
book statistics, the daily journal and gate reports - all straight from the database.
Nothing here changes anything or needs the engine, a broker or the vault."""

from __future__ import annotations

import asyncio
import datetime as dt
from collections.abc import Callable
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from app.ai.advisor import what_if
from app.config.schema import PlatformConfig
from app.core.timeutil import IST, in_session, to_ist
from app.core.types import InstrumentKey
from app.data.store import load_bars
from app.db.models import AIVerdict, EventLog, JournalEOD, SignalRow, StrategyGateReport, Trade
from app.db.models import Position as PositionRow
from app.engine.journal import book_stats
from app.research.dataset import SOURCES


def _ist(t: dt.datetime | None) -> str | None:
    return None if t is None else to_ist(t).isoformat(timespec="seconds")


def register_history(app: FastAPI, db: Engine, who: Callable[[Request], str]) -> None:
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

    @app.get("/api/calendar")
    async def calendar_month(month: str | None = None, _: str = Depends(who)) -> dict[str, Any]:
        """NSE holidays, weekend holidays, special sessions and settlement holidays for one
        YYYY-MM month from config/calendar/nse_<year>.yaml (D181)."""
        from app.config.loader import REPO_ROOT
        from app.core import nse_calendar as cal

        if month is None:
            now = dt.datetime.now(IST)
            year, m = now.year, now.month
            month = f"{year:04d}-{m:02d}"
        else:
            try:
                if len(month) != 7 or month[4] != "-":
                    raise ValueError("expected YYYY-MM")
                parsed = dt.date.fromisoformat(f"{month}-01")
                year, m = parsed.year, parsed.month
            except ValueError as err:
                raise HTTPException(status_code=400, detail="month must be YYYY-MM") from err
        return {
            "month": month,
            "days": cal.month_entries(REPO_ROOT / "config" / "calendar", year, m),
        }

    @app.get("/api/daily-check")
    async def daily_check(date: str | None = None, _: str = Depends(who)) -> dict[str, Any]:
        """The latest daily check (D90), or one day's: the summary file the end-of-day
        step wrote (reports/daily_check/<date>.json). {} when there is none yet."""
        import json

        from app.config.loader import REPO_ROOT

        folder = REPO_ROOT / "reports" / "daily_check"
        if date is not None:
            try:
                files = [folder / f"{dt.date.fromisoformat(date)}.json"]
            except ValueError:
                return {}
        else:
            files = sorted(folder.glob("????-??-??.json"))[-1:]
        if not files or not files[0].exists():
            return {}
        data: dict[str, Any] = json.loads(files[0].read_text(encoding="utf-8"))
        return data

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
                "uid": t.position_uid,  # the trade number in Telegram = its last 5 (D111)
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


def register_strategy_chart(
    app: FastAPI,
    db: Engine,
    cfg: PlatformConfig,
    who: Callable[[Request], str],
    now: Callable[[], dt.datetime],
    levels: Callable[[str, str], list[dict[str, Any]]] = lambda sid, u: [],
) -> None:
    """The Charts tab's strategy charts. `levels` adds the stop / target lines of an open
    position (the engine has them; the after-hours view has none)."""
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
        today = to_ist(now()).date()
        # long EMAs need history: EMA200 on 15m candles ~50 days, on 30m candles ~70
        warm_days = (
            70 if sid.startswith("ema200_reversal") else 50 if sid == "ema200_hammer_rvol_oi" else 6
        )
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
            out["levels"] = levels(sid, u)
            return out

        out = await asyncio.to_thread(build)
        sc_cache[ck] = (now_l, out)
        if len(sc_cache) > 24:
            sc_cache.pop(next(iter(sc_cache)))
        return out


def register_after_hours(
    app: FastAPI,
    db: Engine,
    cfg: PlatformConfig,
    who: Callable[[Request], str],
    now: Callable[[], dt.datetime],
) -> None:
    """What the always-on lab service adds for the evening / weekend view: the strategies
    table read-only (switching strategies on or off needs the engine, which checks open
    positions first), index charts from the database, and an empty option search."""
    from app.data.bars import Bar
    from app.data.resample import daily, resample
    from app.db.models import StrategyRow
    from app.strategies.registry import code_status

    @app.get("/api/strategies")
    async def strategies(_: str = Depends(who)) -> list[dict[str, Any]]:
        with Session(db) as s:
            rows = list(s.scalars(select(StrategyRow).order_by(StrategyRow.priority)))
        return [
            {
                "id": r.id,
                "priority": r.priority,
                "name": r.name,
                "segment": r.segment,
                "stage": r.stage,
                "code_status": code_status(r.id).value,
                "active": r.active,
                "requested_mode": r.requested_mode,
                "effective_mode": "OFF",
                "effective_reasons": ["engine off (after hours): read-only view"],
                "gate_status": r.gate_status,
                "gate_passed_on": r.gate_passed_on.isoformat() if r.gate_passed_on else None,
                "notes": r.notes,
                "version": r.version,
                "config_hash": r.config_hash,
                "warm": None,
                "exposed": False,
            }
            for r in rows
        ]

    @app.get("/api/bars")
    async def bars(key: str, tf: str = "1", days: int = 2, _: str = Depends(who)) -> dict[str, Any]:
        """Index candles from the database (as the dashboard's free charts; options need
        the data broker, which only the engine logs in to)."""
        try:
            k = InstrumentKey.from_canonical(key)
        except (ValueError, KeyError, IndexError) as e:
            raise HTTPException(400, "not an instrument key") from e
        if k.kind not in ("INDEX", "OPT"):
            raise HTTPException(400, "index or option charts only")
        u = k.underlying or ""
        if u not in (*cfg.recorder.underlyings, "INDIAVIX"):
            raise HTTPException(400, "unknown underlying")
        if tf not in ("1", "3", "5", "15", "60", "D"):
            raise HTTPException(400, "timeframe must be 1, 3, 5, 15, 60 or D")
        today = to_ist(now()).date()
        days = max(1, min(days, 120 if tf == "D" else 60))
        a = today - dt.timedelta(days=days + 7)  # + a week: yesterday's high/low

        def load() -> list[Bar]:
            if k.kind == "OPT":  # after hours: the option's candles the recorder stored
                return [
                    b
                    for b in load_bars(db, k.canonical, "1m", SOURCES, a, today)
                    if in_session(b.ts)
                ]
            raw = [
                b for b in load_bars(db, f"INDEX|{u}", "1m", SOURCES, a, today) if in_session(b.ts)
            ]
            vol = {b.ts: b.volume for b in load_bars(db, f"FUTC|{u}", "1m", SOURCES, a, today)}
            return [Bar(b.ts, b.open, b.high, b.low, b.close, vol.get(b.ts, 0)) for b in raw]

        one = await asyncio.to_thread(load)
        if k.kind == "OPT" and not one:
            raise HTTPException(
                404, "this option was not recorded (only contracts near the money are)"
            )
        dates = sorted({to_ist(b.ts).date() for b in one})
        pd = None
        if len(dates) >= 2:  # the last day shown, and the trading day before it
            prev = [b for b in one if to_ist(b.ts).date() == dates[-2]]
            pd = {
                "high": max(b.high for b in prev),
                "low": min(b.low for b in prev),
                "close": prev[-1].close,
            }
        keep = set(dates[-days:])
        one = [b for b in one if to_ist(b.ts).date() in keep]
        out = (
            daily(one)
            if tf == "D"
            else one
            if tf == "1"
            else [b for b, _ in resample(one, int(tf))]
        )
        return {
            "key": key,
            "tf": tf,
            "bars": [
                {
                    "time": int(b.ts.timestamp()),
                    "open": b.open,
                    "high": b.high,
                    "low": b.low,
                    "close": b.close,
                    "volume": b.volume,
                }
                for b in out
            ],
            "prior_day": pd,
            "note": None,
        }

    @app.get("/api/option-strikes")
    async def option_strikes(u: str = "NIFTY", _: str = Depends(who)) -> dict[str, Any]:
        return {"underlying": u, "spot": None, "expiries": []}
