"""Guided settings for this host: `python -m app.tools.configure_host`.

Run from the repository folder as the service user. On the server,
`sudo bash deploy/linux_configure.sh` does that for you.

Interactive (no flags): asks for the Fyers app id, app secret and redirect URL, the
Telegram bot token and the server's static IP. Secret input is hidden, and Enter keeps
the value already there. Values go to `.env` (owner-only, mode 600). The non-secret
per-host settings go to `config/host.yaml`. Only names are printed, never values.

Flags (non-interactive, used by the setup script):
    --tailscale-ip 100.x.y.z   let the dashboard also listen on this Tailscale address
    --telegram-chat-id N       the chat the bot obeys (from the bot's /start reply)
    --needs-chat-id            exit 0 if Telegram is on but has no chat id yet, else 1
    --check                    print what is set (names only)
    --flattrade                only the Flattrade API values (user id, API key, secret)
"""

from __future__ import annotations

import argparse
import getpass
import ipaddress
import os
import re
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml

from app.config.loader import REPO_ROOT

ENV = Path(".env")
HOST = REPO_ROOT / "config" / "host.yaml"
FYERS_DEFAULT_REDIRECT = "https://trade.fyers.in/api-login/redirect-uri/index.html"

APP_ID_RE = re.compile(r"^[A-Z0-9]{4,20}-\d{3}$")
TG_TOKEN_RE = re.compile(r"^\d{5,12}:[A-Za-z0-9_-]{30,}$")

SERVER_INSTANCE = {
    "instance_id": "SRV1",
    # paper only until a strategy passes its gate and the IP is registered (RUNBOOK 2)
    "instance_role": "research",
    "host_label": "lightsail-mumbai",
}


