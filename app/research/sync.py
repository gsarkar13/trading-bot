"""Laptop research node (D121): the server offers read-only copies of its data, the laptop
pulls only the 4 MiB blocks that changed, and pushes its Lab reports back.

Offered files (always consistent copies, never a database while it is written):
  platform.db        the newest nightly backup (data/backups/platform-YYYYMMDD.db)
  options_dhan.db    a daily snapshot of the 5-year option history (data/sync/)
  options_next_live.db  next week's contract recorded after each close (D154)
  archive/...        per-second and raw-tick day files (never change once written)

Access needs the sync key from `algo-tool sync_token` (only its SHA-256 is stored).
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
from pathlib import Path
from typing import Any

BLOCK = 4 * 1024 * 1024
DATA = Path("data")
TOKEN_FILE = DATA / "sync_token.json"
HASHES = DATA / "sync" / "hashes.json"
SNAPSHOT = DATA / "sync" / "options_dhan.db"
NEXT_LIVE_SNAPSHOT = DATA / "sync" / "options_next_live.db"  # D154
REPORT_NAME = re.compile(r"^lab_[A-Za-z0-9_.-]{1,80}\.(xlsx|json|html)$")
MAX_REPORT = 50 * 1024 * 1024


# ------------------------------------------------------------------ the key
def new_token(path: Path = TOKEN_FILE) -> str:
    tok = secrets.token_urlsafe(32)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"sha256": hashlib.sha256(tok.encode()).hexdigest()}), "utf-8")
    with contextlib.suppress(OSError):
        path.chmod(0o600)
    return tok


def token_ok(tok: str | None, path: Path = TOKEN_FILE) -> bool:
    if not tok:
        return False
    try:
        want = json.loads(path.read_text("utf-8"))["sha256"]
    except (OSError, ValueError, KeyError):
        return False
    return hmac.compare_digest(hashlib.sha256(tok.encode()).hexdigest(), str(want))


# ------------------------------------------------------------------ what is offered
def offered(data: Path = DATA) -> dict[str, Path]:
    out: dict[str, Path] = {}
    backups = sorted((data / "backups").glob("platform-*.db"))
    if backups:
        out["platform.db"] = backups[-1]
    snap = data / "sync" / "options_dhan.db"
    if snap.exists():
        out["options_dhan.db"] = snap
    nxt = data / "sync" / "options_next_live.db"  # next week's contract, recorded (D154)
    if nxt.exists():
        out["options_next_live.db"] = nxt
    arch = data / "archive"
    for kind in ("sec", "raw"):
        for p in sorted((arch / kind).glob("*/*.csv.gz")) if (arch / kind).exists() else []:
            out[f"archive/{kind}/{p.parent.name}/{p.name}"] = p
    return out


def block_hashes(path: Path) -> list[str]:
    out = []
    with path.open("rb") as f:
        while chunk := f.read(BLOCK):
            out.append(hashlib.sha1(chunk, usedforsecurity=False).hexdigest())
    return out


def block_hashes_of(b: bytes) -> list[str]:
    return [
        hashlib.sha1(b[i : i + BLOCK], usedforsecurity=False).hexdigest()
        for i in range(0, len(b), BLOCK)
    ]


def manifest(data: Path = DATA) -> list[dict[str, Any]]:
    """Every offered file with its size; the databases also with per-block hashes
    (cached by size and modification time)."""
    cache_p = data / "sync" / "hashes.json"
    try:
        cache = json.loads(cache_p.read_text("utf-8"))
    except (OSError, ValueError):
        cache = {}
    out, changed = [], False
    for name, p in offered(data).items():
        st = p.stat()
        row: dict[str, Any] = {"name": name, "size": st.st_size, "mtime": int(st.st_mtime)}
        if name.endswith(".db"):
            key = f"{p}|{st.st_size}|{int(st.st_mtime)}"
            if cache.get(name, {}).get("key") != key:
                cache[name] = {"key": key, "hashes": block_hashes(p)}
                changed = True
            row.update(block=BLOCK, hashes=cache[name]["hashes"])
        out.append(row)
    if changed:
        cache_p.parent.mkdir(parents=True, exist_ok=True)
        cache_p.write_text(json.dumps(cache), "utf-8")
    return out


def read_block(name: str, i: int, data: Path = DATA) -> bytes | None:
    p = offered(data).get(name)
    if p is None or i < 0:
        return None
    with p.open("rb") as f:
        f.seek(i * BLOCK)
        return f.read(BLOCK)


def snapshot_options(src: Path, dest: Path = SNAPSHOT) -> Path | None:
    """A consistent copy of the option history for the laptop (SQLite backup API)."""
    if not src.exists():
        return None
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    a, b = sqlite3.connect(src), sqlite3.connect(part)
    try:
        a.backup(b)
    finally:
        b.close()
        a.close()
    part.replace(dest)
    return dest


def save_report(name: str, body: bytes, reports: Path) -> Path:
    if not REPORT_NAME.match(name) or len(body) > MAX_REPORT:
        raise ValueError("bad report name or size")
    reports.mkdir(parents=True, exist_ok=True)
    p = reports / name
    p.write_bytes(body)
    return p


# ------------------------------------------------------------------ laptop side
def _stamp(path: Path) -> list[int]:
    st = path.stat()
    return [st.st_size, st.st_mtime_ns]


def _cache_file(local: Path) -> Path:
    return local.parent / "sync" / "local_hashes.json"


def local_hashes(path: Path) -> list[str]:
    """Block hashes of the laptop's copy. Remembered with the file's size and modified
    time (D153), so an unchanged multi-GB file is not read again every night; read in
    full when the file changed by any other means or the last sync did not finish."""
    if not path.exists():
        return []
    cache_p = _cache_file(path)
    marker = path.with_name(path.name + ".syncing")
    if not marker.exists():
        try:
            got = json.loads(cache_p.read_text("utf-8")).get(path.name)
        except (OSError, ValueError):
            got = None
        if got and got.get("stamp") == _stamp(path):
            return list(got["hashes"])
    return block_hashes(path)


def _remember(path: Path, hashes: list[str]) -> None:
    cache_p = _cache_file(path)
    try:
        cache = json.loads(cache_p.read_text("utf-8"))
    except (OSError, ValueError):
        cache = {}
    cache[path.name] = {"stamp": _stamp(path), "hashes": hashes}
    cache_p.parent.mkdir(parents=True, exist_ok=True)
    tmp = cache_p.with_suffix(".tmp")
    tmp.write_text(json.dumps(cache), "utf-8")
    tmp.replace(cache_p)


def apply_blocks(
    local: Path,
    size: int,
    remote: list[str],
    fetch: Any,
) -> int:
    """Bring `local` to the remote file, fetching only blocks that differ. Returns the
    number of blocks downloaded. Every fetched block's hash is checked before it is
    written, so the result equals the server's file block for block.

    Changed blocks are written in place (D153: no nightly multi-GB copy). A marker file
    exists while that happens; if the run is cut off, the next one re-reads the whole
    file and fixes whatever differs."""
    mine = local_hashes(local)
    if len(mine) == len(remote) and mine == remote and local.stat().st_size == size:
        _remember(local, remote)
        return 0
    need = [i for i, h in enumerate(remote) if i >= len(mine) or mine[i] != h]
    local.parent.mkdir(parents=True, exist_ok=True)
    marker = local.with_name(local.name + ".syncing")
    marker.write_text("sync in progress", "utf-8")
    if not local.exists():
        local.write_bytes(b"")
    with local.open("r+b") as f:
        for i in need:
            data = fetch(i)
            if hashlib.sha1(data, usedforsecurity=False).hexdigest() != remote[i]:
                raise ValueError(f"block {i} of {local.name} arrived damaged")
            f.seek(i * BLOCK)
            f.write(data)
        f.truncate(size)
        f.flush()
        os.fsync(f.fileno())
    _remember(local, remote)
    marker.unlink()
    return len(need)


def _copy(a: Path, b: Path) -> None:
    import shutil

    shutil.copyfile(a, b)
