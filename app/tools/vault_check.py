"""Check a vault passphrase without changing anything (used by `algo-unlock`, D83).

    printf '%s' "$P" | python -m app.tools.vault_check [--path data/vault.json]

Reads the passphrase from standard input (never from the command line, where other
users could see it in the process list). Exit codes: 0 = it opens the vault (or there is
no vault yet), 3 = wrong passphrase or damaged vault. Prints nothing secret.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from app.core.vault import Vault, VaultError


def check(path: Path, passphrase: str) -> int:
    if not path.exists():
        return 0  # first time: the vault is created with this passphrase later
    try:
        Vault(path, passphrase).get("__check__")
    except VaultError:
        return 3
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--path", type=Path, default=Path("data") / "vault.json")
    a = ap.parse_args(argv)
    rc = check(a.path, sys.stdin.read())
    if rc:
        print("wrong passphrase (or damaged vault file)", file=sys.stderr)
    return rc


if __name__ == "__main__":
    sys.exit(main())
