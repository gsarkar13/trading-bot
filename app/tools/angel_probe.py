"""How much free 1-minute history does Angel One SmartAPI give, and does it agree with ours?
(D137; replaces the Upstox probe, whose account is closed.)

    python -m app.tools.angel_probe          (on the laptop)

Needs a free SmartAPI app (smartapi.angelone.in -> Create an App; the Historical Data or
Trading type) for its API key, plus your Angel One client code, MPIN and the 6-digit code
from your authenticator app. Everything is typed at hidden prompts; only the API key and
client code may be saved to this laptop's .env (ALGO_ANGEL_API_KEY, ALGO_ANGEL_CLIENT),
never the MPIN or a code. Nothing is printed, logged or sent anywhere but
apiconnect.angelone.in. Asks for 1-minute candles of NIFTY, India VIX and two NIFTY
heavyweights in January 2022, January 2024 and last month, and compares NIFTY's closes
with the trusted minutes already stored here. Writes reports/angel/probe_<stamp>.json.
"""

from __future__ import annotations

import datetime as dt
import getpass
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

from app.core.timeutil import IST
from app.tools.upstox_probe import agreement, windows

BASE = "https://apiconnect.angelone.in/rest"
LOGIN = f"{BASE}/auth/angelbroking/user/v1/loginByPassword"
CANDLES = f"{BASE}/secure/angelbroking/historical/v1/getCandleData"
ENV = Path(".env")
# NSE tokens from Angel One's instrument list
INSTRUMENTS = {
    "NIFTY": "99926000",
    "INDIAVIX": "99926017",
    "HDFCBANK": "1333",
    "RELIANCE": "2885",
}


def headers(api_key: str, jwt: str | None = None) -> dict[str, str]:
    h = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "X-UserType": "USER",
        "X-SourceID": "WEB",
        "X-ClientLocalIP": "127.0.0.1",
        "X-ClientPublicIP": "127.0.0.1",
        "X-MACAddress": "00:00:00:00:00:00",
        "X-PrivateKey": api_key,
    }
    if jwt:
        h["Authorization"] = f"Bearer {jwt}"
    return h


def saved(key: str) -> str | None:
    if os.environ.get(key):
        return os.environ[key]
    if ENV.exists():
        for line in ENV.read_text().splitlines():
            if line.startswith(f"{key}="):
                return line.split("=", 1)[1].strip()
    return None


def ask_saved(key: str, prompt: str, ask: Any, read: Any) -> str:
    got = saved(key)
    if got:
        return got
    val = str(ask(prompt)).strip()
    if val and str(read(f"Save it in this laptop's .env as {key}? [y/N] ")).lower() == "y":
        with ENV.open("a") as f:
            f.write(f"\n{key}={val}\n")
    return val


def credentials(ask: Any = getpass.getpass, read: Any = input) -> dict[str, str]:
    """API key and client code (may be saved); MPIN and the 6-digit code every time."""
    return {
        "api_key": ask_saved("ALGO_ANGEL_API_KEY", "SmartAPI API key (hidden): ", ask, read),
        "client": ask_saved("ALGO_ANGEL_CLIENT", "Angel One client code (hidden): ", ask, read),
        "pin": str(ask("MPIN (hidden): ")).strip(),
        "totp": str(ask("6-digit code from your authenticator app (hidden): ")).strip(),
    }


def login(client: Any, cred: dict[str, str]) -> str | None:
    r = client.post(
        LOGIN,
        headers=headers(cred["api_key"]),
        json={"clientcode": cred["client"], "password": cred["pin"], "totp": cred["totp"]},
    )
    try:
        body = r.json()
    except Exception:
        return None
    data = body.get("data") or {}
    return data.get("jwtToken") if body.get("status") else None


def candles(
    client: Any, api_key: str, jwt: str, token: str, a: dt.date, b: dt.date
) -> dict[str, Any]:
    r = client.post(
        CANDLES,
        headers=headers(api_key, jwt),
        json={
            "exchange": "NSE",
            "symboltoken": token,
            "interval": "ONE_MINUTE",
            "fromdate": f"{a.isoformat()} 09:15",
            "todate": f"{b.isoformat()} 15:30",
        },
    )
    try:
        body = r.json()
    except Exception:
        return {"ok": False, "status": r.status_code, "error": "not JSON"}
    if not body.get("status"):
        return {
            "ok": False,
            "status": r.status_code,
            "error": f"{body.get('errorcode', '')} {body.get('message', '')}"[:200],
        }
    rows = body.get("data") or []
    stamps = sorted(int(dt.datetime.fromisoformat(c[0]).timestamp()) for c in rows)
    return {
        "ok": True,
        "candles": len(rows),
        "days": len({dt.datetime.fromtimestamp(t, IST).date() for t in stamps}),
        "first": dt.datetime.fromtimestamp(stamps[0], IST).isoformat() if stamps else None,
        "last": dt.datetime.fromtimestamp(stamps[-1], IST).isoformat() if stamps else None,
        "closes": {int(dt.datetime.fromisoformat(c[0]).timestamp()): float(c[4]) for c in rows},
        "volume": sum(int(c[5] or 0) for c in rows),
    }


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - network
    import httpx2 as httpx

    from app.config.loader import load_config
    from app.db.session import make_engine
    from app.research.miner import data as md

    cfg = load_config()
    eng = make_engine(cfg.database.url, cfg.database.sqlite_busy_timeout_ms)
    cred = credentials()
    out: dict[str, Any] = {}
    with httpx.Client(timeout=60.0) as client:
        jwt = login(client, cred)
        cred["pin"] = cred["totp"] = ""
        if not jwt:
            print("Login refused: check the API key, client code, MPIN and the 6-digit code.")
            return 2
        for label, a, b in windows(dt.datetime.now(IST).date()):
            ours_data = md.load(eng, a, b)
            ours = {
                int(t.timestamp()): c for t, c in zip(ours_data.m.ts, ours_data.m.c, strict=True)
            }
            for name, token in INSTRUMENTS.items():
                got = candles(client, cred["api_key"], jwt, token, a, b)
                closes = got.pop("closes", {})
                if name == "NIFTY" and got.get("ok"):
                    got["vs_trusted"] = agreement(closes, ours)
                out[f"{label} | {name}"] = got
                print(f"{label:10} {name:9} {json.dumps(got)}", flush=True)
                time.sleep(0.5)  # SmartAPI allows a few requests a second
    rep = Path("reports") / "angel"
    rep.mkdir(parents=True, exist_ok=True)
    f = rep / f"probe_{dt.datetime.now(IST):%Y%m%d_%H%M}.json"
    f.write_text(json.dumps(out, indent=1))
    print(f"\nReport: {f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
