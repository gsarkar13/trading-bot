"""Daily login (docs "Login Flow").

1. Open https://auth.flattrade.in/?app_key=<API key>, log in (UCC, password, PAN/DOB).
2. Flattrade redirects to the registered URL with `?request_code=...` (valid a few minutes).
3. POST https://authapi.flattrade.in/trade/apitoken with api_key, request_code and
   api_secret = SHA-256(api_key + request_code + api_secret).
   **The token is returned only if the request comes from the API key's registered static
   IP**, so this step runs on the execution server.
4. Tokens are cleared between 05:00 and 06:00 IST; Flattrade advises a new login after 06:00.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
from dataclasses import dataclass
from urllib.parse import parse_qs, urlparse

import httpx2 as httpx

from app.adapters.base import AdapterError, AuthExpiredError
from app.core.net import ipv4_transport
from app.core.timeutil import IST

AUTH_URL = "https://auth.flattrade.in/?app_key={key}"
TOKEN_URL = "https://authapi.flattrade.in/trade/apitoken"  # noqa: S105 - a URL
VAULT_KEY = "flattrade_exec_token"


class FlattradeLoginError(AdapterError):
    pass


def login_url(api_key: str) -> str:
    return AUTH_URL.format(key=api_key)


def security_hash(api_key: str, request_code: str, api_secret: str) -> str:
    """Flattrade's token document: SHA-256 of the three values concatenated."""
    return hashlib.sha256((api_key + request_code + api_secret).encode()).hexdigest()


def parse_redirect(text: str) -> str:
    """The request code from a pasted redirect address (or a bare code)."""
    t = text.strip()
    if "request_code=" not in t and "code=" in t:
        # Flattrade's own token sample reads the code from ?code=...; a short value such
        # as code=200 is an HTTP-style status, not a request code
        code = parse_qs(urlparse(t).query).get("code", [""])[0]
        if len(code) >= 16 and all(ch.isalnum() or ch in ".-_" for ch in code):
            return code
        raise FlattradeLoginError("no request code in the pasted address")
    if "request_code=" not in t:
        # a bare code: letters, digits, dots, dashes only (never an address)
        if len(t) >= 16 and all(ch.isalnum() or ch in ".-_" for ch in t):
            return t
        raise FlattradeLoginError("no request_code in the pasted address")
    code = parse_qs(urlparse(t).query).get("request_code", [""])[0]
    if not code:
        raise FlattradeLoginError("empty request_code")
    return code


def exchange(
    api_key: str, request_code: str, api_secret: str, client: httpx.Client | None = None
) -> tuple[str, str]:
    """Returns (token, client id). Never logs the request or response bodies."""
    body = {
        "api_key": api_key,
        "request_code": request_code,
        "api_secret": security_hash(api_key, request_code, api_secret),
    }
    c = client or httpx.Client(timeout=15, transport=ipv4_transport())  # D98: IPv4 only
    try:
        r = c.post(
            TOKEN_URL, content=json.dumps(body), headers={"Content-Type": "application/json"}
        )
    except httpx.HTTPError as e:
        raise FlattradeLoginError(f"token request failed: {type(e).__name__}") from None
    try:
        d = r.json()
    except ValueError:
        raise FlattradeLoginError(f"token request: HTTP {r.status_code}") from None
    # Flattrade's docs show "status", its own Python client reads "stat" (D99): accept a
    # token whichever key carries the result, unless one of them says it failed
    state = str(d.get("stat") or d.get("status") or "")
    if not d.get("token") or state.lower() == "not_ok":
        # e.g. not from the registered static IP, expired request code
        msg = str(d.get("emsg") or "")[:120]
        if not msg:
            # Flattrade gave no reason (seen when the API secret does not belong to the API
            # key): say what came back, and the lengths of what was sent (never the values)
            state = d.get("status") or d.get("stat") or "-"
            msg = (
                f"no token (HTTP {r.status_code}, status {str(state)[:20]}, fields "
                f"{','.join(sorted(map(str, d))[:8])}; API key {len(api_key)} chars, API "
                f"secret {len(api_secret)} chars"
                f"{', with spaces' if ' ' in api_secret + api_key else ''}"
                "; re-enter both with: sudo algo-tool configure_host --flattrade)"
            )
        if "INVALID_IP" in msg.upper():
            msg += (
                f" (this server reaches Flattrade from {public_ipv4(c)}; the API key's "
                "Primary IP at wall.flattrade.in > Pi must be exactly that, and the key Active)"
            )
        raise FlattradeLoginError(f"login refused: {msg}")
    return str(d["token"]), str(d.get("client") or "")


def public_ipv4(c: httpx.Client) -> str:
    """The IPv4 address the internet sees for this server (for an INVALID_IP hint)."""
    try:
        return c.get("https://checkip.amazonaws.com", timeout=5).text.strip()[:45] or "?"
    except Exception:
        return "an address that could not be checked"


def token_expiry(obtained_at: dt.datetime) -> dt.datetime:
    """Next 05:00 IST after the login (Flattrade clears tokens 05:00-06:00)."""
    local = obtained_at.astimezone(IST)
    nxt = dt.datetime.combine(local.date(), dt.time(5, 0), IST)
    if local >= nxt:
        nxt += dt.timedelta(days=1)
    return nxt.astimezone(dt.UTC)


@dataclass(frozen=True)
class FlattradeToken:
    token: str
    client_id: str
    obtained_at: dt.datetime
    expires_at: dt.datetime

    def to_json(self) -> str:
        return json.dumps(
            {
                "token": self.token,
                "client_id": self.client_id,
                "obtained_at": self.obtained_at.isoformat(),
                "expires_at": self.expires_at.isoformat(),
            }
        )

    @classmethod
    def from_json(cls, s: str) -> FlattradeToken:
        d = json.loads(s)
        return cls(
            d["token"],
            d["client_id"],
            dt.datetime.fromisoformat(d["obtained_at"]),
            dt.datetime.fromisoformat(d["expires_at"]),
        )

    def require_valid(self, now: dt.datetime) -> FlattradeToken:
        if now >= self.expires_at:
            raise AuthExpiredError("Flattrade token expired: log in again (after 06:00 IST)")
        return self
