"""Probe Rabbit command admission and first-stage scheduling on local infra."""

import asyncio
import os
import uuid

import asyncpg
import aio_pika
from sqlalchemy import select

from backend.ops.db import Database
from backend.ops.schema import tracker_outbox
from backend.ops.store import Store
from packages.contracts import Envelope
from tracker.commands import apply_create
from tracker.outbox import relay_once
from tracker.rabbit import connect, declare


async def main():
    if os.getenv("SCHEDULE_PROBE_DISPOSABLE") != "1":
        raise RuntimeError("probe writes test state; set SCHEDULE_PROBE_DISPOSABLE=1")
    db = Database(os.environ["OPS_DATABASE_URL"])
    pool = await asyncpg.create_pool(os.environ["TRACKER_DATABASE_URL"])
    broker, channel = await connect(os.environ["RABBITMQ_URL"])
    jid = None
    task_id = None
    external = os.getenv("SCHEDULE_PROBE_EXTERNAL") == "1"
    try:
        await db.migrate()
        config = {
            "input_type": "pdf",
            "filename": "probe.pdf",
            "input_object": {"key": "a" * 32 + "/" + "b" * 64, "sha256": "b" * 64},
        }
        jid = await Store(db).create(
            "Schedule probe", config, "probe", "operator", "probe-" + uuid.uuid4().hex
        )
        async with db.transaction() as conn:
            body = (
                await conn.execute(
                    select(tracker_outbox.c.body).where(
                        tracker_outbox.c.routing_key == "q.commands"
                    )
                )
            ).scalar_one()
        event = Envelope.from_json(body)
        if not external:
            assert await apply_create(pool, event)
            assert not await apply_create(pool, event)
            await declare(channel)
            assert await relay_once(pool, channel) == 2
        queue = await channel.get_queue("q.ocr")
        message = None
        for _ in range(50):
            try:
                message = await queue.get()
                break
            except aio_pika.exceptions.QueueEmpty:
                await asyncio.sleep(0.1)
        assert message is not None, "OCR task did not arrive within five seconds"
        task = Envelope.from_json(message.body)
        assert (task.event_type, task.job_id, task.epoch) == ("ocr.requested", jid, 1)
        await message.ack()
        async with pool.acquire() as conn:
            assert (
                await conn.fetchval("SELECT status FROM ops_jobs WHERE id=$1", jid)
                == "running"
            )
            assert (
                await conn.fetchval(
                    "SELECT count(*) FROM tracker_outbox " "WHERE routing_key='q.ocr'"
                )
                == 1
            )
            task_id = await conn.fetchval(
                "SELECT id FROM tracker_outbox WHERE routing_key='q.ocr'"
            )
        if not external:
            queue = await channel.get_queue("q.commands")
            command_message = await queue.get(timeout=5)
            assert Envelope.from_json(command_message.body).event_id == event.event_id
            await command_message.ack()
        print("Rabbit command admission, dedup and first OCR task: passed")
    finally:
        if jid:
            async with pool.acquire() as conn:
                async with conn.transaction():
                    bid = await conn.fetchval(
                        "SELECT book_id FROM ops_jobs WHERE id=$1", jid
                    )
                    await conn.execute(
                        "DELETE FROM tracker_outbox WHERE id IN "
                        "(SELECT id FROM ops_commands WHERE job_id=$1) OR id=$2",
                        jid,
                        task_id,
                    )
                    await conn.execute("DELETE FROM ops_events WHERE job_id=$1", jid)
                    await conn.execute("DELETE FROM ops_commands WHERE job_id=$1", jid)
                    await conn.execute(
                        "DELETE FROM ops_job_owners WHERE job_id=$1", jid
                    )
                    await conn.execute("DELETE FROM ops_jobs WHERE id=$1", jid)
                    await conn.execute("DELETE FROM ops_books WHERE id=$1", bid)
                    await conn.execute("DELETE FROM ops_audit WHERE target=$1", jid)
        await broker.close()
        await pool.close()
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