# ------------------------------------------------------------------ .env
def read_env(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if path.exists():
        for ln in path.read_text(encoding="utf-8").splitlines():
            if "=" in ln and not ln.lstrip().startswith("#"):
                k, v = ln.split("=", 1)
                out[k.strip()] = v.strip()
    return out


def write_env(path: Path, updates: dict[str, str]) -> None:
    """Replace or add KEY=value lines, keep every other line, owner-only permissions."""
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    done: set[str] = set()
    new: list[str] = []
    for ln in lines:
        k = ln.split("=", 1)[0].strip() if "=" in ln and not ln.lstrip().startswith("#") else ""
        if k in updates:
            if k not in done:
                new.append(f"{k}={updates[k]}")
                done.add(k)
            continue
        new.append(ln)
    new += [f"{k}={v}" for k, v in updates.items() if k not in done]
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write("\n".join(new) + "\n")
    os.chmod(path, 0o600)


# ------------------------------------------------------------------ host.yaml
def read_host(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return data if isinstance(data, dict) else {}


def write_host(path: Path, data: dict[str, Any]) -> None:
    head = "# This server's own settings (not secret). Written by app.tools.configure_host.\n"
    path.write_text(head + yaml.safe_dump(data, sort_keys=False), encoding="utf-8")


def _section(data: dict[str, Any], name: str) -> dict[str, Any]:
    sec = data.get(name)
    if not isinstance(sec, dict):
        sec = {}
        data[name] = sec
    return sec


# ------------------------------------------------------------------ prompts
Ask = Callable[[str], str]


def _ask_value(
    label: str,
    current: str | None,
    ask: Ask,
    check: Callable[[str], bool] | None = None,
    hint: str = "",
    default: str | None = None,
    optional: bool = False,
) -> str | None:
    """Ask until valid. Enter keeps `current` (or takes `default`); returns None to skip."""
    keep = " (Enter keeps the current one)" if current else ""
    if not current and default:
        keep = f" (Enter for {default})"
    if not current and optional:
        keep = " (Enter to skip)"
    while True:
        v = ask(f"{label}{keep}: ").strip()
        if not v:
            if current:
                return current
            if default:
                return default
            if optional:
                return None
            print("  needed; please type it.")
            continue
        if check is None or check(v):
            return v
        print(f"  that doesn't look right{': ' + hint if hint else ''}. Try again.")


def _is_ipv4(v: str) -> bool:
    try:
        ipaddress.IPv4Address(v)
        return True
    except ValueError:
        return False


def interactive(
    env_path: Path = ENV,
    host_path: Path = HOST,
    ask_visible: Ask = input,
    ask_hidden: Ask = getpass.getpass,
) -> None:
    env = read_env(env_path)
    print("Typing in the 'secret' and 'token' fields is hidden. That is normal.\n")
    app_id = _ask_value(
        "Fyers App ID (looks like ABCD1234-100)",
        env.get("ALGO_FYERS_APP_ID"),
        ask_visible,
        lambda v: bool(APP_ID_RE.match(v)),
        "letters/digits, a dash, then 3 digits",
    )
    secret = _ask_value(
        "Fyers App Secret",
        env.get("ALGO_FYERS_APP_SECRET"),
        ask_hidden,
        lambda v: len(v) >= 6 and " " not in v,
        "no spaces",
    )
    redirect = _ask_value(
        "Fyers Redirect URL (exactly as in your Fyers app)",
        env.get("ALGO_FYERS_REDIRECT_URI"),
        ask_visible,
        lambda v: v.startswith("https://") and " " not in v,
        "starts with https://",
        default=FYERS_DEFAULT_REDIRECT,
    )
    tg = _ask_value(
        "Telegram bot token from @BotFather",
        env.get("ALGO_TELEGRAM_BOT_TOKEN"),
        ask_hidden,
        lambda v: bool(TG_TOKEN_RE.match(v)),
        "numbers, a colon, then a long code",
        optional=True,
    )
    updates = {
        "ALGO_FYERS_APP_ID": app_id or "",
        "ALGO_FYERS_APP_SECRET": secret or "",
        "ALGO_FYERS_REDIRECT_URI": redirect or "",
    }
    if tg:
        updates["ALGO_TELEGRAM_BOT_TOKEN"] = tg
    write_env(env_path, updates)

    host = read_host(host_path)
    inst = _section(host, "instance")
    for k, v in SERVER_INSTANCE.items():
        inst.setdefault(k, v)
    ip = _ask_value(
        "This server's static IP (from Lightsail, e.g. 13.127.x.x)",
        inst.get("registered_static_ip"),
        ask_visible,
        _is_ipv4,
        "four numbers with dots",
        optional=True,
    )
    inst["registered_static_ip"] = ip
    _section(host, "telegram")["enabled"] = bool(tg or env.get("ALGO_TELEGRAM_BOT_TOKEN"))
    write_host(host_path, host)
    print("\nSaved: .env (owner-only) and config/host.yaml.")
    check(env_path, host_path)


def flattrade(
    env_path: Path = ENV,
    ask_visible: Ask = input,
    ask_hidden: Ask = getpass.getpass,
) -> None:
    """Only the Flattrade API values (from wall.flattrade.in -> Pi -> your API key)."""
    env = read_env(env_path)
    print("Flattrade API (wall.flattrade.in). Key and secret input is hidden. That is normal.\n")
    user = _ask_value(
        "Flattrade user id (client code)",
        env.get("ALGO_FLATTRADE_USER_ID"),
        ask_visible,
        lambda v: v.isalnum() and 4 <= len(v) <= 16,
        "letters and digits only",
    )
    key = _ask_value(
        "Flattrade API key",
        env.get("ALGO_FLATTRADE_API_KEY"),
        ask_hidden,
        lambda v: len(v) >= 8 and " " not in v,
        "no spaces, at least 8 characters",
    )
    secret = _ask_value(
        "Flattrade API secret",
        env.get("ALGO_FLATTRADE_API_SECRET"),
        ask_hidden,
        lambda v: len(v) >= 8 and " " not in v,
        "no spaces, at least 8 characters",
    )
    write_env(
        env_path,
        {
            "ALGO_FLATTRADE_USER_ID": (user or "").upper(),
            "ALGO_FLATTRADE_API_KEY": key or "",
            "ALGO_FLATTRADE_API_SECRET": secret or "",
        },
    )
    print("\nSaved to .env (owner-only). Next: sudo algo-tool autologin setup flattrade")


def set_tailscale_ip(ip: str, host_path: Path = HOST) -> None:
    addr = ipaddress.IPv4Address(ip)
    if addr not in ipaddress.IPv4Network("100.64.0.0/10"):
        raise SystemExit(f"{ip} is not a Tailscale address (100.64.0.0/10)")
    host = read_host(host_path)
    _section(host, "dashboard")["extra_bind_hosts"] = [str(addr)]
    write_host(host_path, host)
    print(f"Dashboard will also listen on {addr} (Tailscale).")


def set_chat_id(chat: str, host_path: Path = HOST) -> None:
    if not re.fullmatch(r"-?\d{3,20}", chat):
        raise SystemExit("A chat id is a number, like 123456789.")
    host = read_host(host_path)
    tg = _section(host, "telegram")
    tg["enabled"] = True
    tg["owner_chat_id"] = int(chat)
    write_host(host_path, host)
    print("Telegram chat id saved.")


def needs_chat_id(env_path: Path = ENV, host_path: Path = HOST) -> bool:
    tg = read_host(host_path).get("telegram") or {}
    has_token = bool(read_env(env_path).get("ALGO_TELEGRAM_BOT_TOKEN"))
    return has_token and bool(tg.get("enabled")) and not tg.get("owner_chat_id")


def check(env_path: Path = ENV, host_path: Path = HOST) -> list[str]:
    """What is still missing for paper trading on this host (names only)."""
    env = read_env(env_path)
    host = read_host(host_path)
    tg = host.get("telegram") or {}
    dash = host.get("dashboard") or {}
    rows = [
        ("Fyers App ID", bool(env.get("ALGO_FYERS_APP_ID"))),
        ("Fyers App Secret", bool(env.get("ALGO_FYERS_APP_SECRET"))),
        ("Fyers Redirect URL", bool(env.get("ALGO_FYERS_REDIRECT_URI"))),
        ("Dashboard password", bool(env.get("ALGO_DASHBOARD_PASSWORD_HASH"))),
        ("Telegram bot token", bool(env.get("ALGO_TELEGRAM_BOT_TOKEN"))),
        (
            "Flattrade API key and secret",
            bool(env.get("ALGO_FLATTRADE_API_KEY") and env.get("ALGO_FLATTRADE_API_SECRET")),
        ),
        ("Telegram chat id", bool(tg.get("owner_chat_id"))),
        ("Dashboard on Tailscale", bool(dash.get("extra_bind_hosts"))),
    ]
    missing = [name for name, ok in rows if not ok]
    for name, ok in rows:
        print(f"  [{'x' if ok else ' '}] {name}")
    return missing


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--tailscale-ip")
    ap.add_argument("--telegram-chat-id")
    ap.add_argument("--needs-chat-id", action="store_true")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--flattrade", action="store_true", help="only the Flattrade API values")
    a = ap.parse_args(argv)
    if a.flattrade:
        flattrade()
        return 0
    if a.needs_chat_id:
        return 0 if needs_chat_id() else 1
    if a.check:
        check()
        return 0
    if a.tailscale_ip:
        set_tailscale_ip(a.tailscale_ip)
    if a.telegram_chat_id:
        set_chat_id(a.telegram_chat_id)
    if not (a.tailscale_ip or a.telegram_chat_id):
        interactive()
    return 0


if __name__ == "__main__":
    sys.exit(main())
