"""RFC 6238 time-based one-time passwords (the 6-digit codes of an authenticator app).

Standard library only. `secret` is the base32 TOTP key the broker shows when you set up
an authenticator app (the long key, not a 6-digit code).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import struct
import time


def _key(secret: str) -> bytes:
    s = "".join(secret.split()).upper()
    return base64.b32decode(s + "=" * (-len(s) % 8))


def totp(secret: str, at: float | None = None, step: int = 30, digits: int = 6) -> str:
    counter = int((time.time() if at is None else at) // step)
    mac = hmac.new(_key(secret), struct.pack(">Q", counter), hashlib.sha1).digest()
    off = mac[-1] & 0x0F
    code = (struct.unpack(">I", mac[off : off + 4])[0] & 0x7FFFFFFF) % 10**digits
    return str(code).zfill(digits)


def seconds_left(at: float | None = None, step: int = 30) -> float:
    t = time.time() if at is None else at
    return step - (t % step)


def valid_secret(secret: str) -> bool:
    try:
        return len(_key(secret)) >= 10
    except (ValueError, TypeError):
        return False
