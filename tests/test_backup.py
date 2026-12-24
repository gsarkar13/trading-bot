"""Off-server essentials backups and restore (D161)."""

from __future__ import annotations

import datetime as dt
import gzip
import sqlite3
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from app.db.models import Candle
from app.db.seed import sync_strategies_table
from app.research import backup as bk
from app.tools import backup_copy, restore_db

NOW = dt.datetime(2026, 12, 22, 12, 0, tzinfo=dt.UTC)


def db_file(engine: Engine) -> Path:
    return Path(str(engine.url.database))  # str(url) percent-encodes Windows paths


def seeded(engine: Engine) -> Path:
    with Session(engine) as s:
        sync_strategies_table(s, NOW)
        for i in range(50):
            s.add(
                Candle(
                    instrument_key="INDEX|NIFTY",
                    timeframe="1m",
                    ts=NOW + dt.timedelta(minutes=i),
                    open=Decimal(1),
                    high=Decimal(1),
                    low=Decimal(1),
                    close=Decimal(1),
                    source="test",
                )
            )
        s.commit()
    return db_file(engine)


def count(path: Path, table: str) -> int:
    db = sqlite3.connect(path)
    try:
        return int(db.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0])  # noqa: S608
    finally:
        db.close()


def test_essentials_keep_settings_and_drop_market_data(
    migrated_engine: Engine, tmp_path: Path
) -> None:
    src = seeded(migrated_engine)
    strategies = count(src, "strategies")
    m = bk.essentials(src, tmp_path / "b", dt.date(2026, 12, 22))
    out = Path(m["file"])
    assert out.name == "platform-essentials-2026-12-22.db.gz"
    assert m["rows"]["strategies"] == strategies > 0 and "candles" not in m["rows"]
    plain = tmp_path / "plain.db"
    plain.write_bytes(gzip.decompress(out.read_bytes()))
    assert count(plain, "candles") == 0 and count(plain, "strategies") == strategies
    assert count(src, "candles") == 50  # the source is only read
    assert (tmp_path / "b" / "platform-essentials-2026-12-22.json").exists()


def test_only_the_newest_copies_are_kept(migrated_engine: Engine, tmp_path: Path) -> None:
    src = seeded(migrated_engine)
    d = tmp_path / "b"
    for day in range(1, 6):
        m = bk.essentials(src, d, dt.date(2026, 12, day), keep=3)
    assert m["removed"] == ["platform-essentials-2026-12-02.db.gz"]
    assert sorted(p.name for p in d.glob("*.db.gz")) == [
        f"platform-essentials-2026-12-0{i}.db.gz" for i in (3, 4, 5)
    ]
    assert len(list(d.glob("*.json"))) == 3


def test_restore_checks_first_and_keeps_the_old_database(
    migrated_engine: Engine, tmp_path: Path
) -> None:
    src = seeded(migrated_engine)
    m = bk.essentials(src, tmp_path / "b", dt.date(2026, 12, 22))
    dest = tmp_path / "data" / "platform.db"
    dest.parent.mkdir()
    dest.write_bytes(b"old database")
    kept = bk.restore(Path(m["file"]), dest)
    assert kept is not None and kept.read_bytes() == b"old database"
    assert count(dest, "strategies") > 0
    bad = tmp_path / "bad.db.gz"
    bad.write_bytes(gzip.compress(b"not a database at all" * 100))
    before = dest.read_bytes()
    with pytest.raises(RuntimeError, match="damaged"):
        bk.restore(bad, dest)
    assert dest.read_bytes() == before  # nothing changed


def test_backup_folder_from_flag_env_or_dotenv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ALGO_BACKUP_DIR", raising=False)
    env = tmp_path / ".env"
    env.write_text('ALGO_BACKUP_DIR="D:/OneDrive/AlgoBackups"\n')
    assert backup_copy.backup_dir(None, env) == Path("D:/OneDrive/AlgoBackups")
    monkeypatch.setenv("ALGO_BACKUP_DIR", str(tmp_path / "x"))
    assert backup_copy.backup_dir(None, env) == tmp_path / "x"
    assert backup_copy.backup_dir(str(tmp_path / "y"), env) == tmp_path / "y"
    monkeypatch.delenv("ALGO_BACKUP_DIR")
    assert backup_copy.backup_dir(None, tmp_path / "none") == Path.home() / "AlgoBackups"


def test_tools_end_to_end(
    migrated_engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = seeded(migrated_engine)
    out = tmp_path / "b"
    assert backup_copy.main(["--src", str(src), "--to", str(out)]) == 0
    copy = next(out.glob("*.db.gz"))
    monkeypatch.chdir(tmp_path)
    assert restore_db.main([str(copy)]) == 0
    assert count(tmp_path / "data" / "platform.db", "strategies") > 0
    assert restore_db.main([str(tmp_path / "missing.db.gz")]) == 1
