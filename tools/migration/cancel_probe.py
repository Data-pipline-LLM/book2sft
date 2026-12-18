"""Probe late create delivery after a Rabbit-owned cancellation."""

import asyncio
import os
import uuid

import asyncpg
from sqlalchemy import select

from backend.ops.db import Database
from backend.ops.schema import tracker_outbox
from backend.ops.store import Store
from packages.contracts import Envelope
from tracker.commands import apply_cancel, apply_create, sweep_cancel


async def main():
    if os.getenv("CANCEL_PROBE_DISPOSABLE") != "1":
        raise RuntimeError("probe writes test state; set CANCEL_PROBE_DISPOSABLE=1")
    db = Database(os.environ["OPS_DATABASE_URL"])
    pool = await asyncpg.create_pool(os.environ["TRACKER_DATABASE_URL"])
    jid = None
    try:
        await db.migrate()
        store = Store(db)
        jid = await store.create(
            "Cancel probe",
            {
                "input_type": "pdf",
                "input_object": {"key": "a" * 32 + "/" + "b" * 64, "sha256": "b" * 64},
            },
            "probe",
            "operator",
            "probe-" + uuid.uuid4().hex,
        )
        await store.command(
            jid, "cancel", "probe", "operator", "cancel-" + uuid.uuid4().hex
        )
        async with pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO ops_stages(job_id,name,status,snapshot,lease,updated) "
                "VALUES($1,$2,$3,$4,$5,$6)",
                jid,
                "ocr",
                "running",
                "{}",
                "old-lease",
                0.0,
            )
        async with db.transaction() as conn:
            bodies = (await conn.execute(select(tracker_outbox.c.body))).scalars().all()
        events = {item.event_type: item for item in map(Envelope.from_json, bodies)}
        assert not await apply_cancel(pool, events["command.cancel"])
        assert await sweep_cancel(pool) == 0
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE ops_stages SET status='cancelled' WHERE job_id=$1", jid
            )
        assert await sweep_cancel(pool) == 1
        assert not await apply_create(pool, events["command.create"])
        async with pool.acquire() as conn:
            assert (
                await conn.fetchval("SELECT status FROM ops_jobs WHERE id=$1", jid)
                == "cancelled"
            )
            assert (
                await conn.fetchval(
                    "SELECT count(*) FROM tracker_outbox WHERE routing_key='q.ocr'"
                )
                == 0
            )
        print("Cancel waits for active stage, then rejects late create task: passed")
    finally:
        if jid:
            async with pool.acquire() as conn:
                async with conn.transaction():
                    bid = await conn.fetchval(
                        "SELECT book_id FROM ops_jobs WHERE id=$1", jid
                    )
                    await conn.execute(
                        "DELETE FROM tracker_outbox WHERE id IN "
                        "(SELECT id FROM ops_commands WHERE job_id=$1)",
                        jid,
                    )
                    await conn.execute("DELETE FROM ops_events WHERE job_id=$1", jid)
                    await conn.execute("DELETE FROM ops_stages WHERE job_id=$1", jid)
                    await conn.execute("DELETE FROM ops_commands WHERE job_id=$1", jid)
                    await conn.execute(
                        "DELETE FROM ops_job_owners WHERE job_id=$1", jid
                    )
                    await conn.execute("DELETE FROM ops_jobs WHERE id=$1", jid)
                    await conn.execute("DELETE FROM ops_books WHERE id=$1", bid)
                    await conn.execute("DELETE FROM ops_audit WHERE target=$1", jid)
        await pool.close()
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
