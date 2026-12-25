"""Telegram voice calls for urgent alerts through CallMeBot (D172).

CallMeBot (callmebot.com, not part of Telegram) rings the trader's Telegram account and
reads the text aloud. One-time authorisation by the trader: send /start to
@CallMeBot_txtbot in Telegram. The Telegram username goes in `.env` as
ALGO_CALLMEBOT_USER (kept out of the repository). Only alert text is sent: no secrets.
"""

from __future__ import annotations

import re
import urllib.parse
import urllib.request
from collections.abc import Callable

API = "https://api.callmebot.com/start.php"
MAX_TEXT = 250  # CallMeBot cuts at 256 characters


def speakable(text: str) -> str:
    """Plain text for text-to-speech: no emoji or symbols, short."""
    t = re.sub(r"[^\x20-\x7E]", " ", text)
    t = re.sub(r"\s+", " ", t).strip()
    return t[:MAX_TEXT]


def call_url(user: str, text: str, lang: str, repeat: int, copy: str) -> str:
    q = {"user": user, "text": speakable(text), "lang": lang, "rpt": str(repeat), "cc": copy}
    return f"{API}?{urllib.parse.urlencode(q)}"


class CallMeBot:
    def __init__(
        self,
        user: str,
        lang: str = "en-IN-Standard-A",
        repeat: int = 2,
        copy: str = "missed",
        get: Callable[[str], str] | None = None,
    ) -> None:
        self.user, self.lang, self.repeat, self.copy = user, lang, repeat, copy
        self._get = get or _http_get

    def __call__(self, text: str) -> str:
        """Place the call; returns CallMeBot's answer (first 300 characters)."""
        return self._get(call_url(self.user, text, self.lang, self.repeat, self.copy))[:300]


def _http_get(url: str) -> str:  # pragma: no cover - network
    if not url.startswith(API):
        raise ValueError("unexpected URL")
    req = urllib.request.Request(url, headers={"User-Agent": "trading-alerts/1.0"})  # noqa: S310 - fixed https host
    with urllib.request.urlopen(req, timeout=60) as r:  # noqa: S310 - fixed https host
        body: bytes = r.read()
    return body.decode("utf-8", "replace")
