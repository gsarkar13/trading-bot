"""Daily broker logins without manual input (D84, the trader's request).

    sudo algo-tool autologin setup fyers       # once: Fyers user id, PIN
    sudo algo-tool autologin setup flattrade   # once: Flattrade user id, password, TOTP key
    sudo algo-tool autologin status            # what is stored (never the values)
    sudo algo-tool autologin run [--force]     # the 07:00 timer (retries to 08:35)
    sudo algo-tool autologin forget fyers|flattrade

Fyers: the official 15-day refresh token (saved by every link login) + the PIN gives a
new token each day without a browser, so the link login is needed once every 15 days.
Flattrade: user id + password + TOTP, the same requests as its login page.
The credentials are typed on the server (hidden input) and stored ENCRYPTED in the vault;
they are never shown, logged, sent to Telegram or AI. The timer (algo-autologin.timer,
07:00 IST on weekdays, retried until 08:35) logs in on trading days and tells you on
Telegram how it went.

Lockout safety: if a broker REFUSES (wrong PIN/password, blocked account), automatic
logins for that broker stop for the day (a marker file in data/autologin/) and you get the
manual link instead; fix the stored value with `setup`, then `run --force`. Network
problems are retried by the next run.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import getpass
import json
import logging
import sys
from pathlib import Path
from typing import Any

from app.core.timeutil import IST
from app.core.totp import valid_secret

log = logging.getLogger("autologin")
STATE = Path("data") / "autologin"
KEYS = {"fyers": "fyers_autologin", "flattrade": "flattrade_autologin"}
# Fyers cannot be logged in automatically any more (D86): its web login sits behind a
# Cloudflare Turnstile check and its refresh-token API answered (2026-12-07) "code -16
# Refresh token API is currently disabled to comply with SEBI regulations". The daily
# Fyers login is the trader's own, through the Telegram login link.
MANUAL_ONLY = {
    "fyers": "Fyers needs your own login each trading day (SEBI): use the Telegram login link"
}
FIELDS = {
    "fyers": (("user_id", "Fyers user id (e.g. XA12345)"), ("pin", "Fyers 4-digit PIN")),
    "flattrade": (("user_id", "Flattrade user id"), ("password", "Flattrade password")),
}


def refused_marker(provider: str, day: dt.date) -> Path:
    return STATE / f"refused-{provider}-{day.isoformat()}"


def _ask(prompt: str, hidden: bool = True) -> str:
    return (getpass.getpass(prompt + ": ") if hidden else input(prompt + ": ")).strip()


def setup(provider: str, vault: Any) -> int:
    if provider in MANUAL_ONLY:
        print(f"{MANUAL_ONLY[provider]}. Nothing to store; to remove what was stored before:")
        print(f"  sudo algo-tool autologin forget {provider}")
        return 1
    print("Stored ENCRYPTED in the vault on this server only. Type them here, never in chat.")
    vals: dict[str, str] = {}
    for key, label in FIELDS[provider]:
        v = _ask(label, hidden=key != "user_id")
        if not v:
            print("empty: nothing saved")
            return 1
        vals[key] = v
    if provider == "flattrade":  # Fyers logs in with the refresh token + PIN instead
        sec = _ask("TOTP key (the long key shown when you set up an authenticator app)")
        if not valid_secret(sec):
            print("That is not a TOTP key (a 6-digit code will not work): nothing saved")
            return 1
        vals["totp_secret"] = "".join(sec.split()).upper()
    vault.put(KEYS[provider], json.dumps(vals))
    print(f"Saved. Test it now:  sudo algo-tool autologin run --force --only {provider}")
    return 0


def status(vault: Any) -> dict[str, bool]:
    return {p: bool(vault.get(k)) for p, k in KEYS.items()}


def fyers_login(cfg: Any, sec: Any, vault: Any, creds: dict[str, str]) -> dt.datetime:
    """Today's access token from the 15-day refresh token + PIN (official, no browser)."""
    from app.adapters.fyers.autologin import NeedsLinkLogin, refresh_access_token
    from app.tools.login import REFRESH_KEY, store_access_token

    assert sec.fyers_app_id and sec.fyers_app_secret
    raw = vault.get(REFRESH_KEY)
    if not raw:
        raise NeedsLinkLogin("no refresh token yet")
    r = json.loads(raw)
    now = dt.datetime.now(dt.UTC)
    if now >= dt.datetime.fromisoformat(r["expires_at"]):
        raise NeedsLinkLogin("the 15-day refresh token has expired")
    app_id = sec.fyers_app_id.get_secret_value()
    fresh = refresh_access_token(
        app_id, sec.fyers_app_secret.get_secret_value(), r["refresh_token"], creds["pin"]
    )
    return store_access_token(cfg, vault, fresh, app_id, now)


def refresh_days_left(vault: Any, now: dt.datetime) -> int | None:
    from app.tools.login import REFRESH_KEY

    raw = vault.get(REFRESH_KEY)
    if not raw:
        return None
    exp = dt.datetime.fromisoformat(json.loads(raw)["expires_at"])
    return max(0, (exp - now).days)


def flattrade_login(sec: Any, vault: Any, creds: dict[str, str]) -> dt.datetime:
    from app.adapters.flattrade.autologin import login_request_code
    from app.tools.login_flattrade import finish

    assert sec.flattrade_api_key
    code = login_request_code(
        creds["user_id"],
        creds["password"],
        creds["totp_secret"],
        sec.flattrade_api_key.get_secret_value(),
    )
    return finish(code, sec, vault)


