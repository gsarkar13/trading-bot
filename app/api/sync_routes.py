"""Laptop sync endpoints (D121), on the always-on service only. Sync key required
(header `X-Sync-Token`); without a key configured they answer 404.

  GET  /api/sync/manifest            files offered, sizes, per-block hashes of the databases
  GET  /api/sync/block?name=&i=      one 4 MiB block of a database
  GET  /api/sync/file?name=          a whole archive day file
  POST /api/sync/report?name=        a Lab report made on the laptop (shows in the app)
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, Response

from app.research import sync as sy


def register_sync(app: FastAPI, reports: Path, data: Path = sy.DATA) -> None:
    token_file = data / "sync_token.json"

    def check(request: Request) -> None:
        if not token_file.exists():
            raise HTTPException(404, "laptop sync is not set up (sudo algo-tool sync_token)")
        if not sy.token_ok(request.headers.get("x-sync-token"), token_file):
            raise HTTPException(401, "wrong sync key")

    @app.get("/api/sync/manifest")
    async def manifest(request: Request) -> list[dict[str, Any]]:
        check(request)
        return await asyncio.to_thread(sy.manifest, data)

    @app.get("/api/sync/block")
    async def block(name: str, i: int, request: Request) -> Response:
        check(request)
        b = await asyncio.to_thread(sy.read_block, name, i, data)
        if b is None:
            raise HTTPException(404, "no such file")
        return Response(b, media_type="application/octet-stream")

    @app.get("/api/sync/file")
    async def file(name: str, request: Request) -> FileResponse:
        check(request)
        p = sy.offered(data).get(name)
        if p is None or not name.startswith("archive/"):
            raise HTTPException(404, "no such file")
        return FileResponse(p, media_type="application/gzip")

    @app.post("/api/sync/report")
    async def report(name: str, request: Request) -> dict[str, Any]:
        check(request)
        body = await request.body()
        try:
            p = sy.save_report(name, body, reports)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        return {"saved": p.name, "bytes": len(body)}
