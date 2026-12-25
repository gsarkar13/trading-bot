"""D172: urgent alerts also ring the trader through CallMeBot."""

from __future__ import annotations

import asyncio
import datetime as dt
import urllib.parse
from pathlib import Path

from sqlalchemy import Engine

from app.core.timeutil import IST
from app.engine.alerts import AlertBus
from app.telegram.caller import CallMeBot, call_url, speakable
from tests.engine_harness import Clock
from tests.test_watchdog import FakeLink, wd


def test_call_url_is_encoded_and_speakable() -> None:
    u = call_url(
        "@trader", "🔴 RISK: new entries stopped & daily limit", "en-IN-Standard-A", 2, "missed"
    )
    q = urllib.parse.parse_qs(urllib.parse.urlparse(u).query)
    assert u.startswith("https://api.callmebot.com/start.php?")
    assert q["user"] == ["@trader"] and q["text"] == ["RISK: new entries stopped & daily limit"]
    assert q["lang"] == ["en-IN-Standard-A"] and q["rpt"] == ["2"] and q["cc"] == ["missed"]
    assert len(speakable("x" * 400)) == 250
    got: list[str] = []
    assert CallMeBot("@t", get=lambda url: got.append(url) or "OK " * 200)("hi").startswith("OK")
    assert got and "user=%40t" in got[0]


def _wd(db: Engine, tmp: Path, t: dt.datetime):  # type: ignore[no-untyped-def]
    clock = Clock(t)
    calls: list[str] = []
    w, tg = wd(db, tmp, FakeLink(), clock, caller=lambda text: calls.append(text) or "ok")
    return w, tg, calls, clock


def test_critical_alert_rings_once_per_gap_in_the_window(
    migrated_engine: Engine, tmp_path: Path
) -> None:
    w, tg, calls, clock = _wd(
        migrated_engine, tmp_path, dt.datetime(2026, 12, 28, 10, 0, tzinfo=IST)
    )
    bus = AlertBus(migrated_engine, "test", clock)

    async def go() -> None:
        bus.emit("critical", "RISK", "new entries stopped: daily loss limit")
        bus.emit("critical", "RECONCILE", "REAL: 1 mismatch")
        bus.emit("critical", "SERVER", "disk 91%")  # not worth a call
        bus.emit("warn", "DATA", "feed slow")
        await w.relay_alerts()
        assert (
            len(calls) == 1 and "RISK: new entries stopped" in calls[0] and "And 1 more" in calls[0]
        )
        assert any("RISK" in t for _, t in tg.sent)  # the message is still sent
        bus.emit("critical", "ENGINE", "error while handling a tick")
        await w.relay_alerts()
        assert len(calls) == 1  # within 10 minutes: message only
        clock.t = clock.t + dt.timedelta(minutes=11)
        bus.emit("critical", "ENGINE", "error in the engine timer")
        await w.relay_alerts()
        assert len(calls) == 2

    asyncio.run(go())


def test_no_calls_outside_the_window_or_on_holidays(
    migrated_engine: Engine, tmp_path: Path
) -> None:
    for t in (
        dt.datetime(2026, 12, 28, 20, 0, tzinfo=IST),  # evening
        dt.datetime(2026, 12, 27, 10, 0, tzinfo=IST),  # Sunday
    ):
        w, _tg, calls, _clock = _wd(migrated_engine, tmp_path, t)
        assert asyncio.run(w.ring("x")) is False and calls == []


def test_no_caller_means_messages_only(migrated_engine: Engine, tmp_path: Path) -> None:
    clock = Clock(dt.datetime(2026, 12, 28, 10, 0, tzinfo=IST))
    w, _tg = wd(migrated_engine, tmp_path, FakeLink(), clock)
    assert asyncio.run(w.ring("x")) is False


def test_lost_heartbeat_rings(migrated_engine: Engine, tmp_path: Path) -> None:
    from sqlalchemy.orm import Session

    from app.db.models import Instance

    w, tg, calls, _clock = _wd(
        migrated_engine, tmp_path, dt.datetime(2026, 12, 28, 10, 0, tzinfo=IST)
    )
    with Session(migrated_engine) as s:
        row = s.get(Instance, w.cfg.instance.instance_id)
        seen = dt.datetime(2026, 12, 28, 9, 50, tzinfo=IST).astimezone(dt.UTC)
        if row is None:
            s.add(
                Instance(
                    instance_id=w.cfg.instance.instance_id,
                    role="research",
                    host_label="pc",
                    last_seen_at=seen,
                )
            )
        else:
            row.last_seen_at = seen
        s.commit()
    asyncio.run(w.check_heartbeat())
    assert (
        any("HEARTBEAT LOST" in t for _, t in tg.sent) and calls and "heartbeat" in calls[0].lower()
    )
