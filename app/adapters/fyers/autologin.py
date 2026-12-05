"""Fyers daily login without a browser (D84): user id + TOTP + PIN -> auth code.

The same steps the Fyers web login performs, as used by many API users (not in Fyers'
public API docs, so they may change; the trader's link login stays as the fallback):
  1. POST {VAGATOR}/send_login_otp_v2   {fy_id: base64(user id), app_id: "2"} -> request_key
  2. POST {VAGATOR}/verify_otp          {request_key, otp: TOTP}               -> request_key
  3. POST {VAGATOR}/verify_pin_v2       {request_key, identity_type: "pin",
                                         identifier: base64(PIN)}           -> data.access_token
  4. POST {API}/token (Bearer step-3 token) {fyers_id, app_id (without "-100"),
        redirect_uri, appType ("100"), response_type: "code", create_cookie: true, ...}
        -> "Url" = the redirect address carrying auth_code
The auth code is then exchanged exactly as in the link login (`app.tools.login`).

Lockout safety: Fyers locks an account after a few wrong PINs. A refused TOTP is retried
once in the next 30-second window; ANY other refusal raises `LoginRefused`, and the
caller stops automatic logins for the day. Nothing secret is ever logged or raised.
"""

from __future__ import annotations

import base64
import secrets
import time
from collections.abc import Callable
from typing import Any

import httpx2 as httpx

from app.core.totp import seconds_left, totp

VAGATOR = "https://api-t2.fyers.in/vagator/v2"
API = "https://api-t1.fyers.in/api/v3"


class AutoLoginError(Exception):
    """Network or unexpected reply: safe to try again later."""


class LoginRefused(AutoLoginError):
    """Fyers said no (wrong PIN / user / blocked): do NOT retry today."""


def _b64(s: str) -> str:
    return base64.b64encode(s.encode()).decode()


def _post(c: httpx.Client, url: str, body: dict[str, Any], **kw: Any) -> tuple[int, dict[str, Any]]:
    try:
        r = c.post(url, json=body, **kw)
    except httpx.HTTPError as e:
        raise AutoLoginError(f"network: {type(e).__name__}") from None
    try:
        d = r.json()
    except ValueError:
        raise AutoLoginError(f"{url.rsplit('/', 1)[-1]}: HTTP {r.status_code}") from None
    return r.status_code, d if isinstance(d, dict) else {}


def _msg(d: dict[str, Any]) -> str:
    return str(d.get("message") or d.get("emsg") or d.get("code") or "refused")[:120]


def split_app_id(full: str) -> tuple[str, str]:
    """'ABCD1234-100' -> ('ABCD1234', '100')."""
    base, _, typ = full.partition("-")
    return base, typ or "100"


def login_redirect(
    user_id: str,
    pin: str,
    totp_secret: str,
    app_id_full: str,
    redirect_uri: str,
    client: httpx.Client | None = None,
    sleep: Callable[[float], None] = time.sleep,
    now: Callable[[], float] = time.time,
) -> str:
    """Return the redirect address that carries today's auth code."""
    c = client or httpx.Client(timeout=20)
    st, d = _post(c, f"{VAGATOR}/send_login_otp_v2", {"fy_id": _b64(user_id), "app_id": "2"})
    if st != 200 or not d.get("request_key"):
        raise LoginRefused(f"send_login_otp: {_msg(d)}")
    key = str(d["request_key"])
    for attempt in range(2):
        if seconds_left(now()) < 5:  # don't send a code about to expire
            sleep(seconds_left(now()) + 1)
        st, d = _post(
            c, f"{VAGATOR}/verify_otp", {"request_key": key, "otp": totp(totp_secret, now())}
        )
        if st == 200 and d.get("request_key"):
            key = str(d["request_key"])
            break
        if attempt == 0:  # clock edge: one retry in the next window
            sleep(seconds_left(now()) + 1)
            continue
        raise LoginRefused(f"verify_otp: {_msg(d)}")
    st, d = _post(
        c,
        f"{VAGATOR}/verify_pin_v2",
        {"request_key": key, "identity_type": "pin", "identifier": _b64(pin)},
    )
    tok = (d.get("data") or {}).get("access_token") if isinstance(d.get("data"), dict) else None
    if st != 200 or not tok:
        raise LoginRefused(f"verify_pin: {_msg(d)}")  # never retried: PIN lockout
    app_id, app_type = split_app_id(app_id_full)
    st, d = _post(
        c,
        f"{API}/token",
        {
            "fyers_id": user_id,
            "app_id": app_id,
            "redirect_uri": redirect_uri,
            "appType": app_type,
            "code_challenge": "",
            "state": secrets.token_urlsafe(8),
            "scope": "",
            "nonce": "",
            "response_type": "code",
            "create_cookie": True,
        },
        headers={"Authorization": f"Bearer {tok}"},
    )
    url = d.get("Url") or (d.get("data") or {}).get("Url") if isinstance(d, dict) else None
    if not url or "auth_code=" not in str(url):
        raise LoginRefused(f"token: HTTP {st} {_msg(d)}")
    return str(url)
