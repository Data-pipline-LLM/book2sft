"""Exercise Rabbit pause/resume at an expired stage boundary."""

import asyncio
import os
import time
import uuid

import asyncpg
from sqlalchemy import text

from backend.ops.db import Database
from backend.ops.store import Store
from packages.contracts import Envelope
from tracker.claims import claim, heartbeat
from tracker.commands import apply_create, apply_pause, apply_resume, sweep_pause
from tracker.sweeper import sweep_expired


async def command_event(pool, jid, kind):
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT body FROM tracker_outbox WHERE routing_key='q.commands'"
        )
    return next(
        event
        for row in rows
        if (event := Envelope.from_json(row["body"])).job_id == jid
        and event.event_type == "command." + kind
    )


async def main():
    if os.getenv("PAUSE_PROBE_DISPOSABLE") != "1":
        raise RuntimeError("set PAUSE_PROBE_DISPOSABLE=1 for disposable database")
    db = Database(os.environ["OPS_DATABASE_URL"])
    pool = await asyncpg.create_pool(os.environ["TRACKER_DATABASE_URL"])
    jid = None
    try:
        jid = await Store(db).create(
            "Pause probe",
            {
                "input_type": "ocr_json",
                "filename": "ocr.json",
                "input_object": {
                    "key": "a" * 32 + "/" + "b" * 64,
                    "sha256": "b" * 64,
                    "size": 1,
                },
            },
            "probe",
            "operator",
            "pause-" + uuid.uuid4().hex,
        )
        assert await apply_create(pool, await command_event(pool, jid, "create"))
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT body FROM tracker_outbox WHERE routing_key='q.chunker'"
            )
        task = next(
            event
            for row in rows
            if (event := Envelope.from_json(row["body"])).job_id == jid
        )
        lease = await claim(pool, task)
        assert lease
        await Store(db).command(
            jid, "pause", "probe", "operator", "pause-" + uuid.uuid4().hex
        )
        pause = await command_event(pool, jid, "pause")
        assert await heartbeat(pool, task, lease)
        assert not await apply_pause(pool, pause)
        assert await sweep_expired(pool, now=time.time() + 121) == 1
        assert await sweep_pause(pool) == 1
        assert (await Store(db).get(jid))["status"] == "paused"
        await Store(db).command(
            jid, "resume", "probe", "operator", "resume-" + uuid.uuid4().hex
        )
        assert await apply_resume(pool, await command_event(pool, jid, "resume"))
        assert (await Store(db).get(jid))["status"] == "running"
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT body FROM tracker_outbox WHERE routing_key='q.chunker'"
            )
        tasks = [
            event
            for row in rows
            if (event := Envelope.from_json(row["body"])).job_id == jid
        ]
        assert len(tasks) == 2 and tasks[0].event_id != tasks[1].event_id
        assert await claim(pool, tasks[-1])
        print(
            "Pause waits for active lease; expiry settles; resume requeues stage: passed"
        )
    finally:
        if jid:
            async with db.transaction() as conn:
                bid = (
                    await conn.execute(
                        text("SELECT book_id FROM ops_jobs WHERE id=:id"), {"id": jid}
                    )
                ).scalar_one()
                rows = (
                    await conn.execute(text("SELECT id,body FROM tracker_outbox"))
                ).all()
                for row in rows:
                    if Envelope.from_json(row.body).job_id == jid:
                        await conn.execute(
                            text("DELETE FROM tracker_outbox WHERE id=:id"),
                            {"id": row.id},
                        )
                for table in (
                    "ops_stages",
                    "ops_events",
                    "ops_commands",
                    "ops_job_owners",
                ):
                    await conn.execute(
                        text(f"DELETE FROM {table} WHERE job_id=:id"), {"id": jid}
                    )
                await conn.execute(
                    text("DELETE FROM ops_jobs WHERE id=:id"), {"id": jid}
                )
                await conn.execute(
                    text("DELETE FROM ops_books WHERE id=:id"), {"id": bid}
                )
                await conn.execute(
                    text("DELETE FROM ops_audit WHERE target=:id"), {"id": jid}
                )
        await pool.close()
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
