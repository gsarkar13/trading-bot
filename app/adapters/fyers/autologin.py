"""Fyers daily login without a browser (D84, revised 2026-12-06): the OFFICIAL refresh
token.

Every link login returns, besides the day's access token, a refresh token valid for 15
days (Fyers support). With it and the account PIN, Fyers issues a new access token
without any browser:

    POST https://api-t1.fyers.in/api/v3/validate-refresh-token
    {grant_type: "refresh_token", appIdHash: sha256("<app id>:<app secret>"),
     refresh_token, pin}  ->  {s: "ok", access_token}

So the trader logs in with the link once every 15 days and the server does the other
days. (The older user-id + TOTP + PIN web steps stopped working when Fyers moved its web
login to `send_login_otp_v3` behind a Cloudflare Turnstile check; that anti-bot check is
not worked around.)

Lockout safety: a refusal (wrong PIN, revoked token) raises `LoginRefused` and the caller
stops for the day; network trouble raises `AutoLoginError` (tried again next run).
"""

from __future__ import annotations

from typing import Any

import httpx2 as httpx

from app.adapters.fyers.auth import app_id_hash

REFRESH_URL = "https://api-t1.fyers.in/api/v3/validate-refresh-token"


class AutoLoginError(Exception):
    """Network or unexpected reply: safe to try again later."""


class LoginRefused(AutoLoginError):
    """The broker said no (wrong PIN / password, blocked): do NOT retry today."""


class NeedsLinkLogin(AutoLoginError):
    """No usable refresh token: one link login is needed (then 15 days automatic)."""


def refresh_access_token(
    app_id: str,
    app_secret: str,
    refresh_token: str,
    pin: str,
    client: httpx.Client | None = None,
) -> str:
    body = {
        "grant_type": "refresh_token",
        "appIdHash": app_id_hash(app_id, app_secret),
        "refresh_token": refresh_token,
        "pin": pin,
    }
    c = client or httpx.Client(timeout=20)
    try:
        r = c.post(REFRESH_URL, json=body)
    except httpx.HTTPError as e:
        raise AutoLoginError(f"network: {type(e).__name__}") from None
    if r.status_code >= 500:
        raise AutoLoginError(f"validate-refresh-token: HTTP {r.status_code}")
    try:
        d: dict[str, Any] = r.json()
    except ValueError:
        raise AutoLoginError(f"validate-refresh-token: HTTP {r.status_code}") from None
    if d.get("s") == "ok" and d.get("access_token"):
        return str(d["access_token"])
    msg = str(d.get("message") or "refused")[:120]
    raise LoginRefused(f"validate-refresh-token: code {d.get('code')} {msg}")
