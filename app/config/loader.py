"""Load and hash configuration.

Load order (later files override earlier ones, deep-merged):
  1. config/default.yaml   - committed defaults (brief section 22)
  2. config/host.yaml      - per-host overrides (instance id, role, static IP); git-ignored

Secrets never come from these files; see `app.config.secrets`.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel

from app.config.schema import PlatformConfig

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_FILES = (REPO_ROOT / "config" / "default.yaml", REPO_ROOT / "config" / "host.yaml")
# The tests point this at a file that doesn't exist, so a host's own settings (e.g. the
# server's `instance_role: execution`) never change what they check: update.sh runs the
# whole suite on the server and refused an update because of it.
HOST_FILE_ENV = "ALGO_HOST_CONFIG"


def _deep_merge(base: dict[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for k, v in override.items():
        if isinstance(v, Mapping) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def default_files() -> tuple[Path, ...]:
    host = os.environ.get(HOST_FILE_ENV)
    return (DEFAULT_FILES[0], Path(host)) if host else DEFAULT_FILES


def load_config(files: tuple[Path, ...] | None = None) -> PlatformConfig:
    if files is None:
        files = default_files()
    merged: dict[str, Any] = {}
    for f in files:
        if not f.exists():
            continue
        data = yaml.safe_load(f.read_text(encoding="utf-8")) or {}
        if not isinstance(data, dict):
            raise ValueError(f"{f}: top level must be a mapping")
        merged = _deep_merge(merged, data)
    return PlatformConfig.model_validate(merged)


def canonical_json(obj: BaseModel | Mapping[str, Any]) -> str:
    """Deterministic JSON: sorted keys, no whitespace, Decimals/dates as strings."""
    data = obj.model_dump(mode="json") if isinstance(obj, BaseModel) else obj
    return json.dumps(data, sort_keys=True, separators=(",", ":"), default=str)


def config_hash(obj: BaseModel | Mapping[str, Any]) -> str:
    """Short SHA-256 of the canonical JSON. Stored with every signal and trade (section 7)."""
    return hashlib.sha256(canonical_json(obj).encode("utf-8")).hexdigest()[:16]


# Config sections, besides the strategy's own params, that change what a trade looks like.
TRADE_SHAPING_SECTIONS = ("risk", "contracts", "time_guards", "execution", "freshness")


def trade_config_hash(cfg: PlatformConfig, strategy_id: str) -> str:
    """Hash stored with every signal and trade (brief section 7).

    Covers the strategy's params *and* the sizing, contract, time-guard, execution and
    freshness settings, so two trades with different risk_per_trade never share a hash.
    """
    body = {
        "strategy_id": strategy_id,
        "params": cfg.strategy_params(strategy_id).model_dump(mode="json"),
        **{sec: getattr(cfg, sec).model_dump(mode="json") for sec in TRADE_SHAPING_SECTIONS},
    }
    return config_hash(body)
