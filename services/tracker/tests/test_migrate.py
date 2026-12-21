import asyncio
import importlib
import sqlite3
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


def test_tracker_migration_records_hash_and_rejects_drift(monkeypatch, tmp_path):
    migrate = importlib.import_module("tracker.migrate")
    migration = tmp_path / "001_example.sql"
    migration.write_text("CREATE TABLE example (id integer);")
    monkeypatch.setenv("TRACKER_MIGRATIONS_DIR", str(tmp_path))
    monkeypatch.setenv("TRACKER_DATABASE_URL", "postgresql://test")

    class Connection:
        def __init__(self):
            self.applied = {}
            self.executed = []

        def transaction(self):
            return self

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def execute(self, sql, *args):
            self.executed.append(sql)
            if sql.startswith("INSERT INTO tracker_schema_migrations"):
                self.applied[args[0]] = args[1]

        async def fetch(self, _):
            return list(self.applied.items())

        async def close(self):
            pass

    connection = Connection()

    async def connect(_):
        return connection

    monkeypatch.setattr(migrate.asyncpg, "connect", connect, raising=False)
    asyncio.run(migrate.run())
    assert connection.applied["001_example.sql"]
    assert connection.executed.count(migration.read_text()) == 1
    asyncio.run(migrate.run())
    assert connection.executed.count(migration.read_text()) == 1
    migration.write_text("CREATE TABLE example (id bigint);")
    with pytest.raises(RuntimeError, match="migration changed"):
        asyncio.run(migrate.run())
    connection.applied["999_unknown.sql"] = "0" * 64
    with pytest.raises(RuntimeError, match="unknown Tracker migrations"):
        asyncio.run(migrate.run())


def test_sft_stage_backfill_uses_first_real_attempt():
    db = sqlite3.connect(":memory:")
    db.executescript(
        "CREATE TABLE ops_stages(job_id text, name text, status text, started real, ended real);"
        "CREATE TABLE ops_attempts(job_id text, started real);"
        "INSERT INTO ops_stages VALUES('job','sft','completed',100,100);"
        "INSERT INTO ops_stages VALUES('other','sft','completed',50,100);"
        "INSERT INTO ops_attempts VALUES('job',20);"
        "INSERT INTO ops_attempts VALUES('job',10);"
        "INSERT INTO ops_attempts VALUES('other',30);"
    )
    migration = Path(__file__).resolve().parents[1] / "migrations/003_sft_stage_started.sql"
    db.executescript(migration.read_text())
    assert db.execute("SELECT started,ended FROM ops_stages WHERE job_id='job'").fetchone() == (10, 100)
    assert db.execute("SELECT started,ended FROM ops_stages WHERE job_id='other'").fetchone() == (50, 100)
