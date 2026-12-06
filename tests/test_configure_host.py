"""The guided host settings tool: writes .env owner-only and host.yaml the loader accepts."""

from __future__ import annotations

import os
import stat
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from app.config.loader import load_config
from app.tools import configure_host as ch
from app.tools.set_password import write_hash

TG = "123456789:" + "A" * 35


def answers(*vals: str) -> Callable[[str], str]:
    it = iter(vals)
    return lambda _prompt: next(it)


def test_interactive_writes_env_and_a_valid_host_file(tmp_path: Path) -> None:
    env, host = tmp_path / ".env", tmp_path / "host.yaml"
    env.write_text("# keep me\nALGO_GEMINI_API_KEY=x\n", encoding="utf-8")
    ch.interactive(
        env,
        host,
        ask_visible=answers("bad id", "ABCD1234-100", "", "999.1.1.1", "13.127.250.122"),
        ask_hidden=answers("s3cretvalue", "not-a-token", TG),
    )
    e = ch.read_env(env)
    assert e["ALGO_FYERS_APP_ID"] == "ABCD1234-100"
    assert e["ALGO_FYERS_APP_SECRET"] == "s3cretvalue"
    assert e["ALGO_FYERS_REDIRECT_URI"] == ch.FYERS_DEFAULT_REDIRECT
    assert e["ALGO_TELEGRAM_BOT_TOKEN"] == TG
    assert e["ALGO_GEMINI_API_KEY"] == "x"
    assert "# keep me" in env.read_text(encoding="utf-8")
    if sys.platform != "win32":
        assert stat.S_IMODE(os.stat(env).st_mode) == 0o600
    ch.set_tailscale_ip("100.101.102.103", host)
    ch.set_chat_id("987654321", host)
    cfg = load_config((Path("config/default.yaml"), host))
    assert cfg.instance.instance_id == "SRV1"
    assert cfg.instance.instance_role.value == "research"  # paper only for now
    assert cfg.instance.registered_static_ip == "13.127.250.122"
    assert cfg.telegram.enabled and cfg.telegram.owner_chat_id == 987654321
    assert cfg.dashboard.extra_bind_hosts == ("100.101.102.103",)


def test_rerun_keeps_values_on_enter_and_never_duplicates(tmp_path: Path) -> None:
    env, host = tmp_path / ".env", tmp_path / "host.yaml"
    first = answers("ABCD1234-100", "https://example.com/cb", "13.127.250.122")
    ch.interactive(env, host, ask_visible=first, ask_hidden=answers("s3cretvalue", TG))
    ch.set_chat_id("987654321", host)
    ch.interactive(env, host, ask_visible=answers("", "", ""), ask_hidden=answers("", ""))
    text = env.read_text(encoding="utf-8")
    assert text.count("ALGO_FYERS_APP_ID=") == 1
    assert ch.read_env(env)["ALGO_FYERS_REDIRECT_URI"] == "https://example.com/cb"
    assert ch.read_host(host)["telegram"]["owner_chat_id"] == 987654321  # kept
    assert not ch.needs_chat_id(env, host)


def test_telegram_optional_and_chat_id_needed_only_with_a_token(tmp_path: Path) -> None:
    env, host = tmp_path / ".env", tmp_path / "host.yaml"
    ch.interactive(
        env,
        host,
        ask_visible=answers("ABCD1234-100", "", ""),
        ask_hidden=answers("s3cretvalue", ""),
    )
    assert "ALGO_TELEGRAM_BOT_TOKEN" not in ch.read_env(env)
    assert ch.read_host(host)["telegram"]["enabled"] is False
    assert not ch.needs_chat_id(env, host)
    ch.write_env(env, {"ALGO_TELEGRAM_BOT_TOKEN": TG})
    ch.interactive(env, host, ask_visible=answers("", "", ""), ask_hidden=answers("", ""))
    assert ch.needs_chat_id(env, host)
    assert "Telegram chat id" in ch.check(env, host)


def test_rejects_non_tailscale_and_bad_chat_ids(tmp_path: Path) -> None:
    host = tmp_path / "host.yaml"
    with pytest.raises(SystemExit):
        ch.set_tailscale_ip("13.127.250.122", host)
    with pytest.raises(SystemExit):
        ch.set_chat_id("12; rm -rf /", host)


def test_password_hash_is_written_owner_only(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text("ALGO_FYERS_APP_ID=ABCD1234-100\n", encoding="utf-8")
    os.chmod(env, 0o644)
    write_hash(env, "scrypt$abc")
    assert "ALGO_FYERS_APP_ID=ABCD1234-100" in env.read_text(encoding="utf-8")
    if sys.platform != "win32":
        assert stat.S_IMODE(os.stat(env).st_mode) == 0o600


def test_check_never_prints_values(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    env, host = tmp_path / ".env", tmp_path / "host.yaml"
    ch.write_env(env, {"ALGO_FYERS_APP_SECRET": "s3cretvalue"})
    ch.check(env, host)
    assert "s3cretvalue" not in capsys.readouterr().out


def test_flattrade_values_kept_hidden_and_rerun_keeps_them(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    seen_hidden: list[str] = []

    def hidden(prompt: str) -> str:
        seen_hidden.append(prompt)
        return {"API key": "KEY12345abc", "API secret": "SEC98765xyz"}[
            "API key" if "key" in prompt else "API secret"
        ]

    ch.flattrade(env, ask_visible=lambda p: "ft012345", ask_hidden=hidden)
    vals = ch.read_env(env)
    assert vals["ALGO_FLATTRADE_USER_ID"] == "FT012345"
    assert vals["ALGO_FLATTRADE_API_KEY"] == "KEY12345abc"
    assert vals["ALGO_FLATTRADE_API_SECRET"] == "SEC98765xyz"
    assert len(seen_hidden) == 2 and all("Flattrade API" in x for x in seen_hidden)
    if sys.platform != "win32":
        assert stat.S_IMODE(os.stat(env).st_mode) == 0o600
    ch.flattrade(env, ask_visible=lambda p: "", ask_hidden=lambda p: "")  # Enter keeps
    assert ch.read_env(env)["ALGO_FLATTRADE_API_KEY"] == "KEY12345abc"
