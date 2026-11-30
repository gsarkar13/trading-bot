"""Strategy gate reports (Phase 3): `python -m app.tools.gate`

python -m app.tools.gate                       evaluate every strategy, print the report
python -m app.tools.gate --override <id>       override one (asks for the typed phrase;
                                               logged as a RULE VIOLATION)
"""

from __future__ import annotations

import argparse
import datetime as dt
import sys


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - thin CLI
    from app.config.loader import load_config
    from app.db.session import make_engine
    from app.engine.gate import evaluate_all, override, override_phrase

    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--override")
    a = ap.parse_args(argv)
    cfg = load_config()
    db = make_engine(cfg.database.url, cfg.database.sqlite_busy_timeout_ms)
    now = dt.datetime.now(dt.UTC)
    if a.override:
        phrase = override_phrase(a.override, now)
        typed = input(
            f"This lets {a.override} trade real money without passing its gate.\n"
            f"Type exactly: {phrase}\n> "
        )
        ok = override(db, a.override, typed, "cli", now, cfg.instance.instance_id)
        print("Overridden (logged as a rule violation)." if ok else "Nothing changed.")
        return 0 if ok else 1
    for r in evaluate_all(db, cfg, now):
        print(f"\n{r.strategy_id}: {'PASSED' if r.passed else 'not passed'}")
        for k, v in r.metrics.items():
            if k != "failures":
                print(f"  {k}: {v}")
        for f in r.failures:
            print(f"  - {f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
