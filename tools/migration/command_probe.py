"""Probe a Rabbit-owned job through the existing Store and Tracker relay."""

import asyncio
import os
import uuid

import aio_pika
from sqlalchemy import select

from backend.ops.db import Database
from backend.ops.schema import tracker_outbox
from backend.ops.store import Store
from packages.contracts import Envelope
from tracker.rabbit import connect


async def main():
    if os.getenv("COMMAND_PROBE_DISPOSABLE") != "1":
        raise RuntimeError("probe writes test state; set COMMAND_PROBE_DISPOSABLE=1")
    db = Database(os.environ["OPS_DATABASE_URL"])
    broker, channel = await connect(os.environ["RABBITMQ_URL"])
    key = "probe-" + uuid.uuid4().hex
    jid = None
    try:
        await db.migrate()
        jid = await Store(db).create("Rabbit probe", {}, "probe", "operator", key)
        queue = await channel.get_queue("q.commands")
        message = None
        for _ in range(50):
            try:
                message = await queue.get()
                break
            except aio_pika.exceptions.QueueEmpty:
                await asyncio.sleep(0.1)
        assert message is not None, "Tracker did not relay command within five seconds"
        command = Envelope.from_json(message.body)
        assert (command.event_type, command.job_id, command.epoch) == (
            "command.create",
            jid,
            1,
        )
        await message.ack()
        async with db.transaction() as conn:
            delivered = (
                await conn.execute(
                    select(tracker_outbox.c.delivered_at).where(
                        tracker_outbox.c.id == command.event_id
                    )
                )
            ).scalar_one()
        assert delivered is not None
        print(
            "Rabbit-owned Store.create -> transactional outbox -> Tracker -> q.commands: passed"
        )
    finally:
        if jid:
            async with db.transaction() as conn:
                from sqlalchemy import text

                book_id = (
                    await conn.execute(
                        text("SELECT book_id FROM ops_jobs WHERE id=:value"),
                        {"value": jid},
                    )
                ).scalar_one()
                await conn.execute(
                    text(
                        "DELETE FROM tracker_outbox WHERE id IN "
                        "(SELECT id FROM ops_commands WHERE job_id=:value)"
                    ),
                    {"value": jid},
                )
                await conn.execute(
                    text("DELETE FROM ops_commands WHERE job_id=:value"), {"value": jid}
                )
                await conn.execute(
                    text("DELETE FROM ops_job_owners WHERE job_id=:value"),
                    {"value": jid},
                )
                await conn.execute(
                    text("DELETE FROM ops_jobs WHERE id=:value"), {"value": jid}
                )
                await conn.execute(
                    text("DELETE FROM ops_books WHERE id=:value"), {"value": book_id}
                )
                await conn.execute(
                    text("DELETE FROM ops_audit WHERE target=:value"), {"value": jid}
                )
        await broker.close()
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
