"""Print (and rewrite) a day's trade journal (D112).

sudo algo-tool journal
sudo algo-tool journal --date 2026-12-10
"""

from __future__ import annotations

import sys

from app.engine.trade_journal import main

if __name__ == "__main__":
    sys.exit(main())
