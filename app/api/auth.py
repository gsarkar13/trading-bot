"""Dashboard login (section 15 "Access").

* Password stored only as a scrypt hash (`ALGO_DASHBOARD_PASSWORD_HASH`), set with
  `python -m app.tools.set_password`.
* Sessions are signed tokens (time of login + random + HMAC). With `key_path` set, the
  engine and the always-on service share one key, so one login works on both and the
  always-on service can pass the browser's session through to the engine (D120).
  Logout is remembered per process; a new key (delete the file) logs everyone out.
* Real-money actions need a *fresh* login (`REAUTH_S`), per the v1 rule.
* The watchdog / Telegram process authenticates with a random token written to a file
  readable only by this user, and only from 127.0.0.1.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import os
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path

SESSION_S = 12 * 3600
REAUTH_S = 300
N, R, P = 2**14, 8, 1


def hash_password(pw: str, salt: bytes | None = None) -> str:
    salt = salt or os.urandom(16)
    h = hashlib.scrypt(pw.encode(), salt=salt, n=N, r=R, p=P, dklen=32)
    return f"scrypt${salt.hex()}${h.hex()}"


def check_password(pw: str, stored: str) -> bool:
    try:
        algo, salt_hex, h_hex = stored.split("$")
    except ValueError:
        return False
    if algo != "scrypt":
        return False
    h = hashlib.scrypt(pw.encode(), salt=bytes.fromhex(salt_hex), n=N, r=R, p=P, dklen=32)
    return hmac.compare_digest(h.hex(), h_hex)


@dataclass
class Session:
    created: float
    login_at: float


def load_key(path: Path | None) -> bytes:
    """The shared session key (32 random bytes, readable only by this user)."""
    if path is None:
        return secrets.token_bytes(32)
    try:
        k = path.read_bytes()
        if len(k) >= 32:
            return k
    except OSError:
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    k = secrets.token_bytes(32)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(k)
    with contextlib.suppress(OSError):
        os.chmod(tmp, 0o600)
    tmp.replace(path)
    return k


@dataclass
class Auth:
    password_hash: str | None
    token_path: Path | None = None
    key_path: Path | None = None
    sessions: dict[str, Session] = field(default_factory=dict)  # kept for compatibility
    failures: list[float] = field(default_factory=list)
    local_token: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    revoked: set[str] = field(default_factory=set)
    clock: object = time.time

    def __post_init__(self) -> None:
        self.key = load_key(self.key_path)
        if self.token_path is not None:
            self.token_path.parent.mkdir(parents=True, exist_ok=True)
            self.token_path.write_text(self.local_token, encoding="utf-8")
            with contextlib.suppress(OSError):  # Windows: the file is in the user's folder
                os.chmod(self.token_path, 0o600)

    def _now(self) -> float:
        return float(self.clock())  # type: ignore[operator]

    @property
    def required(self) -> bool:
        return self.password_hash is not None

    def _sign(self, body: str) -> str:
        return hmac.new(self.key, body.encode(), hashlib.sha256).hexdigest()[:40]

    def _login_time(self, sid: str | None) -> float | None:
        """When the token's password login happened, if the token is genuine."""
        if not sid or sid in self.revoked:
            return None
        try:
            t, nonce, mac = sid.split(".")
            at = float(int(t))
        except ValueError:
            return None
        if not hmac.compare_digest(mac, self._sign(f"{t}.{nonce}")):
            return None
        return at

    def login(self, pw: str) -> str | None:
        now = time.monotonic()
        self.failures = [t for t in self.failures if now - t < 300]
        if len(self.failures) >= 5:
            return None  # five wrong passwords: locked for five minutes
        if self.password_hash is None or not check_password(pw, self.password_hash):
            self.failures.append(now)
            return None
        t, nonce = str(int(self._now())), secrets.token_urlsafe(16)
        return f"{t}.{nonce}.{self._sign(f'{t}.{nonce}')}"

    def valid(self, sid: str | None) -> Session | None:
        if not self.required:
            return Session(0, 0)
        at = self._login_time(sid)
        if at is None or self._now() - at > SESSION_S or at > self._now() + 60:
            return None
        return Session(at, at)

    def fresh(self, sid: str | None) -> bool:
        """For real-money actions: a password login within the last few minutes."""
        if not self.required:
            return False  # no password set: real money can't be armed from the dashboard
        at = self._login_time(sid)
        return at is not None and 0 <= self._now() - at <= REAUTH_S

    def local_ok(self, token: str | None, host: str | None) -> bool:
        return (
            host in ("127.0.0.1", "::1")
            and token is not None
            and hmac.compare_digest(token, self.local_token)
        )

    def logout(self, sid: str | None) -> None:
        if sid:
            self.revoked.add(sid)
