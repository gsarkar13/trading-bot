"""Daily broker logins without manual input (D84): TOTP, the Fyers and Flattrade request
sequences (against fake brokers), lockout safety, the tool, and the vault passphrase."""

from __future__ import annotations

import asyncio
import base64
import datetime as dt
import hashlib
import json
from pathlib import Path
from typing import Any

import httpx2 as httpx
import pytest
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from app.adapters.flattrade import autologin as fta
from app.adapters.flattrade.auth import parse_redirect as ft_parse
from app.adapters.fyers import autologin as fya
from app.core import vault as vault_mod
from app.core.totp import totp, valid_secret
from app.db.models import LoginSession
from app.tools import autologin as tool
from tests.test_watchdog import Clock, FakeLink, ist, wd

RFC_SECRET = base64.b32encode(b"12345678901234567890").decode()  # RFC 6238 test key
T0 = 1_000_000_005.0  # 25 s left in its 30 s window: no waiting


def test_totp_matches_rfc6238_vectors() -> None:
    assert totp(RFC_SECRET, 59) == "287082"
    assert totp(RFC_SECRET, 1111111109) == "081804"
    assert totp(RFC_SECRET, 1234567890) == "005924"
    assert totp(RFC_SECRET.lower(), 59) == "287082"  # case and spaces don't matter
    assert valid_secret(RFC_SECRET) and not valid_secret("123456") and not valid_secret("!!")


# ------------------------------------------------------------------ Fyers (refresh token)
def refresh_server(reply: dict[str, Any], status: int = 200) -> tuple[Any, list[Any]]:
    calls: list[Any] = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append((req.url.path, json.loads(req.content)))
        return httpx.Response(status, json=reply)

    return httpx.Client(transport=httpx.MockTransport(handler)), calls


def test_fyers_refresh_token_login_sends_the_official_fields() -> None:
    c, calls = refresh_server({"s": "ok", "access_token": "AT-1"})
    assert fya.refresh_access_token("ABCD1234-100", "SECRET", "RT-9", "1234", c) == "AT-1"
    [(path, body)] = calls
    assert path == "/api/v3/validate-refresh-token"
    assert body == {
        "grant_type": "refresh_token",
        "appIdHash": hashlib.sha256(b"ABCD1234-100:SECRET").hexdigest(),
        "refresh_token": "RT-9",
        "pin": "1234",
    }


def test_fyers_refusal_and_outage_are_told_apart() -> None:
    c, _ = refresh_server({"s": "error", "code": -413, "message": "Invalid pin"}, 400)
    with pytest.raises(fya.LoginRefused, match="Invalid pin"):
        fya.refresh_access_token("A-100", "S", "RT", "0000", c)
    c, _ = refresh_server({}, 503)
    with pytest.raises(fya.AutoLoginError) as e:
        fya.refresh_access_token("A-100", "S", "RT", "1234", c)
    assert not isinstance(e.value, fya.LoginRefused)  # an outage is retried next run


# ------------------------------------------------------------------ Flattrade
def flattrade_server(emsgs: list[str]) -> tuple[Any, list[Any]]:
    calls: list[Any] = []

    def handler(req: httpx.Request) -> httpx.Response:
        p = req.url.path
        if p == "/auth/session":
            calls.append((p, None))
            return httpx.Response(200, text="a" * 64)
        body = json.loads(req.content)
        calls.append((p, body))
        e = emsgs.pop(0) if emsgs else ""
        if e:
            return httpx.Response(200, json={"emsg": e, "RedirectURL": ""})
        return httpx.Response(
            200, json={"emsg": "", "RedirectURL": "https://me/cb?code=RC7770000000000000"}
        )

    return httpx.Client(transport=httpx.MockTransport(handler)), calls


def test_flattrade_login_sends_what_the_login_page_sends() -> None:
    c, calls = flattrade_server([])
    code = fta.login_request_code(
        "ab123", "pass word", RFC_SECRET, "KEY1", c, sleep=lambda s: None, now=lambda: T0
    )
    assert code == "RC7770000000000000"
    _, body = calls[1]
    assert body["UserName"] == "AB123" and body["APIKey"] == "KEY1" and body["Sid"] == "a" * 64
    assert body["Password"] == hashlib.sha256(b"pass word").hexdigest()
    assert body["PAN_DOB"] == totp(RFC_SECRET, T0) and body["Source"] == "AUTHPAGE"
    assert body["Override"] == ""


