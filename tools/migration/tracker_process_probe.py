"""Probe a running Tracker relay on a disposable local stack."""

import asyncio
import os
import uuid

import asyncpg
from tracker.rabbit import connect


async def main():
    if os.getenv("TRACKER_PROBE_DISPOSABLE") != "1":
        raise RuntimeError("probe writes test state; set TRACKER_PROBE_DISPOSABLE=1")
    event_id = "probe-" + uuid.uuid4().hex
    body = ('{"event_id":"' + event_id + '"}').encode()
    db = await asyncpg.connect(os.environ["TRACKER_DATABASE_URL"])
    broker, channel = await connect(os.environ["RABBITMQ_URL"])
    try:
        await db.execute(
            "INSERT INTO tracker_outbox(id,routing_key,body) VALUES($1,$2,$3)",
            event_id,
            "q.events",
            body,
        )
        for _ in range(50):
            if (
                await db.fetchval(
                    "SELECT delivered_at FROM tracker_outbox WHERE id=$1", event_id
                )
                is not None
            ):
                break
            await asyncio.sleep(0.1)
        else:
            raise AssertionError("Tracker process did not relay within five seconds")
        queue = await channel.get_queue("q.events")
        message = await queue.get(timeout=5)
        assert message.body == body
        await message.ack()
        print("Tracker container relayed PostgreSQL outbox to RabbitMQ: passed")
    finally:
        await db.execute("DELETE FROM tracker_outbox WHERE id=$1", event_id)
        await broker.close()
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
