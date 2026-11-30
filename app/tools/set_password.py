"""Set the dashboard password: `python -m app.tools.set_password`.

Asks twice (input hidden), then writes only the scrypt HASH to `.env` as
ALGO_DASHBOARD_PASSWORD_HASH. The password itself is never stored or printed.
"""

from __future__ import annotations

import getpass
import os
import sys
from pathlib import Path

from app.api.auth import hash_password

KEY = "ALGO_DASHBOARD_PASSWORD_HASH"


def write_hash(env: Path, h: str) -> None:
    lines = env.read_text(encoding="utf-8").splitlines() if env.exists() else []
    lines = [ln for ln in lines if not ln.startswith(f"{KEY}=")] + [f"{KEY}={h}"]
    fd = os.open(env, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)  # owner-only
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    os.chmod(env, 0o600)


def main() -> int:
    a = getpass.getpass("New dashboard password (min 10 characters): ")
    if len(a) < 10:
        print("Too short.")
        return 1
    if getpass.getpass("Again: ") != a:
        print("The two entries differ.")
        return 1
    write_hash(Path(".env"), hash_password(a))
    print("Saved (hash only) in .env. Restart the engine to use it.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
