"""Live execution wiring (Phase 3, locked): who may build a live broker, the master
cross-check, and losing the session mid-day."""

from __future__ import annotations

import asyncio
import datetime as dt
from pathlib import Path
from typing import Any

from sqlalchemy import Engine

from app.adapters.base import AuthExpiredError
from app.adapters.flattrade.auth import VAULT_KEY, FlattradeToken
from app.adapters.flattrade.broker import FlattradeBroker
from app.config.schema import InstanceConfig, PlatformConfig
from app.core.types import InstanceRole
from app.services.execution_setup import build_live_broker
from tests.engine_harness import Harness, activate, ist, smap

FIX = Path(__file__).parent / "fixtures" / "flattrade" / "Nfo_Index_Derivatives_sample.csv"
NOW = dt.datetime(2026, 11, 30, 4, 0, tzinfo=dt.UTC)  # 09:30 IST, before the 1 Dec expiry


class Vault(dict[str, str]):
    def get(self, k: str, default: Any = None) -> Any:  # type: ignore[override]
        return super().get(k, default)

    def put(self, k: str, v: str) -> None:
        self[k] = v


def exec_cfg() -> PlatformConfig:
    return PlatformConfig(
        instance=InstanceConfig(
            instance_role=InstanceRole.EXECUTION, registered_static_ip="13.200.1.1"
        )
    )


def vault_with_token() -> Vault:
    v = Vault()
    v[VAULT_KEY] = FlattradeToken("TOK", "FT0001", NOW, NOW + dt.timedelta(hours=20)).to_json()
    return v


def test_research_instance_never_gets_a_live_broker() -> None:
    b, why = build_live_broker(
        PlatformConfig(),
        smap(),
        vault_with_token(),
        lambda: NOW,
        lambda u: 24010.0,
        download=lambda url: FIX.read_text(),
    )
    assert b is None and "research instance" in why[0]


def test_no_login_means_no_live() -> None:
    b, why = build_live_broker(
        exec_cfg(),
        smap(),
        Vault(),
        lambda: NOW,
        lambda u: 24010.0,
        download=lambda url: FIX.read_text(),
    )
    assert b is None and "no Flattrade login" in why[0]


def test_login_and_matching_masters_give_a_flattrade_broker() -> None:
    b, why = build_live_broker(
        exec_cfg(),
        smap(),
        vault_with_token(),
        lambda: NOW,
        lambda u: 24010.0,
        download=lambda url: FIX.read_text(),
    )
    assert why == [] and isinstance(b, FlattradeBroker) and b.uid == "FT0001"


def test_master_mismatch_blocks_live_but_not_the_emergency_flatten() -> None:
    lines = FIX.read_text().splitlines()
    broken = "\n".join(x for x in lines if "NIFTY01DEC26C24000" not in x)
    b, why = build_live_broker(
        exec_cfg(),
        smap(),
        vault_with_token(),
        lambda: NOW,
        lambda u: 24010.0,
        download=lambda url: broken,
    )
    assert b is None and any("missing at the execution broker" in w for w in why)
    b2, why2 = build_live_broker(
        exec_cfg(),
        smap(),
        vault_with_token(),
        lambda: NOW,
        lambda u: None,
        download=lambda url: broken,
        check=False,
    )
    assert isinstance(b2, FlattradeBroker) and why2 == []


class ExpiringLive(FlattradeBroker):
    async def order_book(self):  # type: ignore[no-untyped-def]
        raise AuthExpiredError("Flattrade session expired")


def test_session_expiry_mid_day_takes_live_away(migrated_engine: Engine, tmp_path: Path) -> None:
    from app.adapters.flattrade.symbols import FlattradeSymbols, parse_nfo_master

    activate(migrated_engine)
    live = ExpiringLive(
        "FT0001", "TOK", FlattradeSymbols(parse_nfo_master(FIX.read_text())), lambda: NOW
    )
    h = Harness(migrated_engine, tmp_path, live=live)  # type: ignore[arg-type]
    h.health.exec_login = True
    h.at(ist(10, 0))
    asyncio.run(h.engine.on_timer())
    assert h.health.exec_login is False
    assert any(a.level == "critical" and "session expired" in a.message for a in h.alerts.recent)
