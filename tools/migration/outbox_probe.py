"""Verify the Tracker relay on a disposable PostgreSQL/RabbitMQ stack."""

import asyncio
import os
import uuid
from pathlib import Path

import asyncpg

from tracker.outbox import relay_once
from tracker.rabbit import connect, declare


async def main():
    if os.getenv("OUTBOX_PROBE_DISPOSABLE") != "1":
        raise RuntimeError("probe writes test state; set OUTBOX_PROBE_DISPOSABLE=1")
    pool = await asyncpg.create_pool(os.environ["TRACKER_DATABASE_URL"])
    connection, channel = await connect(os.environ["RABBITMQ_URL"])
    event_id = "probe-" + uuid.uuid4().hex
    body = ('{"event_id":"' + event_id + '"}').encode()
    try:
        async with pool.acquire() as conn:
            await conn.execute(
                Path("services/tracker/migrations/001_outbox.sql").read_text()
            )
            await conn.execute(
                "INSERT INTO tracker_outbox(id,routing_key,body) VALUES($1,$2,$3)",
                event_id,
                "q.events",
                body,
            )
        await declare(channel)
        assert await relay_once(pool, channel) >= 1
        queue = await channel.get_queue("q.events")
        message = await queue.get(timeout=5)
        assert message.body == body
        await message.ack()
        async with pool.acquire() as conn:
            delivered = await conn.fetchval(
                "SELECT delivered_at FROM tracker_outbox WHERE id=$1", event_id
            )
            assert delivered is not None
            await conn.execute("DELETE FROM tracker_outbox WHERE id=$1", event_id)
        print("PostgreSQL outbox -> confirmed RabbitMQ event -> receipt: passed")
        invalid_id = "probe-" + uuid.uuid4().hex
        async with pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO tracker_outbox(id,routing_key,body) VALUES($1,$2,$3)",
                invalid_id,
                "q.invalid",
                body,
            )
        try:
            await relay_once(pool, channel)
        except ValueError:
            pass
        else:
            raise AssertionError("unroutable outbox row was marked delivered")
        async with pool.acquire() as conn:
            assert (
                await conn.fetchval(
                    "SELECT delivered_at FROM tracker_outbox WHERE id=$1", invalid_id
                )
                is None
            )
            await conn.execute("DELETE FROM tracker_outbox WHERE id=$1", invalid_id)
        print("Failed publication leaves outbox pending: passed")
    finally:
        await connection.close()
        await pool.close()


if __name__ == "__main__":
    asyncio.run(main())
