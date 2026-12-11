"""Server health (D115): CPU, CPU steal, RAM, swap, disk, network, monthly transfer.

Run by the watchdog every `server.sample_s` seconds. It:
* writes `data/server_now.json` (latest) and `data/server_history.json` (24 h, 1/min)
  for the dashboard's Server panel
* alerts on Telegram at `warn_pct` and `critical_pct` (once per metric and level per
  day), with the next Lightsail plan to move to
* pauses the per-second archive when the box is short of RAM or CPU (file
  `data/archive/PAUSE`) and resumes it after `resume_after_min` calm minutes
* deletes the oldest archive days when the disk is at `critical_pct`, or has stayed at
  `warn_pct` for `prune_after_days` days, until it is back to `prune_to_pct`

Trading is never touched: only the archive is paused or trimmed. Linux only (reads
/proc); on other systems the numbers it cannot read are left out.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
import shutil
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.config.schema import ArchiveConfig, ServerHealthConfig, ServerPlan
from app.core.timeutil import IST

log = logging.getLogger("sysmon")

NOW_FILE = "server_now.json"
HISTORY_FILE = "server_history.json"
STATE_FILE = "server_state.json"
PROCS = {  # process label -> module in its command line
    "engine": "app.services.engine_service",
    "archive": "app.services.archive",
    "lab": "app.services.lab_service",
    "watchdog": "app.services.watchdog",
    "tool": "app.tools.",
}
_SKIP_IF = ("lo", "tailscale", "docker", "veth", "br-")


# ------------------------------------------------------------------ /proc readers
def read_cpu(proc: Path) -> tuple[int, int, int] | None:
    """(total, idle incl. iowait, steal) jiffies since boot."""
    try:
        first = (proc / "stat").read_text().splitlines()[0].split()
    except (OSError, IndexError):
        return None
    v = [int(x) for x in first[1:]]
    v += [0] * (8 - len(v))
    idle = v[3] + v[4]
    total = sum(v[:8])  # guest time is already inside user/nice
    return total, idle, v[7]


def read_mem(proc: Path) -> dict[str, int]:
    out: dict[str, int] = {}
    try:
        for line in (proc / "meminfo").read_text().splitlines():
            k, _, rest = line.partition(":")
            if k in ("MemTotal", "MemAvailable", "SwapTotal", "SwapFree"):
                out[k] = int(rest.split()[0]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return out


def read_net(proc: Path) -> tuple[int, int] | None:
    """Bytes received / sent on the real network cards (VPN and loopback left out,
    so Tailscale traffic isn't counted twice)."""
    try:
        lines = (proc / "net" / "dev").read_text().splitlines()[2:]
    except OSError:
        return None
    rx = tx = 0
    for line in lines:
        name, _, rest = line.partition(":")
        name = name.strip()
        if not rest or name.startswith(_SKIP_IF):
            continue
        f = rest.split()
        rx += int(f[0])
        tx += int(f[8])
    return rx, tx


def read_load(proc: Path) -> float | None:
    try:
        return float((proc / "loadavg").read_text().split()[0])
    except (OSError, ValueError, IndexError):
        return None


def read_procs(proc: Path) -> dict[str, dict[str, int]]:
    """label -> {jiffies, rss}; summed when several processes share a label."""
    out: dict[str, dict[str, int]] = {}
    try:
        pids = [p for p in proc.iterdir() if p.name.isdigit()]
    except OSError:
        return out
    for p in pids:
        try:
            cmd = (p / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
        except OSError:
            continue
        label = next((lab for lab, mod in PROCS.items() if mod in cmd), None)
        if label is None:
            continue
        try:
            st = (p / "stat").read_text()
            f = st[st.rindex(")") + 2 :].split()
            jif = int(f[11]) + int(f[12])
            rss = int(f[21]) * (os.sysconf("SC_PAGE_SIZE") if hasattr(os, "sysconf") else 4096)
        except (OSError, ValueError, IndexError):
            continue
        d = out.setdefault(label, {"jiffies": 0, "rss": 0})
        d["jiffies"] += jif
        d["rss"] += rss
    return out


# ------------------------------------------------------------------ plans
def current_plan(plans: tuple[ServerPlan, ...], mem_total: int) -> ServerPlan | None:
    if not plans or mem_total <= 0:
        return None
    gb = mem_total / 2**30
    return min(plans, key=lambda p: abs(p.ram_gb - gb))


def next_plan(
    plans: tuple[ServerPlan, ...], cur: ServerPlan | None, need: str
) -> ServerPlan | None:
    """The cheapest plan bigger than `cur` in what is short ("ram", "cpu", "disk",
    "transfer")."""
    if cur is None:
        return None
    attr = {"ram": "ram_gb", "cpu": "vcpu", "disk": "disk_gb", "transfer": "transfer_tb"}[need]
    if need == "cpu":  # Lightsail's 2-vCPU plans differ in how long they may run flat out
        bigger = [p for p in plans if p.ram_gb > cur.ram_gb]
    else:
        bigger = [p for p in plans if getattr(p, attr) > getattr(cur, attr)]
    return min(bigger, key=lambda p: p.usd_month) if bigger else None


def advice(plans: tuple[ServerPlan, ...], mem_total: int, need: str) -> str:
    cur = current_plan(plans, mem_total)
    nxt = next_plan(plans, cur, need)
    if nxt is None:
        return "Already on the largest plan listed: reduce what runs on the server."
    now = f"{cur.name} plan" if cur else "current plan"
    return (
        f"Suggested: move from the {now} to the {nxt.name} plan ({nxt.ram_gb:g} GB RAM, "
        f"{nxt.vcpu} vCPU, {nxt.disk_gb} GB disk, about ${nxt.usd_month:g}/month; check "
        "the Lightsail console for today's price). Lightsail can't resize in place: "
        "snapshot -> new instance from the snapshot on the bigger plan -> move the static "
        "IP (the IP Flattrade knows stays the same). Do it on a weekend; ask me to walk "
        "you through it."
    )


# ------------------------------------------------------------------ the monitor
@dataclass
class _Prev:
    cpu: tuple[int, int, int] | None = None
    net: tuple[int, int] | None = None
    procs: dict[str, dict[str, int]] = field(default_factory=dict)
    at: float = 0.0


class ServerMonitor:
    def __init__(
        self,
        cfg: ServerHealthConfig,
        archive_cfg: ArchiveConfig,
        data_dir: Path,
        alert: Callable[[str, str], None],
        now: Callable[[], dt.datetime] = lambda: dt.datetime.now(dt.UTC),
        proc_root: Path = Path("/proc"),
        disk_path: Path = Path("."),
        archive_running: Callable[[], bool] | None = None,
    ) -> None:
        self.cfg, self.acfg = cfg, archive_cfg
        self.data_dir, self.alert, self.now = data_dir, alert, now
        self.proc, self.disk_path = proc_root, disk_path
        self.archive_root = Path(archive_cfg.dir)
        self.archive_running = archive_running or self._archive_pid_alive
        self.prev = _Prev()
        self.state = self._load(STATE_FILE, {})
        self.history: list[dict[str, Any]] = self._load(HISTORY_FILE, [])
        self.recent: list[dict[str, Any]] = []  # samples of the last cpu_sustain_min

    # ------------------------------------------------------------ files
    def _load(self, name: str, default: Any) -> Any:
        try:
            return json.loads((self.data_dir / name).read_text("utf-8"))
        except (OSError, ValueError):
            return default

    def _save(self, name: str, obj: Any) -> None:
        p = self.data_dir / name
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_text(json.dumps(obj, separators=(",", ":"), default=str), "utf-8")
        tmp.replace(p)

    def _archive_pid_alive(self) -> bool:
        try:
            pid = int((self.archive_root / "archive.pid").read_text("utf-8").strip())
        except (OSError, ValueError):
            return False
        return (self.proc / str(pid)).exists()

    # ------------------------------------------------------------ sampling
    def sample(self) -> dict[str, Any]:
        now = self.now()
        t = now.timestamp()
        s: dict[str, Any] = {"at": now.isoformat(timespec="seconds"), "ncpu": os.cpu_count() or 1}
        dt_s = t - self.prev.at if self.prev.at else 0.0
        cpu = read_cpu(self.proc)
        if cpu and self.prev.cpu:
            dtot = cpu[0] - self.prev.cpu[0]
            if dtot > 0:
                s["cpu_pct"] = round(100 * (1 - (cpu[1] - self.prev.cpu[1]) / dtot), 1)
                s["steal_pct"] = round(100 * (cpu[2] - self.prev.cpu[2]) / dtot, 1)
        s["load1"] = read_load(self.proc)
        m = read_mem(self.proc)
        if m.get("MemTotal"):
            tot, avail = m["MemTotal"], m.get("MemAvailable", 0)
            s.update(mem_total=tot, mem_avail=avail, mem_pct=round(100 * (tot - avail) / tot, 1))
        if m.get("SwapTotal"):
            s.update(
                swap_total=m["SwapTotal"],
                swap_pct=round(100 * (m["SwapTotal"] - m.get("SwapFree", 0)) / m["SwapTotal"], 1),
            )
        try:
            du = shutil.disk_usage(self.disk_path)
            s.update(
                disk_total=du.total, disk_used=du.used, disk_pct=round(100 * du.used / du.total, 1)
            )
        except OSError:
            pass
        net = read_net(self.proc)
        if net:
            if self.prev.net and dt_s > 0:
                s["rx_bps"] = max(0, round((net[0] - self.prev.net[0]) / dt_s))
                s["tx_bps"] = max(0, round((net[1] - self.prev.net[1]) / dt_s))
            self._month_net(now, net)
            mt = self.state.get("net", {})
            s["month_bytes"] = int(mt.get("rx", 0)) + int(mt.get("tx", 0))
            s["month_pct"] = round(100 * s["month_bytes"] / (self.cfg.monthly_transfer_gb * 1e9), 2)
        procs = read_procs(self.proc)
        tick = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100
        s["procs"] = {}
        for name, d in procs.items():
            row: dict[str, Any] = {"rss": d["rss"]}
            old = self.prev.procs.get(name)
            if old and dt_s > 0:
                row["cpu_pct"] = round(100 * (d["jiffies"] - old["jiffies"]) / tick / dt_s, 1)
            s["procs"][name] = row
        self.prev = _Prev(cpu, net, procs, t)
        return s

    def _month_net(self, now: dt.datetime, raw: tuple[int, int]) -> None:
        month = now.astimezone(IST).strftime("%Y-%m")
        n = self.state.setdefault("net", {})
        if n.get("month") != month:
            n.update(month=month, rx=0, tx=0)
        for i, k in enumerate(("rx", "tx")):
            last = n.get(f"raw_{k}")
            cur = raw[i]
            if last is not None:
                n[k] = int(n.get(k, 0)) + (cur - last if cur >= last else cur)  # reboot: reset
            n[f"raw_{k}"] = cur

    # ------------------------------------------------------------ rules
    def _avg(self, key: str) -> float | None:
        v = [r[key] for r in self.recent if r.get(key) is not None]
        return sum(v) / len(v) if v else None

    def _once(self, metric: str, level: str, msg: str) -> None:
        day = self.now().astimezone(IST).date().isoformat()
        sent = self.state.setdefault("alerts", {})
        k = f"{metric}:{level}"
        if sent.get(k) == day:
            return
        sent[k] = day
        self.alert("critical" if level == "critical" else "warn", msg)

    def _level(self, pct: float | None) -> str | None:
        if pct is None:
            return None
        if pct >= self.cfg.critical_pct:
            return "critical"
        if pct >= self.cfg.warn_pct:
            return "warn"
        return None

    def evaluate(self, s: dict[str, Any]) -> list[str]:
        """Alerts, archive pause/resume and pruning. Returns the reasons for pressure."""
        now = self.now()
        self.recent.append(s)
        horizon = self.cfg.cpu_sustain_min * 60
        self.recent = [
            r
            for r in self.recent
            if (now - dt.datetime.fromisoformat(r["at"])).total_seconds() <= horizon
        ]
        full = (
            len(self.recent) >= 2
            and (now - dt.datetime.fromisoformat(self.recent[0]["at"])).total_seconds()
            >= horizon * 0.8
        )
        mem_total = int(s.get("mem_total") or 0)
        pressure: list[str] = []

        cpu = self._avg("cpu_pct") if full else None
        lv = self._level(cpu)
        if lv and cpu is not None:
            self._once(
                "cpu",
                lv,
                f"CPU {cpu:.0f}% busy for {self.cfg.cpu_sustain_min} min. "
                + advice(self.cfg.plans, mem_total, "cpu"),
            )
            if lv == "critical":
                pressure.append(f"CPU {cpu:.0f}%")
        steal = self._avg("steal_pct") if full else None
        if steal is not None and steal >= self.cfg.steal_warn_pct:
            self._once(
                "steal",
                "warn",
                f"CPU steal {steal:.0f}%: Lightsail's CPU credits are "
                "used up, so the server is being slowed. "
                + advice(self.cfg.plans, mem_total, "cpu"),
            )
            pressure.append(f"CPU steal {steal:.0f}%")
        mem = self._avg("mem_pct") if full else s.get("mem_pct")
        lv = self._level(mem)
        if lv and mem is not None:
            swap = s.get("swap_pct")
            self._once(
                "ram",
                lv,
                f"RAM {mem:.0f}% used"
                + (f", swap {swap:.0f}%" if swap is not None else "")
                + ". "
                + advice(self.cfg.plans, mem_total, "ram"),
            )
        if (
            mem_total
            and 100 * int(s.get("mem_avail") or 0) / mem_total < self.cfg.pause_mem_avail_pct
        ):
            pressure.append(f"free RAM {100 * int(s.get('mem_avail') or 0) / mem_total:.0f}%")

        self._disk(s, mem_total, pressure)

        mp = s.get("month_pct")
        lv = self._level(mp)
        if lv and mp is not None:
            self._once(
                "transfer",
                lv,
                f"Network transfer this month: {mp:.0f}% of the "
                f"{self.cfg.monthly_transfer_gb:g} GB allowance. "
                + advice(self.cfg.plans, mem_total, "transfer"),
            )
        self._pause_or_resume(pressure)
        return pressure

    def _disk(self, s: dict[str, Any], mem_total: int, pressure: list[str]) -> None:
        pct = s.get("disk_pct")
        if pct is None:
            return
        today = self.now().astimezone(IST).date()
        lv = self._level(pct)
        if lv is None:
            self.state.pop("disk_high_since", None)
            return
        since = dt.date.fromisoformat(self.state.setdefault("disk_high_since", today.isoformat()))
        days_high = (today - since).days
        self._once(
            "disk",
            lv,
            f"Disk {pct:.0f}% full. "
            + advice(self.cfg.plans, mem_total, "disk")
            + f" If nothing changes, the oldest archive days are deleted after "
            f"{self.cfg.prune_after_days} day(s) (at once at {self.cfg.critical_pct:g}%); "
            "trading data is never deleted.",
        )
        if lv == "critical" or days_high >= self.cfg.prune_after_days:
            freed, days = self.prune()
            left = self._disk_pct()
            if days:
                self.alert(
                    "warn",
                    f"Disk was {pct:.0f}% full: deleted {len(days)} oldest archive "
                    f"day(s) ({days[0]} .. {days[-1]}, {freed / 1e9:.2f} GB). Now "
                    f"{left:.0f}%.",
                )
            if left is not None and left >= self.cfg.critical_pct:
                pressure.append(f"disk {left:.0f}%")
                self._once(
                    "disk_empty",
                    "critical",
                    f"Disk still {left:.0f}% full with no archive "
                    "left to delete: the trading database could run out of space. "
                    + advice(self.cfg.plans, mem_total, "disk"),
                )

    def _disk_pct(self) -> float | None:
        try:
            du = shutil.disk_usage(self.disk_path)
        except OSError:
            return None
        return 100 * du.used / du.total

    def prune(self) -> tuple[int, list[str]]:
        """Delete the oldest archive days (never today's) until the disk is back to
        `prune_to_pct`."""
        from app.research.tickarchive import delete_day, stored_days

        today = self.now().astimezone(IST).date()
        freed, gone = 0, []
        for d in sorted({d for d, _k, _p in stored_days(self.archive_root) if d < today}):
            pct = self._disk_pct()
            if pct is None or pct <= self.cfg.prune_to_pct:
                break
            freed += delete_day(self.archive_root, d)
            gone.append(d.isoformat())
        if gone:
            log.warning("archive pruned: %s", ", ".join(gone))
        return freed, gone

    # ------------------------------------------------------------ archive pause
    def _pause_or_resume(self, pressure: list[str]) -> None:
        pause = self.archive_root / "PAUSE"
        now = self.now()
        day = now.astimezone(IST).date().isoformat()
        p = self.state.setdefault("pause", {})
        if p.get("day") != day:  # a new day starts fresh
            p.update(day=day, count=0, calm_since=None, held=False)
            if pause.exists():
                pause.unlink()
        if pressure:
            p["calm_since"] = None
            if not pause.exists() and self.archive_running():
                p["count"] = int(p.get("count", 0)) + 1
                held = p["count"] >= self.cfg.max_pauses_per_day
                p["held"] = held
                why = ", ".join(pressure)
                pause.parent.mkdir(parents=True, exist_ok=True)
                pause.write_text(f"{now.astimezone(IST):%H:%M} {why}", "utf-8")
                self.alert(
                    "warn",
                    f"⏸ Archive paused ({why}) so trading keeps all the "
                    "server's power."
                    + (
                        " Paused for the rest of today (3rd time)."
                        if held
                        else f" It resumes after {self.cfg.resume_after_min} calm minutes."
                    ),
                )
            return
        if not pause.exists() or p.get("held"):
            return
        if p.get("calm_since") is None:
            p["calm_since"] = now.isoformat()
            return
        calm = (now - dt.datetime.fromisoformat(p["calm_since"])).total_seconds()
        if calm >= self.cfg.resume_after_min * 60:
            pause.unlink()
            p["calm_since"] = None
            self.alert("info", "▶ Archive resumed: the server is calm again.")

    # ------------------------------------------------------------ one pass
    def step(self) -> dict[str, Any]:
        s = self.sample()
        if "cpu_pct" not in s:  # first pass: no deltas yet
            self._save(NOW_FILE, s)
            return s
        s["pressure"] = self.evaluate(s)
        s["archive"] = self.archive_info()
        self._save(NOW_FILE, s)
        minute = s["at"][:16]
        if not self.history or self.history[-1]["at"][:16] != minute:
            self.history.append(
                {
                    k: s.get(k)
                    for k in (
                        "at",
                        "cpu_pct",
                        "steal_pct",
                        "mem_pct",
                        "swap_pct",
                        "disk_pct",
                        "rx_bps",
                        "tx_bps",
                    )
                }
            )
            self.history = self.history[-1440:]
            self._save(HISTORY_FILE, self.history)
        self._save(STATE_FILE, self.state)
        return s

    def archive_info(self) -> dict[str, Any]:
        return archive_info(self.archive_root, self.archive_running())


def archive_info(root: Path, running: bool) -> dict[str, Any]:
    from app.research.tickarchive import stored_days

    days = stored_days(root)
    size = sum(p.stat().st_size for _d, _k, p in days if p.exists())
    live = root / "live"
    if live.exists():
        size += sum(p.stat().st_size for p in live.rglob("*.gz"))
    pause = root / "PAUSE"
    sec = sorted({d for d, k, _p in days if k == "sec"})
    return {
        "running": running,
        "bytes": size,
        "days": len(sec),
        "first": sec[0].isoformat() if sec else None,
        "last": sec[-1].isoformat() if sec else None,
        "paused": pause.read_text("utf-8").strip() if pause.exists() else None,
        "probe_ok": (root / "probe_ok.json").exists(),
    }
