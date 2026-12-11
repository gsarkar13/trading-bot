"""Server health monitor (D115): readings, alerts, archive pause and trimming."""

from __future__ import annotations

import datetime as dt
import shutil
from pathlib import Path
from typing import Any

import pytest

from app.config.schema import ArchiveConfig, ServerHealthConfig
from app.core.timeutil import IST
from app.research.tickarchive import day_path, stored_days, write_sections
from app.services import sysmon
from app.services.sysmon import ServerMonitor, advice, current_plan, next_plan

GB = 2**30


class FakeProc:
    """A /proc folder whose counters the test moves forward."""

    def __init__(self, root: Path) -> None:
        self.root = root
        (root / "net").mkdir(parents=True)
        self.jiffies = [
            1000,
            0,
            500,
            8000,
            100,
            0,
            0,
            0,
        ]  # user nice sys idle iowait irq soft steal
        self.rx, self.tx = 10_000, 5_000
        self.mem_total, self.mem_avail = 1 * GB, GB // 2
        self.write()

    def write(self) -> None:
        (self.root / "stat").write_text("cpu  " + " ".join(map(str, self.jiffies)) + "\ncpu0 1\n")
        (self.root / "meminfo").write_text(
            f"MemTotal: {self.mem_total // 1024} kB\nMemFree: 1 kB\n"
            f"MemAvailable: {self.mem_avail // 1024} kB\n"
            "SwapTotal: 1048576 kB\nSwapFree: 838860 kB\n"
        )
        (self.root / "loadavg").write_text("0.42 0.30 0.20 1/100 999\n")
        (self.root / "net" / "dev").write_text(
            "Inter-| Receive\n face |bytes\n"
            f"  lo: 999999 0 0 0 0 0 0 0 999999 0 0 0 0 0 0 0\n"
            f"  ens5: {self.rx} 0 0 0 0 0 0 0 {self.tx} 0 0 0 0 0 0 0\n"
            f"  tailscale0: 777777 0 0 0 0 0 0 0 777777 0 0 0 0 0 0 0\n"
        )

    def busy(self, busy: int, idle: int, steal: int = 0) -> None:
        self.jiffies[0] += busy
        self.jiffies[3] += idle
        self.jiffies[7] += steal
        self.write()


class Clock:
    def __init__(self) -> None:
        self.t = dt.datetime(2026, 12, 11, 10, 0, tzinfo=IST).astimezone(dt.UTC)

    def __call__(self) -> dt.datetime:
        return self.t


def monitor(
    tmp_path: Path, **kw: Any
) -> tuple[ServerMonitor, FakeProc, Clock, list[tuple[str, str]]]:
    proc = FakeProc(tmp_path / "proc")
    clock = Clock()
    alerts: list[tuple[str, str]] = []
    cfg = ServerHealthConfig(**kw)
    acfg = ArchiveConfig(dir=str(tmp_path / "archive"))
    m = ServerMonitor(
        cfg,
        acfg,
        tmp_path / "data",
        lambda level, msg: alerts.append((level, msg)),
        now=clock,
        proc_root=proc.root,
        disk_path=tmp_path,
        archive_running=lambda: True,
    )
    return m, proc, clock, alerts


def run(
    m: ServerMonitor,
    proc: FakeProc,
    clock: Clock,
    minutes: float,
    busy: int,
    idle: int,
    steal: int = 0,
) -> dict[str, Any]:
    s: dict[str, Any] = {}
    for _ in range(int(minutes * 4)):
        clock.t += dt.timedelta(seconds=15)
        proc.busy(busy, idle, steal)
        s = m.step()
    return s


def test_readings_cpu_steal_ram_network(tmp_path: Path) -> None:
    m, proc, clock, _ = monitor(tmp_path)
    m.step()  # first pass: no differences yet
    clock.t += dt.timedelta(seconds=15)
    proc.busy(300, 600, 100)
    proc.rx += 15_000
    proc.tx += 30_000
    proc.write()
    s = m.step()
    assert s["cpu_pct"] == 40.0 and s["steal_pct"] == 10.0
    assert s["mem_pct"] == 50.0 and s["swap_pct"] == 20.0
    assert (s["rx_bps"], s["tx_bps"]) == (1000, 2000)  # loopback and Tailscale left out
    assert s["month_bytes"] == 45_000
    assert (tmp_path / "data" / sysmon.NOW_FILE).exists()
    proc.rx, proc.tx = 100, 100  # reboot: counters start again
    proc.write()
    clock.t += dt.timedelta(seconds=15)
    assert m.step()["month_bytes"] == 45_200


def test_cpu_alert_needs_the_whole_window_and_comes_once_a_day(tmp_path: Path) -> None:
    m, proc, clock, alerts = monitor(tmp_path)
    m.step()
    run(m, proc, clock, 2, 85, 15)
    assert alerts == []  # 2 minutes of 85% is not 5
    run(m, proc, clock, 5, 85, 15)
    assert [a[0] for a in alerts] == ["warn"] and "CPU 85% busy" in alerts[0][1]
    assert "2 GB plan" in alerts[0][1]
    run(m, proc, clock, 5, 85, 15)
    assert len(alerts) == 1


