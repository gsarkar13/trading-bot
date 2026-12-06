"""One-tap Fyers login (D87): the always-on service finishes the login when Fyers sends the
phone's browser back to it; only the state of a link we issued (15 minutes, once) counts."""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from app.adapters.fyers import login_state
from app.api.auth import Auth, hash_password
from app.config.loader import load_config
from app.services import lab_service
from app.services.lab_service import Jobs, create_lab_app

NOW = dt.datetime(2026, 12, 7, 3, 20, tzinfo=dt.UTC)


def test_state_is_single_use_and_expires(tmp_path: Path) -> None:
    f = tmp_path / "s.json"
    st = login_state.issue(NOW, f)
    assert not login_state.consume("wrong", NOW, f)
    assert login_state.consume(st, NOW + dt.timedelta(minutes=14), f)
    assert not login_state.consume(st, NOW, f)  # used up
    st = login_state.issue(NOW, f)
    assert not login_state.consume(st, NOW + dt.timedelta(minutes=16), f)  # too old
    assert not login_state.consume(None, NOW, tmp_path / "missing.json")


@pytest.fixture
def client(
    migrated_engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[TestClient, list[Any], list[str]]:
    monkeypatch.setattr(login_state, "STATE_FILE", tmp_path / "state.json")
    finished: list[Any] = []
    told: list[str] = []
    monkeypatch.setattr(
        lab_service,
        "_finish_fyers",
        lambda cfg, url: finished.append(url) or NOW + dt.timedelta(hours=27),
    )

    async def notify(cfg: Any, text: str) -> None:
        told.append(text)

    monkeypatch.setattr(lab_service, "_notify", notify)
    app = create_lab_app(
        load_config(), Auth(hash_password("pw-1234567890")), Jobs(), db=migrated_engine
    )
    return TestClient(app), finished, told


def test_a_link_we_issued_logs_in_without_the_lab_password(
    client: tuple[TestClient, list[Any], list[str]],
) -> None:
    c, finished, told = client
    st = login_state.issue(dt.datetime.now(dt.UTC))
    r = c.get("/fyers/callback", params={"s": "ok", "code": "200", "auth_code": "AC1", "state": st})
    assert r.status_code == 200 and "Logged in to Fyers" in r.text
    assert len(finished) == 1 and "auth_code=AC1" in finished[0]
    assert told and told[0].startswith("✅ Fyers logged in")
    # the same redirect again (a reload, or someone replaying it): refused
    r = c.get("/fyers/callback", params={"s": "ok", "auth_code": "AC1", "state": st})
    assert r.status_code == 400 and len(finished) == 1


def test_unknown_state_and_fyers_errors_are_refused(
    client: tuple[TestClient, list[Any], list[str]],
) -> None:
    c, finished, _ = client
    login_state.issue(dt.datetime.now(dt.UTC))
    r = c.get("/fyers/callback", params={"s": "ok", "auth_code": "AC1", "state": "guessed"})
    assert r.status_code == 400 and "no longer valid" in r.text
    r = c.get("/fyers/callback", params={"s": "error", "message": "<b>user cancelled</b>"})
    assert r.status_code == 400 and "&lt;b&gt;" in r.text  # escaped, never raw HTML
    assert finished == []


def test_reachable_under_the_tailscale_https_name_only(
    client: tuple[TestClient, list[Any], list[str]],
) -> None:
    c, finished, _ = client
    st = login_state.issue(dt.datetime.now(dt.UTC))
    r = c.get(
        "/fyers/callback",
        params={"s": "ok", "auth_code": "AC1", "state": st},
        headers={"Host": "algo-server.tail1234.ts.net"},
    )
    assert r.status_code == 200 and len(finished) == 1
    r = c.get("/fyers/callback", headers={"Host": "evil.example"})
    assert r.status_code == 400 and len(finished) == 1  # DNS rebinding still refused
