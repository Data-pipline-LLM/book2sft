"""Run the Tracker outbox relay process."""

import asyncio
import logging
import os

import asyncpg

from .outbox import relay_once
from .rabbit import connect, declare


async def run():
    pool = await asyncpg.create_pool(os.environ["TRACKER_DATABASE_URL"])
    connection, channel = await connect(os.environ["RABBITMQ_URL"])
    try:
        await declare(channel)
        while True:
            try:
                delivered = await relay_once(pool, channel)
            except Exception:
                logging.exception("tracker outbox relay failed")
                await asyncio.sleep(5)
            else:
                if not delivered:
                    await asyncio.sleep(1)
    finally:
        await connection.close()
        await pool.close()


if __name__ == "__main__":
    asyncio.run(run())
