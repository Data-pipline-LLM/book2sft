"""Apply Tracker-only additive migrations before starting services."""

import asyncio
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
        for path in migrations:
            await connection.execute(path.read_text())
    finally:
        await connection.close()


if __name__ == "__main__":
    asyncio.run(run())
