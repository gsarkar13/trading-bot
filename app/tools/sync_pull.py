"""Laptop research node (D121): bring this laptop's copy up to date with the server.

    python -m app.tools.sync_pull          (deploy\\windows_research_nightly.bat runs it)

* downloads the server's newest database backup and option-history snapshot, only the
  4 MiB blocks that changed, and any per-second archive day files not here yet
* pushes the Lab reports made on this laptop to the server, so they show in the app
  on the phone too
Reads ALGO_SYNC_URL and ALGO_SYNC_TOKEN from .env. This laptop's data/platform.db is a
copy of the server's and is replaced each time: never trade from the laptop.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Any

from app.research import sync as sy

LOCAL = {
    "platform.db": Path("data") / "platform.db",
    "options_dhan.db": Path("data") / "options_dhan.db",
    "options_next_live.db": Path("data") / "options_next_live.db",  # D154
}
PUSHED = Path("data") / "sync" / "pushed.json"
REPORTS = Path("reports") / "lab"


def local_path(name: str) -> Path:
    if name in LOCAL:
        return LOCAL[name]
    if name.startswith("archive/") and ".." not in name:
        return Path("data") / name
    raise ValueError(f"unexpected file name from the server: {name}")


def pull(client: Any, log: Any = print) -> dict[str, Any]:
    resp = client.get("/api/sync/manifest")
    resp.raise_for_status()
    man = resp.json()
    out = {"blocks": 0, "files": 0, "bytes": 0}
    for f in man:
        dest = local_path(f["name"])
        if "hashes" in f:

            def fetch(i: int, name: str = f["name"]) -> bytes:
                for attempt in range(4):
                    try:
                        r = client.get("/api/sync/block", params={"name": name, "i": i})
                        r.raise_for_status()
                        return bytes(r.content)
                    except Exception:
                        if attempt == 3:
                            raise
                        time.sleep(2 * (attempt + 1))
                raise RuntimeError("unreachable")

            n = sy.apply_blocks(dest, int(f["size"]), list(f["hashes"]), fetch)
            out["blocks"] += n
            out["bytes"] += n * sy.BLOCK
            log(f"{f['name']}: {n} of {len(f['hashes'])} blocks changed")
        elif not dest.exists() or dest.stat().st_size != int(f["size"]):
            r = client.get("/api/sync/file", params={"name": f["name"]})
            r.raise_for_status()
            dest.parent.mkdir(parents=True, exist_ok=True)
            part = dest.with_name(dest.name + ".part")
            part.write_bytes(r.content)
            part.replace(dest)
            out["files"] += 1
            out["bytes"] += len(r.content)
    return out


def push_reports(client: Any, reports: Path = REPORTS, state: Path = PUSHED) -> list[str]:
    try:
        done: dict[str, float] = json.loads(state.read_text("utf-8"))
    except (OSError, ValueError):
        done = {}
    sent = []
    for p in sorted(reports.glob("lab_*")) if reports.exists() else []:
        if not sy.REPORT_NAME.match(p.name) or done.get(p.name) == p.stat().st_mtime:
            continue
        r = client.post("/api/sync/report", params={"name": p.name}, content=p.read_bytes())
        r.raise_for_status()
        done[p.name] = p.stat().st_mtime
        sent.append(p.name)
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text(json.dumps(done), "utf-8")
    return sent


def main() -> int:  # pragma: no cover - needs the server
    import httpx2 as httpx

    from app.config.secrets import Secrets

    sec = Secrets()
    if not sec.sync_url or sec.sync_token is None:
        print("Not set up: run deploy\\windows_research_setup.bat first.")
        return 2
    key = sec.sync_token.get_secret_value()
    headers = {"X-Sync-Token": key}
    try:
        with httpx.Client(base_url=sec.sync_url.rstrip("/"), headers=headers, timeout=120.0) as c:
            r = pull(c)
            sent = push_reports(c)
    except httpx.HTTPError as e:
        print(f"Sync failed: {type(e).__name__}: {e}")
        print("Is Tailscale on? Is the server address right? Was the key replaced on the server?")
        return 1
    print(
        f"Up to date: {r['blocks']} database blocks and {r['files']} archive files "
        f"downloaded ({r['bytes'] / 1e6:.0f} MB); {len(sent)} Lab report(s) sent to the server."
    )
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
