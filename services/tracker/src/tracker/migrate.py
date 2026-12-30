"""Apply Tracker-only additive migrations before starting services."""

import asyncio
import hashlib
import os
from pathlib import Path

import asyncpg


async def run():
    migrations = sorted(
        Path(os.getenv("TRACKER_MIGRATIONS_DIR", "/app/migrations")).glob("*.sql")
    )
    if not migrations:
        raise RuntimeError("Tracker migration files are missing")
    connection = await asyncpg.connect(os.environ["TRACKER_DATABASE_URL"])
    try:
        async with connection.transaction():
            await connection.execute("SELECT pg_advisory_xact_lock(2074251202)")
            await connection.execute(
                "CREATE TABLE IF NOT EXISTS tracker_schema_migrations "
                "(name text PRIMARY KEY, sha256 text NOT NULL, applied_at timestamptz NOT NULL DEFAULT now())"
            )
            applied = dict(
                await connection.fetch("SELECT name, sha256 FROM tracker_schema_migrations")
            )
            unknown = set(applied) - {path.name for path in migrations}
            if unknown:
                raise RuntimeError(f"unknown Tracker migrations: {sorted(unknown)}")
            for path in migrations:
                source = path.read_bytes()
                digest = hashlib.sha256(source).hexdigest()
                if path.name in applied:
                    if applied[path.name] != digest:
                        raise RuntimeError(f"Tracker migration changed: {path.name}")
                    continue
                await connection.execute(source.decode("utf-8"))
                await connection.execute(
                    "INSERT INTO tracker_schema_migrations(name,sha256) VALUES($1,$2)",
                    path.name,
                    digest,
                )
    finally:
        await connection.close()


if __name__ == "__main__":
    asyncio.run(run())
