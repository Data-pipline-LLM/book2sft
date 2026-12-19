"""Run the Tracker outbox relay process."""

import asyncio
import logging
import os

import asyncpg
import boto3

from .outbox import relay_once
from .commands import consume, sweep_cancel, sweep_pause
from .events import consume as consume_events
from .rabbit import connect, declare
from .sweeper import sweep_expired


async def run():
    bucket = os.environ["OPS_S3_BUCKET"]
    objects = boto3.client("s3", endpoint_url=os.getenv("OPS_S3_ENDPOINT") or None)
    pool = await asyncpg.create_pool(os.environ["TRACKER_DATABASE_URL"])
    connection, channel = await connect(os.environ["RABBITMQ_URL"])
    try:
        await declare(channel)

        async def relay_loop():
            last_sweep = 0.0
            while True:
                try:
                    delivered = await relay_once(pool, channel)
                    await sweep_cancel(pool)
                    await sweep_pause(pool)
                    if asyncio.get_running_loop().time() - last_sweep >= 10:
                        await sweep_expired(pool)
                        last_sweep = asyncio.get_running_loop().time()
                except Exception:
                    logging.exception("tracker relay or sweep failed")
                    await asyncio.sleep(5)
                else:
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