def test_flattrade_duplicate_session_is_taken_over_and_errors_refuse() -> None:
    c, calls = flattrade_server(["DUPLICATE"])
    assert (
        fta.login_request_code("U", "p", RFC_SECRET, "K", c, sleep=lambda s: None, now=lambda: T0)
        == "RC7770000000000000"
    )
    assert [b["Override"] for p, b in calls if p == "/ftauth"] == ["", "Y"]
    c, calls = flattrade_server(["Invalid Password"])
    with pytest.raises(fta.LoginRefused, match="Invalid Password"):
        fta.login_request_code("U", "p", RFC_SECRET, "K", c, sleep=lambda s: None, now=lambda: T0)
    assert len([p for p, _ in calls if p == "/ftauth"]) == 1  # a refusal is never retried


def test_flattrade_redirect_parsing_accepts_code_and_request_code() -> None:
    assert ft_parse("https://me/cb?code=AbCdEf1234567890") == "AbCdEf1234567890"
    assert ft_parse("https://me/cb?request_code=XyZ1234567890123") == "XyZ1234567890123"
    assert fta.request_code_of("https://me/cb?code=Q1W2E3R4T5Y6U7I8O9") == "Q1W2E3R4T5Y6U7I8O9"
    with pytest.raises(fta.LoginRefused):
        fta.request_code_of("https://me/cb?code=200")


# ------------------------------------------------------------------ the tool
class FakeVault:
    def __init__(self) -> None:
        self.d: dict[str, Any] = {}

    def get(self, k: str) -> Any:
        return self.d.get(k)

    def put(self, k: str, v: Any) -> None:
        self.d[k] = v


def test_tool_stops_for_the_day_after_a_refusal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(tool, "STATE", tmp_path)
    v = FakeVault()
    v.put(tool.KEYS["fyers"], json.dumps({"user_id": "U", "pin": "1", "totp_secret": RFC_SECRET}))
    now = dt.datetime(2026, 12, 7, 3, 5, tzinfo=dt.UTC)
    tries: list[str] = []

    def refused(*a: Any) -> dt.datetime:
        tries.append("x")
        raise fya.LoginRefused("verify_pin: invalid pin")

    monkeypatch.setattr(tool, "fyers_login", refused)
    [line] = tool.run(None, None, v, now, force=False, only=None)
    assert line.startswith("⛔ fyers") and "stop" in line and "invalid pin" in line
    [line] = tool.run(None, None, v, now, force=False, only=None)
    assert line.startswith("⏸") and tries == ["x"]  # not tried again today
    monkeypatch.setattr(tool, "fyers_login", lambda *a: now + dt.timedelta(hours=20))
    [line] = tool.run(None, None, v, now, force=True, only=None)  # after fixing: --force
    assert line.startswith("✅ fyers") and not tool.refused_marker("fyers", now.date()).exists()


class Sec:
    from pydantic import SecretStr

    fyers_app_id = SecretStr("ABCD1234-100")
    fyers_app_secret = SecretStr("SECRET")