def test_ram_pressure_pauses_the_archive_and_calm_resumes_it(tmp_path: Path) -> None:
    m, proc, clock, alerts = monitor(tmp_path, resume_after_min=10)
    m.step()
    proc.mem_avail = GB // 20  # 95% used, 5% free
    run(m, proc, clock, 0.5, 10, 90)
    pause = tmp_path / "archive" / "PAUSE"
    assert pause.exists() and "free RAM 5%" in pause.read_text()
    assert any("RAM 95% used" in a[1] and a[0] == "critical" for a in alerts)
    assert any("Archive paused" in a[1] for a in alerts)
    proc.mem_avail = GB // 2
    run(m, proc, clock, 5, 10, 90)
    assert pause.exists()  # not calm for long enough yet
    run(m, proc, clock, 6, 10, 90)
    assert not pause.exists() and alerts[-1] == (
        "info",
        "▶ Archive resumed: the server is calm again.",
    )


def test_third_pause_holds_for_the_rest_of_the_day(tmp_path: Path) -> None:
    m, proc, clock, alerts = monitor(tmp_path, resume_after_min=1, max_pauses_per_day=3)
    m.step()
    pause = tmp_path / "archive" / "PAUSE"
    for _ in range(3):
        proc.mem_avail = GB // 20
        run(m, proc, clock, 0.25, 10, 90)
        proc.mem_avail = GB // 2
        run(m, proc, clock, 2, 10, 90)
    assert pause.exists() and "rest of today" in [a for a in alerts if "paused" in a[1]][-1][1]
    clock.t += dt.timedelta(days=1)  # next day: cleared
    run(m, proc, clock, 0.5, 10, 90)
    assert not pause.exists()


def test_no_pause_when_the_archive_is_not_running(tmp_path: Path) -> None:
    m, proc, clock, _ = monitor(tmp_path)
    m.archive_running = lambda: False
    m.step()
    proc.mem_avail = GB // 20
    run(m, proc, clock, 0.5, 10, 90)
    assert not (tmp_path / "archive" / "PAUSE").exists()


def test_full_disk_deletes_the_oldest_archive_days_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    m, proc, clock, alerts = monitor(tmp_path)
    root = tmp_path / "archive"
    days = [dt.date(2026, 12, d) for d in (1, 2, 3, 4, 11)]
    for d in days:
        write_sections(day_path(root, "sec", d), [("INDEX|NIFTY", [])])
    disk = {"used": 95.0}

    def usage(_p: Any) -> Any:  # each deleted day frees 7% of the disk
        left = len([1 for x in stored_days(root)])
        return shutil._ntuple_diskusage(100, int(disk["used"] - 7 * (5 - left)), 0)  # type: ignore[attr-defined]

    monkeypatch.setattr(sysmon.shutil, "disk_usage", usage)
    m.step()
    run(m, proc, clock, 0.25, 10, 90)
    left = [d for d, _k, _p in stored_days(root)]
    assert left == [dt.date(2026, 12, 4), dt.date(2026, 12, 11)]  # 95 -> 74%, today kept
    assert any("deleted 3 oldest archive day(s)" in a[1] for a in alerts)
    assert any(a[0] == "critical" and "Disk 95% full" in a[1] for a in alerts)


def test_disk_at_warn_is_trimmed_only_after_some_days(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    m, proc, clock, alerts = monitor(tmp_path, prune_after_days=3)
    root = tmp_path / "archive"
    for d in (1, 2, 3):
        write_sections(day_path(root, "sec", dt.date(2026, 12, d)), [("INDEX|NIFTY", [])])

    def usage(_p: Any) -> Any:
        return shutil._ntuple_diskusage(100, 70 + 4 * len(stored_days(root)), 0)  # type: ignore[attr-defined]

    monkeypatch.setattr(sysmon.shutil, "disk_usage", usage)
    m.step()
    run(m, proc, clock, 0.25, 10, 90)
    for _ in range(2):
        clock.t += dt.timedelta(days=1)
        run(m, proc, clock, 0.25, 10, 90)
    assert len(stored_days(root)) == 3  # 82% for 2 days: warned, nothing deleted
    assert any("Disk 82% full" in a[1] for a in alerts)
    clock.t += dt.timedelta(days=1)
    run(m, proc, clock, 0.25, 10, 90)
    assert len(stored_days(root)) == 1  # day 3 at warn: trimmed to <= 75%


def test_plan_advice() -> None:
    plans = ServerHealthConfig().plans
    cur = current_plan(plans, int(0.95 * GB))
    assert cur is not None and cur.name == "1 GB"
    nxt = next_plan(plans, cur, "ram")
    assert nxt is not None and nxt.name == "2 GB"
    assert "static IP" in advice(plans, int(0.95 * GB), "disk")
    top = current_plan(plans, 16 * GB)
    assert next_plan(plans, top, "ram") is None


def test_watchdog_relays_server_messages() -> None:
    from app.services.watchdog import Watchdog

    class E:
        severity, category, message, data = "info", "SERVER", "▶ Archive resumed", {}

    assert Watchdog._wanted.__get__(object.__new__(Watchdog))(E())  # type: ignore[arg-type]


def test_system_status_reads_the_monitor_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api.system_routes import system_status
    from app.config.loader import load_config

    m, proc, clock, _ = monitor(tmp_path)
    m.step()
    clock.t = dt.datetime.now(dt.UTC)
    proc.busy(100, 100)
    m.step()
    cfg = load_config().model_copy(update={"archive": ArchiveConfig(dir=str(tmp_path / "archive"))})
    out = system_status(cfg, tmp_path / "data")
    assert out["monitor_ok"] and out["now"]["cpu_pct"] == 50.0
    assert out["plan"]["name"] == "1 GB" and out["next_plan"]["ram"]["name"] == "2 GB"
    assert out["archive"]["probe_ok"] is False and out["history"]
