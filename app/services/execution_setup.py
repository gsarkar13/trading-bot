"""Build the execution broker for LIVE (Phase 3, locked behind invariant 10).

Only on an `execution` instance. Returns (broker or None, problems). Any problem leaves
the engine without LIVE: strategies resolve to SEMI or PAPER with the reason shown.
  * the day's execution login must be in the vault (Flattrade: `app.tools.login_flattrade`,
    run ON the server, because Flattrade issues the token only to the static IP)
  * the execution broker's instrument master is cross-checked with the data broker's
    for ATM +/- 10 strikes of the next two expiries of each tradable underlying
    (section 14.3); any mismatch blocks LIVE
"""

from __future__ import annotations

import datetime as dt
import logging
from collections.abc import Callable
from typing import Any

from app.adapters.base import AuthExpiredError, BaseExecutionBroker
from app.adapters.fyers.symbols import SymbolMap
from app.config.schema import PlatformConfig
from app.core.timeutil import to_ist
from app.core.types import InstanceRole

log = logging.getLogger(__name__)


def build_live_broker(
    cfg: PlatformConfig,
    smap: SymbolMap,
    vault: Any,
    now: Callable[[], dt.datetime],
    spot: Callable[[str], float | None],
    fyers_token: Any = None,
    download: Callable[[str], str] | None = None,
    check: bool = True,
) -> tuple[BaseExecutionBroker | None, list[str]]:
    """`check=False` (emergency flatten only): skip the instrument cross-check, because
    closing what we hold must never be blocked by a lot-size disagreement."""
    if cfg.instance.instance_role is not InstanceRole.EXECUTION:
        return None, ["research instance: no execution broker (LIVE is off here)"]
    which = cfg.routing.execution[0] if cfg.routing.execution else "none"
    if which == "flattrade":
        return _flattrade(cfg, smap, vault, now, spot, download, check)
    if which == "fyers":
        if fyers_token is None:
            return None, ["no Fyers login for execution"]
        from app.adapters.fyers.execution import FyersExecutionBroker

        return FyersExecutionBroker(fyers_token.app_id, fyers_token.access_token, smap, now), []
    return None, [f"unknown execution broker {which!r}"]


def _flattrade(
    cfg: PlatformConfig,
    smap: SymbolMap,
    vault: Any,
    now: Callable[[], dt.datetime],
    spot: Callable[[str], float | None],
    download: Callable[[str], str] | None,
    check: bool = True,
) -> tuple[BaseExecutionBroker | None, list[str]]:
    from app.adapters.flattrade.auth import VAULT_KEY, FlattradeToken
    from app.adapters.flattrade.broker import FlattradeBroker
    from app.adapters.flattrade.symbols import (
        MASTER_URLS,
        FlattradeSymbols,
        cross_check,
        parse_nfo_master,
        with_ticks,
    )

    raw = vault.get(VAULT_KEY) if vault is not None else None
    if not raw:
        return None, ["no Flattrade login today (python -m app.tools.login_flattrade)"]
    try:
        tok = FlattradeToken.from_json(raw).require_valid(now())
    except AuthExpiredError as e:
        return None, [str(e)]
    get = download or _download
    try:
        ft = with_ticks(FlattradeSymbols(parse_nfo_master(get(MASTER_URLS["NFO_INDEX"]))), smap)
    except Exception as e:
        return None, [f"Flattrade scrip master unavailable: {type(e).__name__}"]
    problems: list[str] = []
    today = to_ist(now()).date()
    for u in cfg.risk.tradable_underlyings if check else ():
        s = spot(u)
        if s is None:
            problems.append(f"{u}: no price to centre the instrument cross-check")
            continue
        exps = [e for e in smap.option_expiries(u) if e >= today][:2]
        problems += cross_check(smap, ft, u, s, exps)
    if problems:
        return None, problems[:20]
    return FlattradeBroker(tok.client_id, tok.token, ft, now), []


def _download(url: str) -> str:  # pragma: no cover - network
    import httpx2 as httpx

    r = httpx.get(url, timeout=30)
    r.raise_for_status()
    return r.text
