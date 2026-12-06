"""One pending Fyers login at a time, shared by the processes that hand out the login link
(the Telegram bot, `algo-tool login`) and the page Fyers redirects to (the always-on lab
service's /fyers/callback, D87).

The `state` value is random, single-use and valid 15 minutes: it is what proves a
redirect belongs to a link we issued, so the callback needs no other login.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import secrets
from pathlib import Path

STATE_FILE = Path("data") / "fyers_login_state.json"
VALID_FOR = dt.timedelta(minutes=15)


def issue(now: dt.datetime, path: Path | None = None) -> str:
    p = path or STATE_FILE
    p.parent.mkdir(parents=True, exist_ok=True)
    state = secrets.token_urlsafe(16)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps({"state": state, "issued_at": now.isoformat()}), encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, p)
    return state


def consume(state: str | None, now: dt.datetime, path: Path | None = None) -> bool:
    """True once for the state of the latest link, within 15 minutes; then it is gone."""
    p = path or STATE_FILE
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    ok = (
        bool(state)
        and secrets.compare_digest(str(d.get("state", "")), str(state))
        and now - dt.datetime.fromisoformat(d["issued_at"]) <= VALID_FOR
    )
    if ok:
        p.unlink(missing_ok=True)
    return ok
