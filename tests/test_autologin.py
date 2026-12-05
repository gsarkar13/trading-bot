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


# ------------------------------------------------------------------ Fyers
def fyers_server(pin_ok: bool = True, otp_fail_first: bool = False) -> tuple[Any, list[Any]]:
    calls: list[Any] = []
    state = {"otp": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content or b"{}")
        calls.append((req.url.path, body, dict(req.headers)))
        p = req.url.path
        if p.endswith("send_login_otp_v2"):
            return httpx.Response(200, json={"request_key": "k1"})
        if p.endswith("verify_otp"):
            state["otp"] += 1
            if otp_fail_first and state["otp"] == 1:
                return httpx.Response(400, json={"message": "invalid otp"})
            return httpx.Response(200, json={"request_key": "k2"})
        if p.endswith("verify_pin_v2"):
            if not pin_ok:
                return httpx.Response(400, json={"message": "invalid pin"})
            return httpx.Response(200, json={"data": {"access_token": "web-token"}})
        if p.endswith("/api/v3/token"):
            return httpx.Response(
                308, json={"Url": "https://example.com/cb?s=ok&auth_code=AC123&state=x"}
            )
        return httpx.Response(404, json={})

    return httpx.Client(transport=httpx.MockTransport(handler)), calls


def test_fyers_login_sequence_and_fields() -> None:
    c, calls = fyers_server()
    url = fya.login_redirect(
        "XA12345",
        "1234",
        RFC_SECRET,
        "ABCD1234-100",
        "https://example.com/cb",
        c,
        sleep=lambda s: None,
        now=lambda: T0,
    )
    assert "auth_code=AC123" in url
    paths = [x[0].rsplit("/", 1)[-1] for x in calls]
    assert paths == ["send_login_otp_v2", "verify_otp", "verify_pin_v2", "token"]
    assert calls[0][1] == {"fy_id": base64.b64encode(b"XA12345").decode(), "app_id": "2"}
    assert calls[1][1] == {"request_key": "k1", "otp": totp(RFC_SECRET, T0)}
    assert calls[2][1] == {
        "request_key": "k2",
        "identity_type": "pin",
        "identifier": base64.b64encode(b"1234").decode(),
    }
    tok = calls[3]
    assert tok[2]["authorization"] == "Bearer web-token"
    assert tok[1]["app_id"] == "ABCD1234" and tok[1]["appType"] == "100"
    assert tok[1]["fyers_id"] == "XA12345" and tok[1]["redirect_uri"] == "https://example.com/cb"


def test_fyers_refused_totp_is_retried_once() -> None:
    c, calls = fyers_server(otp_fail_first=True)
    waits: list[float] = []
    fya.login_redirect(
        "XA1", "1234", RFC_SECRET, "A-100", "https://e/cb", c, sleep=waits.append, now=lambda: T0
    )
    assert [x[0].rsplit("/", 1)[-1] for x in calls].count("verify_otp") == 2 and waits


def test_fyers_wrong_pin_is_never_retried() -> None:
    c, calls = fyers_server(pin_ok=False)
    with pytest.raises(fya.LoginRefused, match="verify_pin"):
        fya.login_redirect(
            "XA1",
            "0000",
            RFC_SECRET,
            "A-100",
            "https://e/cb",
            c,
            sleep=lambda s: None,
            now=lambda: T0,
        )
    assert [x[0].rsplit("/", 1)[-1] for x in calls].count("verify_pin_v2") == 1
    assert all("0000" not in str(x) for x in calls[-1][1].values())  # PIN sent base64 only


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
