import asyncio
import importlib
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))


def test_tracker_migration_refuses_missing_sql(monkeypatch, tmp_path):
    monkeypatch.setitem(sys.modules, "asyncpg", SimpleNamespace())
    migrate = importlib.import_module("tracker.migrate")
    monkeypatch.setenv("TRACKER_MIGRATIONS_DIR", str(tmp_path))
    with pytest.raises(RuntimeError, match="missing"):
        asyncio.run(migrate.run())
