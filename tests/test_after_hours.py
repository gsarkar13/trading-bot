"""After-hours / always-on (D82): restart alert without the vault, the restart-needed
notice, no automatic restarts, and the read-only dashboard pages on the lab service."""

from __future__ import annotations

import asyncio
import datetime as dt
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from app.api.auth import Auth, hash_password
from app.config.loader import REPO_ROOT, load_config
from app.core.timeutil import IST
from app.data.bars import Bar
from app.data.store import upsert_bars
from app.db.seed import sync_strategies_table
from app.services.lab_service import Jobs, create_lab_app
from app.tools import boot_alert
from tests.test_watchdog import Clock, FakeLink, ist, wd


# ------------------------------------------------------------------ restart alert
def test_restart_alert_rules() -> None:
    # every restart is reported, locked or unlocked by itself (D83)
    assert boot_alert.should_send(reminder=False, locked=True, trading_day=False)
    assert boot_alert.should_send(reminder=False, locked=False, trading_day=True)
    # the 08:20 reminder: only on trading days, only while still locked
    assert boot_alert.should_send(reminder=True, locked=True, trading_day=True)
    assert not boot_alert.should_send(reminder=True, locked=True, trading_day=False)
    assert not boot_alert.should_send(reminder=True, locked=False, trading_day=True)


def test_restart_alert_text_has_the_command_and_no_secret() -> None:
    now = dt.datetime(2026, 12, 4, 2, 40, tzinfo=dt.UTC)
    t = boot_alert.message(now, reminder=False, trading_day=True)
    assert "restarted (Fri 04 Dec 08:10 IST)" in t and "sudo algo-unlock" in t
    assert "trading day" in t and "never in chat" in t
    r = boot_alert.message(now, reminder=True, trading_day=False)
    assert r.startswith("🔒 Reminder") and "trading day" not in r
    assert "--remember" in t
    u = boot_alert.message(now, reminder=False, trading_day=True, locked=False)
    assert "unlocked itself" in u and "--forget" in u and "LOCKED" not in u


