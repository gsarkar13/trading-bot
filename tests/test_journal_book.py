"""The detailed journal: day record, Excel, AI pack, AI review, endpoints (D114)."""

from __future__ import annotations

import asyncio
import datetime as dt
import io
import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from sqlalchemy import Engine

from app.config.loader import load_config
from app.research import journal_book as jb
from tests.engine_harness import Harness, activate, ist


def _one_trade(db: Engine, tmp: Path) -> dt.date:
    activate(db)
    h = Harness(db, tmp)
    h.strategy.script[ist(10, 0).astimezone(dt.UTC)] = ("LONG_CE", 24000, 23985, 24030)

    async def go() -> None:
        await h.minute(10, 0, 24000)
        await h.engine.on_timer()
        await h.option("131.00", "131.40")
        await h.index(24031, ist(10, 1, 10))
        await h.engine.on_timer()

    asyncio.run(go())
    return ist(10, 0).date()


def test_day_record_excel_and_ai_pack(migrated_engine: Engine, tmp_path: Path) -> None:
    day = _one_trade(migrated_engine, tmp_path)
    d = jb.day_detail(migrated_engine, day, tmp_path / "reports")
    paper = [t for t in d["trades"] if t["book"] == "PAPER"]
    assert len(paper) == 1 and paper[0]["reason"] == "target"
    t = paper[0]
    assert t["entry_fill"] == 120.5 and t["entry_ask"] == 120.5 and t["entry_order"] == 120.9
    assert t["exit_fill"] == 131.0 and t["exit_bid"] == 131.0 and t["stop_index"] == 23985
    assert d["summary"]["books"]["PAPER"]["trades"] == 1
    assert d["summary"]["strategies"]["pdh_pdl_breakout"]["reasons"] == {"target": 1}
    assert d["signals"] and d["signals"][0]["traded"] is True
    assert jb.trading_days(migrated_engine, day, day) == [day]

    wb = load_workbook(io.BytesIO(jb.xlsx([d])))
    assert wb.sheetnames == ["Days", "Trades", "Signals", "Paper vs backtest", "Alerts"]
    head = [c.value for c in wb["Trades"][1]]
    assert {"ref", "strategy", "entry_order", "entry_ask", "entry_fill", "reason"} <= set(head)
    assert wb["Days"].max_row == 2

    pack = jb.ai_pack(load_config(), [d])
    assert pack["format"] == jb.PACK_FORMAT and "Analyse thoroughly" in pack["instructions"]
    assert pack["days"][0]["date"] == str(day) and "vol_engulf_15m" in pack["system"]["strategies"]
    assert "key" not in json.dumps(pack["system"]).lower()  # no secrets in the context


class FakeProvider:
    name = "fake"

    def __init__(self) -> None:
        self.user = ""

    async def complete(self, system: str, user: str, schema: Any, t: float, m: int) -> Any:
        self.user = user
        ans = {
            "summary": "one winning trade",
            "strategies": [
                {
                    "strategy": "pdh_pdl_breakout",
                    "verdict": "not enough data",
                    "evidence": "1 trade",
                }
            ],
            "execution": "no slippage",
            "bugs": [],
            "changes": ["keep collecting"],
        }
        return json.dumps(ans), None, None


def test_ai_review_saves_a_report(
    migrated_engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    day = _one_trade(migrated_engine, tmp_path)
    fake = FakeProvider()
    import app.ai.providers as prov

    monkeypatch.setattr(prov, "make_provider", lambda slot, sec: fake)
    r = asyncio.run(
        jb.run_ai_review(load_config(), migrated_engine, day, day, reports=tmp_path / "reports")
    )
    assert r["status"] == "done" and json.loads(fake.user)["days"][0]["date"] == str(day)
    md = (tmp_path / "reports" / "ai_review" / f"{day}_{day}.md").read_text()
    assert "one winning trade" in md and "keep collecting" in md
    assert jb.reviews(tmp_path / "reports")[0]["period"] == f"{day}_{day}"
    monkeypatch.setattr(prov, "make_provider", lambda slot, sec: None)
    r = asyncio.run(
        jb.run_ai_review(load_config(), migrated_engine, day, day, reports=tmp_path / "reports")
    )
    assert r["status"].startswith("no AI provider")


def test_journal_endpoints_on_the_after_hours_server(
    migrated_engine: Engine, tmp_path: Path
) -> None:
    from app.api.auth import Auth, hash_password
    from app.services.lab_service import Jobs, create_lab_app

    day = _one_trade(migrated_engine, tmp_path)
    c = TestClient(
        create_lab_app(
            load_config(), Auth(hash_password("pw-1234567890")), Jobs(), db=migrated_engine
        )
    )
    assert c.get("/api/journal/day", params={"date": str(day)}).status_code == 401
    c.post("/api/login", json={"password": "pw-1234567890"}, headers={"X-Algo": "1"})
    span = {"date_from": str(day), "date_to": str(day)}
    assert c.get("/api/journal/days", params=span).json() == [str(day)]
    d = c.get("/api/journal/day", params={"date": str(day)}).json()
    assert d["trades"] and d["market"] is not None
    x = c.get("/api/journal/xlsx", params=span)
    assert x.status_code == 200 and "attachment" in x.headers["content-disposition"]
    p = c.get("/api/journal/ai-pack", params=span)
    assert p.status_code == 200 and p.json()["format"] == jb.PACK_FORMAT
    assert c.get("/api/journal/day", params={"date": "10-12-2026"}).status_code == 400
    assert "providers" in c.get("/api/journal/ai").json()
