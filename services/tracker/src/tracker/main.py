"""Run the Tracker outbox relay process."""

import asyncio
import logging
import os

import asyncpg
import boto3

from .outbox import relay_once
from .commands import consume, sweep_cancel
from .events import consume as consume_events
from .rabbit import connect, declare


async def run():
    bucket = os.environ["OPS_S3_BUCKET"]
    objects = boto3.client("s3", endpoint_url=os.getenv("OPS_S3_ENDPOINT") or None)
    pool = await asyncpg.create_pool(os.environ["TRACKER_DATABASE_URL"])
    connection, channel = await connect(os.environ["RABBITMQ_URL"])
    try:
        await declare(channel)

        async def relay_loop():
            while True:
                try:
                    delivered = await relay_once(pool, channel)
                except Exception:
                    logging.exception("tracker outbox relay failed")
                    await asyncio.sleep(5)
                else:
                    await sweep_cancel(pool)
                    if not delivered:
                        await asyncio.sleep(1)

        await asyncio.gather(
            relay_loop(),
            consume(pool, channel),
            consume_events(pool, channel, objects, bucket),
        )
    finally:
        await connection.close()
        await pool.close()


if __name__ == "__main__":
    asyncio.run(run())
