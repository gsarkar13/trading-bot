"""Clock drift: one lost UDP packet must not block entries; alerts only on change."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from app.config.schema import PlatformConfig
from app.core import hostchecks
from app.engine.engine import Health
from app.services import engine_service
from app.services.engine_service import EngineService


def test_falls_back_to_the_next_server(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[str] = []

    def fake(server: str, timeout: float = 2.0) -> float | None:
        asked.append(server)
        return 4.0 if server == "b" else None

    monkeypatch.setattr(hostchecks, "ntp_offset_ms", fake)
    assert hostchecks.clock_offset_ms(["a", "b", "c"]) == 4.0
    assert asked == ["a", "a", "b"]  # two tries on the first, then the next server
    monkeypatch.setattr(hostchecks, "ntp_offset_ms", lambda s, t=2.0: None)
    assert hostchecks.clock_offset_ms(["a", "b"]) is None


class Stop(Exception):
    pass


def test_alerts_only_when_the_state_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    answers = iter([None, None, 3.0, 2.0, 900.0])
    monkeypatch.setattr(engine_service, "clock_offset_ms", lambda servers: next(answers))
    n = {"sleeps": 0}

    async def sleep(_s: float) -> None:
        n["sleeps"] += 1
        if n["sleeps"] >= 5:
            raise Stop

    monkeypatch.setattr(engine_service.asyncio, "sleep", sleep)
    alerts: list[tuple[str, str]] = []
    fake: Any = SimpleNamespace(
        cfg=PlatformConfig(),
        health=Health(data_login=True),
        alerts=SimpleNamespace(emit=lambda lvl, cat, msg: alerts.append((lvl, msg))),
    )
    with pytest.raises(Stop):
        asyncio.run(EngineService._clock_checks(fake))
    msgs = [m for _, m in alerts]
    assert msgs == [
        "clock drift unknown (no time server answered): entries blocked",
        "clock drift 3 ms: entries allowed again",
        "clock drift 900 ms: entries blocked",
    ]
    assert fake.health.clock_drift_ms == 900.0