def logged_in_today(provider: str, vault: Any, now: dt.datetime) -> bool:
    """A token obtained after today's 05:00-06:00 IST reset that has not expired yet."""
    if provider != "flattrade":
        return False
    from app.adapters.flattrade.auth import VAULT_KEY, FlattradeToken

    raw = vault.get(VAULT_KEY)
    if not raw:
        return False
    try:
        t = FlattradeToken.from_json(raw)
    except Exception:
        return False
    reset = dt.datetime.combine(now.astimezone(IST).date(), dt.time(6, 0), IST)
    return t.obtained_at >= reset and t.expires_at > now


def run(
    cfg: Any, sec: Any, vault: Any, now: dt.datetime, force: bool, only: str | None
) -> list[str]:
    """Log in to every broker whose credentials are stored. Returns Telegram lines."""
    from app.adapters.fyers.autologin import AutoLoginError, LoginRefused, NeedsLinkLogin

    today = now.astimezone(IST).date()
    out: list[str] = []
    for provider, key in KEYS.items():
        if only and provider != only:
            continue
        if provider in MANUAL_ONLY:
            if only == provider:
                out.append(f"👉 {provider}: {MANUAL_ONLY[provider]}")
            continue
        raw = vault.get(key)
        if not raw:
            continue
        if not force and logged_in_today(provider, vault, now):
            continue  # an earlier run today already did it (the timer retries, D101)
        mark = refused_marker(provider, today)
        if mark.exists() and not force:
            out.append(f"⏸ {provider}: automatic login stopped today after a refusal")
            continue
        try:
            creds = json.loads(raw)
            if provider == "fyers":
                exp = fyers_login(cfg, sec, vault, creds)
            else:
                exp = flattrade_login(sec, vault, creds)
            mark.unlink(missing_ok=True)
            line = (
                f"✅ {provider}: logged in automatically, valid until "
                f"{exp.astimezone(IST):%a %H:%M} IST"
            )
            left = refresh_days_left(vault, now) if provider == "fyers" else None
            if left is not None and left <= 2:
                line += (
                    f". The 15-day Fyers refresh token ends in {left} day(s): do the "
                    "link login once (Telegram /login) to renew it."
                )
            out.append(line)
        except NeedsLinkLogin as e:
            out.append(
                f"🔗 {provider}: {e}. Do the link login once (the Telegram login link); "
                "after that the server logs in by itself for 15 days."
            )
        except LoginRefused as e:
            STATE.mkdir(parents=True, exist_ok=True)
            mark.write_text(str(e))
            out.append(
                f"⛔ {provider}: login REFUSED ({e}). Automatic logins for {provider} stop "
                "today (protects against an account lock). Log in with the link as before; "
                f"fix the stored value with: sudo algo-tool autologin setup {provider}"
            )
        except (AutoLoginError, Exception) as e:
            out.append(
                f"⚠️ {provider}: automatic login failed ({type(e).__name__}: {str(e)[:100]}); "
                "log in with the link as before"
            )
    return out


def main(argv: list[str] | None = None) -> int:
    from app.adapters.fyers.session import open_vault
    from app.config.loader import REPO_ROOT, load_config
    from app.config.secrets import Secrets
    from app.core.logsetup import setup_logging
    from app.services.recorder import is_trading_day

    setup_logging(None)  # redacted; HTTP libraries quiet (the bot token is in Telegram URLs)
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("setup")
    s.add_argument("provider", choices=sorted(KEYS))
    f = sub.add_parser("forget")
    f.add_argument("provider", choices=sorted(KEYS))
    sub.add_parser("status")
    r = sub.add_parser("run")
    r.add_argument("--force", action="store_true", help="also on holidays / after a refusal")
    r.add_argument("--only", choices=sorted(KEYS))
    a = ap.parse_args(argv)
    cfg, sec = load_config(), Secrets()
    vault = open_vault(sec)
    if a.cmd == "setup":
        return setup(a.provider, vault)
    if a.cmd == "forget":
        vault.put(KEYS[a.provider], None)
        print(f"Forgotten: {a.provider} credentials removed from the vault.")
        return 0
    if a.cmd == "status":
        for p, ok in status(vault).items():
            if p in MANUAL_ONLY:
                print(f"{p:10} manual: {MANUAL_ONLY[p]}" + (" (old values stored)" if ok else ""))
            else:
                print(f"{p:10} {'stored' if ok else 'not stored'}")
        return 0
    now = dt.datetime.now(dt.UTC)
    if (
        not a.force
        and not is_trading_day(now.astimezone(IST).date(), REPO_ROOT / "config" / "calendar")[0]
    ):
        log.info("not a trading day: no login")
        return 0
    lines = run(cfg, sec, vault, now, a.force, a.only)
    for line in lines:
        print(line)
    chat = cfg.telegram.owner_chat_id
    if lines and cfg.telegram.enabled and sec.telegram_bot_token is not None and chat is not None:
        from app.tools.boot_alert import _send

        asyncio.run(_send(sec.telegram_bot_token.get_secret_value(), chat, "\n".join(lines)))
    return 0 if all(line.startswith("✅") for line in lines) else 3


if __name__ == "__main__":
    sys.exit(main())
