"""Laptop research node setup (D121), run by deploy\\windows_research_setup.bat.

Asks for the server's app address and the sync key (hidden prompt; the key goes only
into this laptop's .env, which git ignores), checks they work, and makes the config
say this machine is a research node.
"""

from __future__ import annotations

import getpass
import re
import sys
from pathlib import Path

ENV = Path(".env")
HOST = Path("config") / "host.yaml"


def set_env(path: Path, key: str, value: str) -> None:
    lines = path.read_text("utf-8").splitlines() if path.exists() else []
    pat = re.compile(rf"^\s*{re.escape(key)}\s*=")
    out = [ln for ln in lines if not pat.match(ln)]
    out.append(f"{key}={value}")
    path.write_text("\n".join(out) + "\n", "utf-8")


def main() -> int:  # pragma: no cover - interactive
    import httpx2 as httpx

    print("Laptop research node setup")
    print("On the server run:  sudo bash /home/algo/trading-bot/deploy/linux_app_address.sh")
    url = input("Server app address (https://algo-server....ts.net): ").strip().rstrip("/")
    if not url.startswith("https://") or ".ts.net" not in url:
        print("That doesn't look like the server's https://...ts.net address.")
        return 2
    print("On the server run:  sudo algo-tool sync_token")
    key = getpass.getpass("Sync key (typing is hidden): ").strip()
    if len(key) < 20:
        print("That key is too short.")
        return 2
    try:
        r = httpx.get(f"{url}/api/sync/manifest", headers={"X-Sync-Token": key}, timeout=30)
    except httpx.HTTPError as e:
        print(f"Can't reach the server ({type(e).__name__}). Is Tailscale on?")
        return 1
    if r.status_code != 200:
        print(f"The server said {r.status_code}: {r.text[:120]}")
        return 1
    set_env(ENV, "ALGO_SYNC_URL", url)
    set_env(ENV, "ALGO_SYNC_TOKEN", key)
    text = HOST.read_text("utf-8") if HOST.exists() else ""
    if "instance_role: execution" in text:
        HOST.write_text(
            text.replace("instance_role: execution", "instance_role: research"), "utf-8"
        )
    files = r.json()
    total = sum(int(f["size"]) for f in files)
    print(f"OK: the server offers {len(files)} files ({total / 1e9:.1f} GB the first time).")
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
