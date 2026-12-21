from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from alembic.config import Config
from sqlalchemy import Engine

from alembic import command
from app.config.loader import HOST_FILE_ENV, REPO_ROOT
from app.db.session import make_engine


@pytest.fixture(autouse=True)
def _no_host_config(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Tests never read this machine's config/host.yaml (the server's says execution)."""
    missing = tmp_path_factory.getbasetemp() / "no-host.yaml"
    monkeypatch.setenv(HOST_FILE_ENV, str(missing))


@pytest.fixture
def migrated_engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Engine]:
    url = f"sqlite:///{tmp_path / 'test.db'}"
    monkeypatch.setenv("ALGO_DB_URL", url)
    cfg = Config(str(REPO_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(REPO_ROOT / "alembic"))
    command.upgrade(cfg, "head")
    engine = make_engine(url)
    yield engine
    engine.dispose()
