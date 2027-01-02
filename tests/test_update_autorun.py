"""D184: systemd auto-update timer and safe --auto mode for deploy/update.sh."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

from app.config.loader import REPO_ROOT


def test_update_systemd_units_and_setup() -> None:
    svc = (REPO_ROOT / "deploy" / "linux" / "algo-update.service").read_text(encoding="utf-8")
    tmr = (REPO_ROOT / "deploy" / "linux" / "algo-update.timer").read_text(encoding="utf-8")
    setup = (REPO_ROOT / "deploy" / "linux_setup.sh").read_text(encoding="utf-8")

    assert "ExecStart=/usr/bin/env bash @REPO@/deploy/update.sh --auto" in svc
    assert "User=root" in svc
    assert "algo-fyers-fill.service" in svc
    assert "MemoryMax=750M" in svc
    assert "OnCalendar=*-*-* 17:00:00 Asia/Kolkata" in tmr
    assert "Persistent=false" in tmr
    assert "enable --now algo-update.timer" in setup


def test_update_script_has_lf_endings_and_auto_guards() -> None:
    raw = (REPO_ROOT / "deploy" / "update.sh").read_bytes()
    assert b"\r\n" not in raw
    text = raw.decode("utf-8")
    assert "nse_holiday() {" in text
    assert "flock -n 9" in text
    assert "git fetch --quiet" in text
    assert 'main "$@"' in text


def test_update_auto_exits_cleanly_when_up_to_date(tmp_path: Path) -> None:
    bash = shutil.which("bash")
    git = shutil.which("git")
    if sys.platform == "win32" or not bash or not git:
        return  # bash integration test runs on Linux / CI

    def run_git(*args: str) -> None:
        subprocess.run([git, *args], check=True, capture_output=True)  # noqa: S603

    remote = tmp_path / "remote.git"
    repo = tmp_path / "repo"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    run_git("init", "--bare", str(remote))
    run_git("clone", str(remote), str(repo))
    run_git("-C", str(repo), "config", "user.name", "Test")
    run_git("-C", str(repo), "config", "user.email", "t@example.com")

    (repo / "deploy").mkdir()
    (repo / "deploy" / "update.sh").write_bytes((REPO_ROOT / "deploy" / "update.sh").read_bytes())
    (repo / "config" / "calendar").mkdir(parents=True)
    (repo / "config" / "calendar" / "nse_2027.yaml").write_text("holidays: []\n", encoding="utf-8")
    run_git("-C", str(repo), "add", ".")
    run_git("-C", str(repo), "commit", "-m", "init")
    run_git("-C", str(repo), "push", "-u", "origin", "HEAD")

    pip_flag = tmp_path / "pip_called"
    (repo / ".venv" / "bin").mkdir(parents=True)
    for tool in ("pip", "python"):
        p = repo / ".venv" / "bin" / tool
        p.write_text(f"#!/usr/bin/env bash\ntouch '{pip_flag}'\nexit 0\n", encoding="utf-8")
        p.chmod(0o755)

    sudo_stub = bin_dir / "sudo"
    sudo_stub.write_text(
        "#!/usr/bin/env bash\n"
        'while [ "$#" -gt 0 ]; do\n'
        '  case "$1" in\n'
        "    -u) shift 2 ;;\n"
        "    -H) shift ;;\n"
        "    *) break ;;\n"
        "  esac\n"
        "done\n"
        'exec "$@"\n',
        encoding="utf-8",
    )
    sc_stub = bin_dir / "systemctl"
    sc_stub.write_text("#!/usr/bin/env bash\nexit 3\n", encoding="utf-8")
    date_stub = bin_dir / "date"
    date_stub.write_text(
        "#!/usr/bin/env bash\n"
        'case "$*" in\n'
        "  *+%H%M*) echo 1700 ;;\n"
        "  *+%u*) echo 2 ;;\n"
        "  *+%F*) echo 2027-01-05 ;;\n"
        '  *) /bin/date "$@" ;;\n'
        "esac\n",
        encoding="utf-8",
    )
    for s in (sudo_stub, sc_stub, date_stub):
        s.chmod(0o755)

    env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(tmp_path)}
    r = subprocess.run(  # noqa: S603
        [bash, str(repo / "deploy" / "update.sh"), "--auto"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert r.returncode == 0, r.stderr or r.stdout
    assert "Already up to date" in r.stdout
    assert not pip_flag.exists()

    bad = subprocess.run(  # noqa: S603
        [bash, str(repo / "deploy" / "update.sh"), "--bogus"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad.returncode == 2
