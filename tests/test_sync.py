"""Laptop research node (D121): sync key, change-only block sync, report upload."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.sync_routes import register_sync
from app.research import sync as sy
from app.tools import sync_pull


def server(tmp_path: Path) -> tuple[TestClient, Path, str]:
    data, reports = tmp_path / "srv" / "data", tmp_path / "srv" / "reports"
    (data / "backups").mkdir(parents=True)
    (data / "archive" / "sec" / "2026").mkdir(parents=True)
    old = data / "backups" / "platform-20261210.db"
    old.write_bytes(b"old")
    db = data / "backups" / "platform-20261211.db"
    db.write_bytes(os.urandom(sy.BLOCK * 2 + 1000))
    (data / "archive" / "sec" / "2026" / "2026-12-14.csv.gz").write_bytes(b"gz-data")
    tok = sy.new_token(data / "sync_token.json")
    app = FastAPI()
    register_sync(app, reports, data)
    c = TestClient(app)
    c.headers["X-Sync-Token"] = tok
    return c, data, tok


def test_key_is_required_and_only_its_hash_is_kept(tmp_path: Path) -> None:
    c, data, tok = server(tmp_path)
    assert tok not in (data / "sync_token.json").read_text()
    bare = TestClient(c.app)
    assert bare.get("/api/sync/manifest").status_code == 401
    assert bare.get("/api/sync/manifest", headers={"X-Sync-Token": "x" * 43}).status_code == 401
    (data / "sync_token.json").unlink()
    assert c.get("/api/sync/manifest").status_code == 404  # not set up


def test_manifest_offers_the_newest_backup_and_archive_files(tmp_path: Path) -> None:
    c, _data, _ = server(tmp_path)
    man = {f["name"]: f for f in c.get("/api/sync/manifest").json()}
    assert set(man) == {"platform.db", "archive/sec/2026/2026-12-14.csv.gz"}
    assert (
        man["platform.db"]["size"] == sy.BLOCK * 2 + 1000 and len(man["platform.db"]["hashes"]) == 3
    )
    assert c.get("/api/sync/file", params={"name": "platform.db"}).status_code == 404
    assert c.get("/api/sync/block", params={"name": "../../etc/passwd", "i": 0}).status_code == 404


def test_pull_downloads_only_changed_blocks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    c, data, _ = server(tmp_path)
    lap = tmp_path / "laptop"
    lap.mkdir()
    monkeypatch.chdir(lap)
    monkeypatch.setattr(
        sync_pull,
        "LOCAL",
        {
            "platform.db": lap / "data" / "platform.db",
            "options_dhan.db": lap / "data" / "options_dhan.db",
        },
    )
    r1 = sync_pull.pull(c, log=lambda *_: None)
    src = data / "backups" / "platform-20261211.db"
    assert (lap / "data" / "platform.db").read_bytes() == src.read_bytes()
    assert r1["blocks"] == 3 and r1["files"] == 1
    assert (
        lap / "data" / "archive" / "sec" / "2026" / "2026-12-14.csv.gz"
    ).read_bytes() == b"gz-data"
    b = bytearray(src.read_bytes())
    b[sy.BLOCK + 5] ^= 0xFF  # one byte in the middle block changes, and the file grows
    b += b"tail"
    src.write_bytes(bytes(b))
    os.utime(src, (2_000_000_000, 2_000_000_000))
    r2 = sync_pull.pull(c, log=lambda *_: None)
    assert r2["blocks"] == 2 and r2["files"] == 0  # middle block + the last one
    assert (lap / "data" / "platform.db").read_bytes() == bytes(b)


def test_damaged_block_is_refused(tmp_path: Path) -> None:
    dest = tmp_path / "x.db"
    with pytest.raises(ValueError, match="damaged"):
        sy.apply_blocks(dest, 3, [sy.block_hashes_of(b"abc")[0]], lambda i: b"abd")


def test_reports_go_back_to_the_server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    c, _data, _ = server(tmp_path)
    rep = tmp_path / "laptop" / "reports"
    rep.mkdir(parents=True)
    (rep / "lab_20261212_x.xlsx").write_bytes(b"xlsx")
    (rep / "notes.txt").write_bytes(b"no")
    state = tmp_path / "laptop" / "pushed.json"
    assert sync_pull.push_reports(c, rep, state) == ["lab_20261212_x.xlsx"]
    assert (tmp_path / "srv" / "reports" / "lab_20261212_x.xlsx").read_bytes() == b"xlsx"
    assert sync_pull.push_reports(c, rep, state) == []  # not twice
    bad = c.post("/api/sync/report", params={"name": "../evil.xlsx"}, content=b"x")
    assert bad.status_code == 400


def test_local_paths_stay_inside_data() -> None:
    assert sync_pull.local_path("archive/sec/2026/a.csv.gz") == Path(
        "data/archive/sec/2026/a.csv.gz"
    )
    with pytest.raises(ValueError):
        sync_pull.local_path("archive/../../x")
    with pytest.raises(ValueError):
        sync_pull.local_path("other.db")


def test_gateway_keeps_sync_local() -> None:
    from app.api.gateway import forwarded

    assert not forwarded("/api/sync/manifest")


def test_unchanged_copy_is_not_read_again_and_a_cut_off_sync_repairs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D153: no nightly full copy or re-read when nothing changed; an interrupted run
    leaves a marker and the next run re-reads the file and fixes it."""
    blk = sy.BLOCK
    remote = bytes(range(256)) * (blk // 256) + b"x" * (blk // 2)  # 1.5 blocks
    hashes = sy.block_hashes_of(remote)
    dest = tmp_path / "data" / "options_dhan.db"

    def fetch(i: int) -> bytes:
        return remote[i * blk : (i + 1) * blk]

    assert sy.apply_blocks(dest, len(remote), hashes, fetch) == 2
    assert dest.read_bytes() == remote
    # second run: the remembered hashes are used, the file is not read at all
    monkeypatch.setattr(sy, "block_hashes", lambda p: pytest.fail("re-read"))
    assert sy.apply_blocks(dest, len(remote), hashes, fetch) == 0
    monkeypatch.undo()
    # a run cut off halfway: damaged bytes and the marker left behind
    with dest.open("r+b") as f:
        f.write(b"\0" * 10)
    dest.with_name(dest.name + ".syncing").write_text("x")
    assert sy.apply_blocks(dest, len(remote), hashes, fetch) == 1
    assert dest.read_bytes() == remote and not dest.with_name(dest.name + ".syncing").exists()
    # changed behind sync's back (size/time differ): read again, fixed
    with dest.open("r+b") as f:
        f.seek(blk)
        f.write(b"y")
    os.utime(dest, (1_000_000_000, 1_000_000_000))
    assert sy.apply_blocks(dest, len(remote), hashes, fetch) == 1
    assert dest.read_bytes() == remote
