"""Apply Tracker-only additive migrations before starting services."""

import asyncio
import os
from pathlib import Path

import asyncpg


async def run():
    connection = await asyncpg.connect(os.environ["TRACKER_DATABASE_URL"])
    try:
        for path in sorted(Path("/app/migrations").glob("*.sql")):
            await connection.execute(path.read_text())
    finally:
        await connection.close()


if __name__ == "__main__":
    asyncio.run(run())