def test_fyers_needs_one_link_login_then_logs_in_by_itself(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from app.tools import login

    monkeypatch.setattr(tool, "STATE", tmp_path)
    v = FakeVault()
    v.put(tool.KEYS["fyers"], json.dumps({"user_id": "XA1", "pin": "1234"}))
    now = dt.datetime.now(dt.UTC)
    [line] = tool.run(None, Sec(), v, now, force=False, only=None)
    assert line.startswith("🔗 fyers") and "link login" in line  # no refresh token yet
    assert not tool.refused_marker("fyers", now.date()).exists()  # not a refusal
    exp = (now + dt.timedelta(days=10)).isoformat()
    v.put(login.REFRESH_KEY, json.dumps({"refresh_token": "RT", "expires_at": exp}))
    got: list[Any] = []
    monkeypatch.setattr(fya, "refresh_access_token", lambda *a, **k: got.append(a) or "AT-NEW")
    monkeypatch.setattr(
        login, "store_access_token", lambda cfg, vault, tok, app, n: n + dt.timedelta(hours=20)
    )
    [line] = tool.run(None, Sec(), v, now, force=False, only=None)
    assert line.startswith("✅ fyers") and "ends in" not in line
    assert got == [("ABCD1234-100", "SECRET", "RT", "1234")]
    exp = (now + dt.timedelta(days=1, hours=2)).isoformat()  # about to run out
    v.put(login.REFRESH_KEY, json.dumps({"refresh_token": "RT", "expires_at": exp}))
    [line] = tool.run(None, Sec(), v, now, force=False, only=None)
    assert "ends in 1 day(s)" in line


def test_link_login_saves_the_refresh_token(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.adapters.fyers import auth
    from app.config.schema import PlatformConfig
    from app.tools import login

    class S(Sec):
        fyers_redirect_uri = "https://example.com/cb"

    monkeypatch.setattr(auth, "exchange_code_full", lambda *a: ("AT", "RT-15D"))
    monkeypatch.setattr(login, "store_access_token", lambda *a: dt.datetime.now(dt.UTC))
    v = FakeVault()
    login.finish_login(PlatformConfig(), S(), "https://example.com/cb?s=ok&auth_code=AC1", None, v)
    saved = json.loads(v.get(login.REFRESH_KEY))
    assert saved["refresh_token"] == "RT-15D"
    left = dt.datetime.fromisoformat(saved["expires_at"]) - dt.datetime.now(dt.UTC)
    assert dt.timedelta(days=14, hours=23) < left <= dt.timedelta(days=15)


def test_tool_does_nothing_without_stored_credentials() -> None:
    assert tool.run(None, None, FakeVault(), dt.datetime.now(dt.UTC), False, None) == []
    assert tool.status(FakeVault()) == {"fyers": False, "flattrade": False}


# ------------------------------------------------------------------ vault + reminder
def test_passphrase_from_the_unlock_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    f = tmp_path / "vault.env"
    f.write_text('ALGO_VAULT_PASSPHRASE="my \\"secret\\" pa\\\\ss"\n')
    monkeypatch.delenv(vault_mod.ENV_VAR, raising=False)
    monkeypatch.setattr(vault_mod, "RUN_ENV", f)
    assert vault_mod.get_passphrase() == 'my "secret" pa\\ss'


def test_no_login_reminder_when_the_automatic_login_worked(
    migrated_engine: Engine, tmp_path: Path
) -> None:
    clock = Clock(ist(8, 46))
    w, tg = wd(migrated_engine, tmp_path, FakeLink(), clock, is_trading_day=lambda d: True)
    with Session(migrated_engine) as s:
        s.add(
            LoginSession(
                provider="fyers",
                purpose="data",
                instance_id=w.cfg.instance.instance_id,
                trading_date=clock().date(),
                obtained_at=clock(),
                expires_at=clock() + dt.timedelta(hours=20),
                status="VALID",
                token_fingerprint="abcd1234",
            )
        )
        s.commit()
    asyncio.run(w.login_reminder())
    assert not any("Daily login" in t for _, t in tg.sent)


def test_timer_units_run_before_the_engine_and_need_the_vault() -> None:
    from app.config.loader import REPO_ROOT

    d = REPO_ROOT / "deploy" / "linux"
    t = (d / "algo-autologin.timer").read_text()
    assert "Mon..Fri *-*-* 08:35:00 Asia/Kolkata" in t and "Persistent=true" in t
    u = (d / "algo-autologin.service").read_text()
    assert "ConditionPathExists=/run/algo/vault.env" in u and "autologin run" in u
    assert (
        "enable --now algo-autologin.timer" in (REPO_ROOT / "deploy" / "linux_setup.sh").read_text()
    )


# ------------------------------------------------------------------ no secrets in logs
def test_only_logsetup_configures_logging() -> None:
    from app.config.loader import REPO_ROOT

    offenders = [
        str(p.relative_to(REPO_ROOT))
        for p in (REPO_ROOT / "app").rglob("*.py")
        if "logging.basicConfig(" in p.read_text(encoding="utf-8") and p.name != "logsetup.py"
    ]
    assert offenders == []  # everything goes through setup_logging (redaction, quiet HTTP)


def test_tool_logging_never_prints_the_bot_token() -> None:
    import io
    import logging

    from app.core.logsetup import setup_logging

    logging.disable(logging.NOTSET)  # other tests may have silenced logging
    setup_logging(None)
    for name in ("httpx2", "httpx", "autologin"):  # alembic's fileConfig disables loggers
        logging.getLogger(name).disabled = False
    buf = io.StringIO()
    for h in logging.getLogger().handlers:
        if isinstance(h, logging.StreamHandler):
            h.setStream(buf)
    c = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={})))
    c.post("https://api.telegram.org/bot9033572184:AAFakeTokenValue_xyz/sendMessage", json={})
    logging.getLogger("autologin").info("done")
    out = buf.getvalue()
    assert "AAFakeTokenValue_xyz" not in out and "done" in out
