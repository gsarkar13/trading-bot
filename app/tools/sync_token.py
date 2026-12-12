"""Set up the laptop research node (D121), on the SERVER:

    sudo algo-tool sync_token

Makes a new sync key (the old one stops working), prints it ONCE, and takes the first
snapshot of the option history. Type the key into the laptop setup
(deploy\\windows_research_setup.bat asks for it at a hidden prompt). Never paste it into
a chat, an email or a file in the repository.
"""

from __future__ import annotations

import sys


def main() -> int:  # pragma: no cover - prints a secret for the trader's own eyes
    from app.research import dhan_options as dh
    from app.research import sync as sy

    tok = sy.new_token()
    if dh.DB_PATH.exists():
        print("Copying the option history for the laptop (a minute or two) ...", flush=True)
        sy.snapshot_options(dh.DB_PATH)
    print()
    print("Laptop sync key (shown once; type it on the laptop, never paste it anywhere else):")
    print()
    print("    " + tok)
    print()
    print("Running this again makes a new key and the old one stops working.")
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
