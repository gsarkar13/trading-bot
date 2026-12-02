"""Option chain tab: rows by strike, greeks, PCR, max pain; cache and stale fallback."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from app.api.auth import Auth, hash_password
from app.api.chain_view import chain_view, max_pain
from app.api.server import ApiContext, create_app
from tests.engine_harness import Harness, activate

REC = Path(__file__).parent / "fixtures" / "fyers" / "recorded"
PW = "correct horse battery"


def recorded(name: str) -> dict[str, Any]:
    d: dict[str, Any] = json.loads((REC / name).read_text())
    return d


def test_recorded_banknifty_chain_with_greeks() -> None:
    v = chain_view(recorded("optionchain_banknifty_greeks.json"), lambda s: f"K:{s}")
    assert v["spot"] == 63040.9 and v["future"] == 63299 and v["vix"] == 16.55
    assert [r["strike"] for r in v["rows"]] == [62800, 62900, 63000, 63100, 63200]
    assert v["atm"] == 63000
    ce = v["rows"][2]["CE"]
    assert ce["ltp"] == 1401.7 and ce["oi"] == 532260 and ce["oich"] == 32610
    assert ce["iv"] == 17.07 and ce["delta"] == 0.55 and ce["theta"] == -19.8
    assert ce["key"] == "K:NSE:BANKNIFTY26DEC63000CE"
    s = v["summary"]
    assert s["pcr_oi"] == round(11576490 / 13050930, 2)
    assert s["max_ce_oi_strike"] == 63000 and s["max_pe_oi_strike"] == 63000
    assert s["max_pain"] == 63000
    assert v["expiries"][0] == {"date": "2026-12-29", "epoch": 1798539000}


def test_recorded_nifty_chain_without_greeks() -> None:
    v = chain_view(recorded("optionchain_nifty.json"))
    assert v["rows"] and all(r["CE"] is None or r["CE"]["iv"] is None for r in v["rows"])
    assert v["summary"]["pcr_oi"] is not None and v["atm"] is not None


def test_max_pain_by_hand() -> None:
    # all the open interest sits in 100 calls and 120 puts: pain is zero anywhere in between
    assert max_pain([90, 100, 110, 120, 130], {100: 1000}, {120: 1000}) in (100, 110, 120)
    assert max_pain([90, 100, 110], {90: 10, 100: 10, 110: 10}, {}) == 90


def test_endpoint_caches_and_falls_back_to_the_last_chain(
    migrated_engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.api.server as srv

    activate(migrated_engine)
    h = Harness(migrated_engine, tmp_path)
    calls: list[tuple[str, int | None, int]] = []
    fail = [False]

    def fetch(u: str, expiry: int | None, n: int) -> dict[str, Any]:
        calls.append((u, expiry, n))
        if fail[0]:
            raise RuntimeError("skipped, keeping request headroom for trading")
        return chain_view(recorded("optionchain_banknifty_greeks.json"))

    auth = Auth(hash_password(PW), tmp_path / "tok")
    c = TestClient(
        create_app(ApiContext(h.cfg, migrated_engine, h.engine, auth, option_chain=fetch))
    )
    assert c.get("/api/option-chain").status_code == 401
    c.post("/api/login", json={"password": PW})
    a = c.get("/api/option-chain?u=NIFTY&n=500").json()
    assert a["stale"] is False and a["atm"] == 63000 and calls == [("NIFTY", None, 50)]
    c.get("/api/option-chain?u=NIFTY&n=500")
    assert len(calls) == 1  # 5 s cache shared by every viewer
    assert c.get("/api/option-chain?u=SENSEX").status_code == 400
    fail[0] = True
    monkeypatch.setattr(srv, "CHAIN_TTL_S", 0.0)
    b = c.get("/api/option-chain?u=NIFTY&n=500").json()
    assert b["stale"] is True and "headroom" in b["note"] and b["atm"] == 63000
    assert c.get("/api/option-chain?u=NIFTY&n=10").status_code == 503  # nothing cached yet
