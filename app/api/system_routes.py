"""Server health for the dashboard's Server panel (D115), on both dashboards.

  GET /api/system   latest sample, 24 h history (1/min), limits, plan advice, archive

The watchdog samples every 15 s and writes data/server_now.json; when that file is old
(watchdog stopped) a quick sample is taken here instead.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import shutil
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Request

from app.config.schema import PlatformConfig


def _read(p: Path) -> Any:
    try:
        return json.loads(p.read_text("utf-8"))
    except (OSError, ValueError):
        return None


def quick_sample(proc: Path = Path("/proc"), disk: Path = Path("data")) -> dict[str, Any]:
    from app.services.sysmon import read_cpu, read_load, read_mem

    s: dict[str, Any] = {"at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds")}
    a = read_cpu(proc)
    time.sleep(0.3)
    b = read_cpu(proc)
    if a and b and b[0] > a[0]:
        s["cpu_pct"] = round(100 * (1 - (b[1] - a[1]) / (b[0] - a[0])), 1)
        s["steal_pct"] = round(100 * (b[2] - a[2]) / (b[0] - a[0]), 1)
    s["load1"] = read_load(proc)
    m = read_mem(proc)
    if m.get("MemTotal"):
        tot, av = m["MemTotal"], m.get("MemAvailable", 0)
        s.update(mem_total=tot, mem_avail=av, mem_pct=round(100 * (tot - av) / tot, 1))
    if m.get("SwapTotal"):
        st = m["SwapTotal"]
        s.update(swap_total=st, swap_pct=round(100 * (st - m.get("SwapFree", 0)) / st, 1))
    try:
        du = shutil.disk_usage(disk if disk.exists() else Path("."))
        s.update(
            disk_total=du.total, disk_used=du.used, disk_pct=round(100 * du.used / du.total, 1)
        )
    except OSError:
        pass
    return s


def system_status(cfg: PlatformConfig, data_dir: Path = Path("data")) -> dict[str, Any]:
    from app.services.sysmon import HISTORY_FILE, NOW_FILE, archive_info, current_plan, next_plan

    now = _read(data_dir / NOW_FILE)
    fresh = False
    if isinstance(now, dict) and now.get("at"):
        age = (dt.datetime.now(dt.UTC) - dt.datetime.fromisoformat(now["at"])).total_seconds()
        fresh = age < 90
    if not fresh:
        live = quick_sample(disk=data_dir)
        if isinstance(now, dict):  # keep the last known network/process numbers
            for k in ("month_bytes", "month_pct", "procs"):
                if k in now:
                    live[k] = now[k]
        now = live
    hist = _read(data_dir / HISTORY_FILE) or []
    sc = cfg.server
    plan = current_plan(sc.plans, int(now.get("mem_total") or 0))
    root = Path(cfg.archive.dir)
    running = False
    try:
        pid = int((root / "archive.pid").read_text("utf-8").strip())
        running = Path(f"/proc/{pid}").exists()
    except (OSError, ValueError):
        pass
    return {
        "now": now,
        "history": hist[-1440:],
        "monitor_ok": fresh,
        "warn_pct": sc.warn_pct,
        "critical_pct": sc.critical_pct,
        "monthly_transfer_gb": sc.monthly_transfer_gb,
        "plan": plan.model_dump() if plan else None,
        "next_plan": {
            need: (p.model_dump() if (p := next_plan(sc.plans, plan, need)) else None)
            for need in ("ram", "disk")
        },
        "archive": archive_info(root, running),
        "archive_enabled": cfg.archive.enabled,
    }


def register_system(app: FastAPI, cfg: PlatformConfig, who: Callable[[Request], str]) -> None:
    @app.get("/api/system")
    async def system(_: str = Depends(who)) -> dict[str, Any]:
        return await asyncio.to_thread(system_status, cfg)
