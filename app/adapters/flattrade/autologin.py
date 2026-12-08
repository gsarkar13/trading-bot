"""Flattrade daily login without a browser (D84): user id + password + TOTP -> request
code, then the official token exchange (`auth.exchange`, from the registered static IP).

These are the exact requests Flattrade's own login page (auth.flattrade.in) sends, read
from its script (2026-12-05):
  1. POST {API}/auth/session                  -> body text = session id (sid)
  2. POST {API}/ftauth  {UserName, Password: sha256 hex of the password, PAN_DOB: TOTP,
        APIKey, Sid, App/ClientID/Key/Rd: "", Override: "", Source: "AUTHPAGE"}
        -> {"emsg": "", "RedirectURL": "<registered url>?code=..."}
     emsg "DUPLICATE" (a session is already open) -> the page sends it again with
     Override "Y"; any other emsg is a refusal.
Lockout safety: a refusal is never retried (the caller stops for the day); a TOTP that
was about to expire is not sent. Nothing secret is logged or raised.
"""

from __future__ import annotations

import hashlib
import time
from collections.abc import Callable
from typing import Any

import httpx2 as httpx

from app.adapters.fyers.autologin import AutoLoginError, LoginRefused
from app.core.net import ipv4_transport
from app.core.totp import seconds_left, totp

API = "https://authapi.flattrade.in"
HEADERS = {
    "Accept": "application/json",
    "Content-Type": "application/json",
    "Origin": "https://auth.flattrade.in",
    "Referer": "https://auth.flattrade.in/",
}

__all__ = ["AutoLoginError", "LoginRefused", "login_request_code", "request_code_of"]


def request_code_of(redirect: str) -> str:
    from app.adapters.flattrade.auth import FlattradeLoginError, parse_redirect

    try:
        return parse_redirect(redirect)
    except FlattradeLoginError:
        raise LoginRefused("no request code in Flattrade's redirect") from None


def login_request_code(
    user_id: str,
    password: str,
    totp_secret: str,
    api_key: str,
    client: httpx.Client | None = None,
    sleep: Callable[[float], None] = time.sleep,
    now: Callable[[], float] = time.time,
) -> str:
    c = client or httpx.Client(timeout=20, headers=HEADERS, transport=ipv4_transport())  # D98
    try:
        r = c.post(f"{API}/auth/session", headers=HEADERS)
    except httpx.HTTPError as e:
        raise AutoLoginError(f"network: {type(e).__name__}") from None
    sid = r.text.strip().strip('"')
    if r.status_code != 200 or not sid or len(sid) < 16:
        raise AutoLoginError(f"auth/session: HTTP {r.status_code}")
    if seconds_left(now()) < 5:
        sleep(seconds_left(now()) + 1)
    body: dict[str, Any] = {
        "UserName": user_id.upper(),
        "Password": hashlib.sha256(password.encode()).hexdigest(),
        "PAN_DOB": totp(totp_secret, now()),
        "App": "",
        "ClientID": "",
        "Key": "",
        "APIKey": api_key,
        "Sid": sid,
        "Override": "",
        "Source": "AUTHPAGE",
        "Rd": "",
    }
    for override in ("", "Y"):
        body["Override"] = override
        try:
            r = c.post(f"{API}/ftauth", json=body, headers=HEADERS)
            d = r.json()
        except httpx.HTTPError as e:
            raise AutoLoginError(f"network: {type(e).__name__}") from None
        except ValueError:
            raise AutoLoginError(f"ftauth: HTTP {r.status_code}") from None
        emsg = str(d.get("emsg") or "")
        if emsg == "DUPLICATE" and override == "":
            continue  # a session is already open: take it over, as the page does
        if emsg or not d.get("RedirectURL"):
            raise LoginRefused(f"ftauth: {emsg[:120] or 'no redirect'}")
        return request_code_of(str(d["RedirectURL"]))
    raise LoginRefused("ftauth: duplicate session could not be taken over")