def test_restart_alert_main_uses_its_own_settings_and_never_the_network(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Independent of the machine's own host.yaml / .env (on the server Telegram is on):
    the settings come from the test, and sending is faked."""
    from app.config import loader
    from app.config.schema import PlatformConfig, TelegramConfig

    sent: list[str] = []

    async def fake(token: str, chat: int, text: str) -> None:
        sent.append(text)

    monkeypatch.setattr(boot_alert, "_send", fake)
    monkeypatch.setattr(boot_alert, "VAULT_ENV", tmp_path / "vault.env")  # locked
    # Telegram off: nothing to send
    monkeypatch.setattr(loader, "load_config", lambda *a, **k: PlatformConfig())
    assert boot_alert.main([]) == 0 and sent == []
    # Telegram on: one message, saying locked, then unlocked once vault.env exists
    on = PlatformConfig(telegram=TelegramConfig(enabled=True, owner_chat_id=42))
    monkeypatch.setattr(loader, "load_config", lambda *a, **k: on)
    monkeypatch.setenv("ALGO_TELEGRAM_BOT_TOKEN", "test-token")
    assert boot_alert.main([]) == 0
    (tmp_path / "vault.env").write_text("x")
    assert boot_alert.main([]) == 0
    assert len(sent) == 2 and "LOCKED" in sent[0] and "unlocked itself" in sent[1]


# ------------------------------------------------------------------ restart needed
def test_restart_needed_notice_once_a_day_after_the_close(
    migrated_engine: Engine, tmp_path: Path
) -> None:
    clock = Clock(ist(15, 0))
    w, tg = wd(migrated_engine, tmp_path, FakeLink(), clock)
    flag = tmp_path / "reboot-required"
    w.reboot_flag = flag
    asyncio.run(w.reboot_notice())
    assert tg.sent == []  # nothing waiting
    flag.write_text("*** System restart required ***\n")
    flag.with_suffix(".pkgs").write_text("linux-image-6.8.0-90-generic\nlibc6\n")
    asyncio.run(w.reboot_notice())
    assert tg.sent == []  # market hours: never during the session
    clock.t = ist(16, 5)
    asyncio.run(w.reboot_notice())
    asyncio.run(w.reboot_notice())
    [(_, text)] = tg.sent  # once a day
    assert "libc6" in text and "sudo reboot" in text and "sudo algo-unlock" in text
    assert "--remember" in text


def test_setup_turns_off_automatic_restarts() -> None:
    s = (REPO_ROOT / "deploy" / "linux_setup.sh").read_text()
    assert 'Unattended-Upgrade::Automatic-Reboot "false";' in s
    assert "$nrconf{override_rc}{qr(^algo-)} = 0;" in s
    assert "enable algo-boot-alert.service" in s and "algo-locked-check.timer" in s
    for unit in ("algo-boot-alert.service", "algo-locked-check.service"):
        u = (REPO_ROOT / "deploy" / "linux" / unit).read_text()
        assert "vault.env" not in u  # must run while the vault is locked


# ------------------------------------------------------------------ read-only pages
def test_after_hours_pages_on_the_lab_service(migrated_engine: Engine) -> None:
    with Session(migrated_engine) as s:
        sync_strategies_table(s, dt.datetime(2026, 12, 4, tzinfo=dt.UTC))
        s.commit()
    bars = []
    # the two weekdays before today: /api/bars looks back from today, so fixed dates
    # stop working a week later (the test failed on 2026-12-12)
    d2 = dt.datetime.now(IST).date() - dt.timedelta(days=1)
    while d2.weekday() >= 5:
        d2 -= dt.timedelta(days=1)
    d1 = d2 - dt.timedelta(days=1)
    while d1.weekday() >= 5:
        d1 -= dt.timedelta(days=1)
    for day in (d1, d2):
        t0 = dt.datetime.combine(day, dt.time(9, 15), IST)
        for i in range(30):
            px = 24000.0 + i + (50 if day == d2 else 0)
            bars.append(Bar(t0 + dt.timedelta(minutes=i), px, px + 2, px - 2, px + 1))
    upsert_bars(migrated_engine, "INDEX|NIFTY", "1m", "fyers_hist", bars)
    c = TestClient(
        create_lab_app(
            load_config(), Auth(hash_password("pw-1234567890")), Jobs(), db=migrated_engine
        )
    )
    assert c.get("/api/trades").status_code == 401  # same login as the lab
    c.post("/api/login", json={"password": "pw-1234567890"}, headers={"X-Algo": "1"})
    for path in ("/api/trades", "/api/events", "/api/signals", "/api/journal", "/api/gate"):
        assert c.get(path).status_code == 200, path
    assert "books" in c.get("/api/books").json()
    rows = c.get("/api/strategies").json()
    assert rows and all(r["effective_mode"] == "OFF" for r in rows)
    assert any(r["id"] == "pivot_r1s1_15m" for r in rows)
    # read-only: no way to switch a strategy on from here
    assert c.post(
        "/api/strategies/pivot_r1s1_15m/active", json={"active": True}, headers={"X-Algo": "1"}
    ).status_code in (404, 405)
    b = c.get("/api/bars", params={"key": "INDEX|NIFTY", "tf": "5", "days": 1}).json()
    assert len(b["bars"]) == 6 and b["prior_day"]["high"] == 24031.0
    # an option the recorder did not store: 404; one it stored: its candles (D108)
    opt = "OPT|NIFTY|2026-12-08|24000|CE"
    assert c.get("/api/bars", params={"key": opt}).status_code == 404
    from app.data.store import load_bars

    last3 = load_bars(migrated_engine, "INDEX|NIFTY", "1m", "fyers_hist")[-3:]
    upsert_bars(
        migrated_engine,
        opt,
        "1m",
        "fyers_hist",
        [Bar(x.ts, 120, 125, 118, 124, 650) for x in last3],
    )
    ob = c.get("/api/bars", params={"key": opt, "tf": "1", "days": 1}).json()
    assert len(ob["bars"]) == 3 and ob["bars"][0]["volume"] == 650
    assert c.get("/api/bars", params={"key": "FUT|NIFTY|2026-12-29"}).status_code == 400
    assert c.get("/api/bars", params={"key": "EQ|broken"}).status_code == 400
    assert c.get("/api/option-strikes").json()["expiries"] == []
    ch = c.get("/api/strategy-chart", params={"sid": "pivot_r1s1_15m", "u": "NIFTY", "tf": 5})
    assert ch.status_code == 200 and ch.json()["bars"]


# ------------------------------------------------------------------ automatic unlock (D83)
def test_vault_check_accepts_only_the_right_passphrase(tmp_path: Path) -> None:
    from app.core.vault import Vault
    from app.tools.vault_check import check

    path = tmp_path / "vault.json"
    assert check(path, "anything-at-all") == 0  # no vault yet: first unlock creates it
    Vault(path, "right-passphrase").put("x", 1)
    assert check(path, "right-passphrase") == 0
    assert check(path, "wrong-passphrase") == 3
    assert Vault(path, "right-passphrase").get("x") == 1  # unchanged by the checks


def test_unlock_script_remembers_only_on_request_and_only_a_checked_passphrase() -> None:
    import shutil
    import subprocess

    s = (REPO_ROOT / "deploy" / "linux" / "algo-unlock.sh").read_text()
    if shutil.which("bash"):  # a Windows PC may have no bash: the content checks still run
        assert subprocess.run(["bash", "-n", "-c", s]).returncode == 0  # noqa: S603,S607
    for flag in ("--remember", "--forget", "--auto"):
        assert flag in s
    # the check comes before anything is written, and the file is root-only
    assert s.index("app.tools.vault_check") < s.index("/run/algo/vault.env")
    assert s.index("app.tools.vault_check") < s.index('> "$SAVED"')
    assert 'chmod 0400 "$SAVED"' in s and "install -d -m 0700 -o root -g root" in s
    assert 'if [ "$MODE" = --remember ]' in s  # never saved without asking
    u = (REPO_ROOT / "deploy" / "linux" / "algo-autounlock.service").read_text()
    assert "ConditionPathExists=/etc/algo/vault.pass" in u and "--auto" in u
    for unit in ("algo-watchdog.service", "algo-engine.service", "algo-boot-alert.service"):
        assert "algo-autounlock.service" in (REPO_ROOT / "deploy" / "linux" / unit).read_text()
    assert "enable algo-autounlock.service" in (REPO_ROOT / "deploy" / "linux_setup.sh").read_text()


def test_auto_unlock_does_not_wait_for_units_ordered_after_it(tmp_path: Path) -> None:
    """At boot, a waiting systemctl call on a unit ordered After= algo-autounlock deadlocks
    until the unit's timeout, which marks it failed although the vault is unlocked."""
    import os
    import re
    import shutil
    import subprocess

    s = (REPO_ROOT / "deploy" / "linux" / "algo-unlock.sh").read_text()
    after_autounlock = [
        u.name
        for u in (REPO_ROOT / "deploy" / "linux").glob("*.service")
        if re.search(r"^After=.*\balgo-autounlock\.service\b", u.read_text(), re.M)
    ]
    assert "algo-watchdog.service" in after_autounlock
    for line in s.splitlines():
        m = re.match(r"\s*(?:if !\s+)?systemctl (start|restart)\b(.*)", line)
        if m and any(u in m.group(2) for u in after_autounlock):
            assert '"${NOBLOCK[@]}"' in m.group(2), line

    if not shutil.which("bash"):
        return
    # run the tail of the script with a fake systemctl: --auto queues, a manual unlock waits
    tail = s[s.index("NOBLOCK=()") :]
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "calls"
    fake = bindir / "systemctl"
    fake.write_text(f'#!/bin/sh\necho "$*" >> {log}\n')
    fake.chmod(0o755)
    env = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}"}
    for mode, want in (("--auto", "--no-block "), ("", "")):
        log.write_text("")
        subprocess.run(  # noqa: S603
            ["bash", "-c", f"set -euo pipefail; MODE={mode!r}\n{tail}"],  # noqa: S607
            env=env,
            check=True,
            capture_output=True,
        )
        calls = log.read_text().splitlines()
        assert calls[0] == f"restart {want}algo-watchdog.service"
        assert all(c.startswith(("restart " + want, "start " + want)) for c in calls)


def test_daily_check_endpoint_serves_the_latest_summary(
    migrated_engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D97: the Trades screen shows the latest daily check (both dashboards)."""
    import json

    import app.config.loader as loader

    d = tmp_path / "reports" / "daily_check"
    d.mkdir(parents=True)
    for day, m in (("2026-12-04", 5), ("2026-12-05", 7)):
        (d / f"{day}.json").write_text(json.dumps({"day": day, "matched": m}), encoding="utf-8")
    monkeypatch.setattr(loader, "REPO_ROOT", tmp_path)
    c = TestClient(
        create_lab_app(
            load_config(), Auth(hash_password("pw-1234567890")), Jobs(), db=migrated_engine
        )
    )
    c.post("/api/login", json={"password": "pw-1234567890"}, headers={"X-Algo": "1"})
    assert c.get("/api/daily-check").json() == {"day": "2026-12-05", "matched": 7}
    assert c.get("/api/daily-check", params={"date": "2026-12-04"}).json()["matched"] == 5
    assert c.get("/api/daily-check", params={"date": "../etc"}).json() == {}
