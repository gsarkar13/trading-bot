"""Off-server backups of the trading database (D161).

The server keeps 3 nightly checked copies in data/backups/, and the laptop's sync pulls
the newest each night. This makes dated ESSENTIAL copies from that: everything that
can't be downloaded again (strategies and their settings, gate reports, signals,
positions, orders, fills, trades, risk state, the event log, journals), without the
market data that can (1-minute candles, ticks, option-chain snapshots and the backfill
bookkeeping that goes with them). A copy is a few MB, gzipped, so 14 of them fit in a
free OneDrive or Google Drive folder. Secrets are never in it: they live in `.env` and
the encrypted vault, which stay on the host (keep the keys in a password manager).

Restore on any host: deploy/linux_restore.sh (RUNBOOK section 7).
"""

from __future__ import annotations

import datetime as dt
import gzip
import json
import shutil
import sqlite3
from pathlib import Path
from typing import Any

# market data: re-downloadable (algo-tool backfill, the laptop's history), and most of
# the database's size
SKIP = ("candles", "ticks", "option_chain_snapshots", "backfill_chunks")
PREFIX = "platform-essentials-"
KEEP = 14


def essentials(src: Path, dest_dir: Path, day: dt.date, keep: int = KEEP) -> dict[str, Any]:
    """Write <dest_dir>/platform-essentials-<day>.db.gz (+ .json manifest); keep the last
    `keep` copies. The source is only read (a consistent copy via VACUUM INTO)."""
    if not src.exists():
        raise FileNotFoundError(src)
    dest_dir.mkdir(parents=True, exist_ok=True)
    tmp = dest_dir / f".{PREFIX}{day}.tmp.db"
    tmp.unlink(missing_ok=True)
    s = sqlite3.connect(f"file:{src.as_posix()}?mode=ro", uri=True)
    try:
        s.execute("VACUUM INTO ?", (str(tmp),))
    finally:
        s.close()
    db = sqlite3.connect(tmp)
    try:
        tables = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        for t in SKIP:
            if t in tables:
                db.execute(f'DELETE FROM "{t}"')  # noqa: S608 - fixed table names
        db.commit()
        db.execute("VACUUM")
        ok = db.execute("PRAGMA integrity_check").fetchone()[0]
        if ok != "ok":
            raise RuntimeError(f"backup copy failed its integrity check: {ok}")
        counts = {
            t: db.execute(f'SELECT count(*) FROM "{t}"').fetchone()[0]  # noqa: S608
            for t in tables
            if t not in SKIP and not t.startswith("sqlite_")
        }
    finally:
        db.close()
    out = dest_dir / f"{PREFIX}{day}.db.gz"
    with tmp.open("rb") as f, gzip.open(out, "wb", compresslevel=6) as g:
        shutil.copyfileobj(f, g)
    tmp.unlink()
    manifest = {
        "day": str(day),
        "source": str(src),
        "source_bytes": src.stat().st_size,
        "backup_bytes": out.stat().st_size,
        "rows": counts,
        "left_out": list(SKIP),
    }
    out.with_suffix("").with_suffix(".json").write_text(json.dumps(manifest, indent=1))
    manifest["removed"] = prune(dest_dir, keep)
    manifest["file"] = str(out)
    return manifest


def prune(dest_dir: Path, keep: int) -> list[str]:
    """Delete all but the newest `keep` essential copies (and their manifests)."""
    copies = sorted(dest_dir.glob(f"{PREFIX}*.db.gz"))
    gone = []
    for p in copies[: max(0, len(copies) - keep)]:
        p.unlink()
        p.with_suffix("").with_suffix(".json").unlink(missing_ok=True)
        gone.append(p.name)
    return gone


def restore(backup: Path, dest: Path) -> Path | None:
    """Unpack a copy to `dest`. It is checked first; only then is the old file (if any)
    kept beside it as <name>.before-restore-<stamp>, which is returned (or None). The
    caller then runs init_db, which brings the schema up to date."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".restoring")
    opener: Any = gzip.open if backup.suffix == ".gz" else open
    with opener(backup, "rb") as f, tmp.open("wb") as g:
        shutil.copyfileobj(f, g)
    db = sqlite3.connect(tmp)
    try:
        ok = db.execute("PRAGMA integrity_check").fetchone()[0]
    except sqlite3.DatabaseError as e:
        ok = str(e)
    finally:
        db.close()
    if ok != "ok":
        tmp.unlink()
        raise RuntimeError(f"{backup.name} is damaged ({ok}); nothing was changed")
    kept = None
    if dest.exists():
        stamp = dt.datetime.now(dt.UTC).strftime("%Y%m%d_%H%M%S")
        kept = dest.with_name(f"{dest.name}.before-restore-{stamp}")
        dest.rename(kept)
    for side in ("-wal", "-shm"):  # a stale WAL must not be replayed onto the copy
        w = dest.with_name(dest.name + side)
        if w.exists():
            w.rename((kept or dest).with_name((kept or dest).name + side + ".old"))
    tmp.rename(dest)
    return kept
