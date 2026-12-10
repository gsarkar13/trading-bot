"""Journal endpoints (D114), on the trading dashboard and the after-hours server.

  GET  /api/journal/days?from=&to=       days with trades or signals (default: 60 days)
  GET  /api/journal/day?date=            one day's full record
  GET  /api/journal/xlsx?from=&to=       Excel workbook (download)
  GET  /api/journal/ai-pack?from=&to=    JSON for any AI, instructions included (download)
  GET  /api/journal/ai                   whether an AI provider is set; saved reviews
  POST /api/journal/ai-review            run the AI review now {from, to}
Read-only except the review, which only writes a report file.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
from collections.abc import Callable
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel
from sqlalchemy import Engine

from app.core.timeutil import IST


class Period(BaseModel):
    date_from: dt.date | None = None
    date_to: dt.date | None = None


def _period(a: str | None, b: str | None, default_days: int) -> tuple[dt.date, dt.date]:
    today = dt.datetime.now(IST).date()
    try:
        end = dt.date.fromisoformat(b) if b else today
        start = dt.date.fromisoformat(a) if a else end - dt.timedelta(days=default_days)
    except ValueError as e:
        raise HTTPException(400, "dates are YYYY-MM-DD") from e
    if start > end or (end - start).days > 400:
        raise HTTPException(400, "pick a range of at most 400 days, from <= to")
    return start, end


def register_journal(app: FastAPI, db: Engine, who: Callable[[Request], str]) -> None:
    from app.research import journal_book as jb

    running: dict[str, bool] = {"ai": False}

    @app.get("/api/journal/days")
    async def days(
        date_from: str | None = None, date_to: str | None = None, _: str = Depends(who)
    ) -> list[str]:
        a, b = _period(date_from, date_to, 60)
        return [d.isoformat() for d in await asyncio.to_thread(jb.trading_days, db, a, b)]

    @app.get("/api/journal/day")
    async def day(date: str, _: str = Depends(who)) -> dict[str, Any]:
        try:
            d = dt.date.fromisoformat(date)
        except ValueError as e:
            raise HTTPException(400, "date is YYYY-MM-DD") from e
        return await asyncio.to_thread(jb.day_detail, db, d)

    def _days(a: dt.date, b: dt.date) -> list[dict[str, Any]]:
        return [jb.day_detail(db, d) for d in jb.trading_days(db, a, b)]

    @app.get("/api/journal/xlsx")
    async def xlsx(
        date_from: str | None = None, date_to: str | None = None, _: str = Depends(who)
    ) -> Response:
        a, b = _period(date_from, date_to, 30)
        data = await asyncio.to_thread(lambda: jb.xlsx(_days(a, b)))
        return Response(
            data,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f'attachment; filename="journal_{a}_{b}.xlsx"'},
        )

    @app.get("/api/journal/ai-pack")
    async def ai_pack(
        date_from: str | None = None, date_to: str | None = None, _: str = Depends(who)
    ) -> Response:
        from app.config.loader import load_config
        from app.core.scrub import redact

        a, b = _period(date_from, date_to, 30)
        pack = await asyncio.to_thread(lambda: jb.ai_pack(load_config(), _days(a, b)))
        body = redact(json.dumps(pack, indent=1, default=str))
        return Response(
            body,
            media_type="application/json",
            headers={"Content-Disposition": f'attachment; filename="ai_pack_{a}_{b}.json"'},
        )

    @app.get("/api/journal/ai")
    async def ai_state(_: str = Depends(who)) -> dict[str, Any]:
        from app.ai.providers import make_provider
        from app.config.loader import load_config
        from app.config.secrets import Secrets

        cfg, sec = load_config(), Secrets()
        names = [
            p.name
            for p in (make_provider(cfg.ai.slot1, sec), make_provider(cfg.ai.slot2, sec))
            if p is not None
        ]
        return {"providers": names, "running": running["ai"], "reviews": jb.reviews()}

    @app.post("/api/journal/ai-review")
    async def ai_review(body: Period, _: str = Depends(who)) -> dict[str, Any]:
        from app.config.loader import load_config

        if running["ai"]:
            raise HTTPException(409, "a review is already running")
        a, b = _period(
            body.date_from.isoformat() if body.date_from else None,
            body.date_to.isoformat() if body.date_to else None,
            7,
        )
        running["ai"] = True
        try:
            return await jb.run_ai_review(load_config(), db, a, b)
        except Exception as e:
            raise HTTPException(502, f"AI review failed: {type(e).__name__}") from e
        finally:
            running["ai"] = False
