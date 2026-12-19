"""Verify three fenced Chunker failures before a Rabbit-owned job fails."""

import asyncio
import json
import os
import uuid

import asyncpg
from sqlalchemy import text

from backend.ops.db import Database
from backend.ops.store import Store
from packages.contracts import Envelope
from tracker.claims import claim
from tracker.commands import apply_create, apply_retry
from tracker.events import apply_stage_result


async def main():
    if os.getenv("RETRY_PROBE_DISPOSABLE") != "1":
        raise RuntimeError("set RETRY_PROBE_DISPOSABLE=1 for disposable database")
    db = Database(os.environ["OPS_DATABASE_URL"])
    pool = await asyncpg.create_pool(os.environ["TRACKER_DATABASE_URL"])
    jid = None
    try:
        jid = await Store(db).create(
            "Retry probe",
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
            "retry-" + uuid.uuid4().hex,
        )
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT body FROM tracker_outbox WHERE routing_key='q.commands'"
            )
        command = next(
            Envelope.from_json(row["body"])
            for row in rows
            if Envelope.from_json(row["body"]).job_id == jid
        )
        assert await apply_create(pool, command)
        seen = set()
        for number in range(1, 4):
            async with pool.acquire() as conn:
                rows = await conn.fetch(
                    "SELECT body FROM tracker_outbox WHERE routing_key='q.chunker'"
                )
            task = next(
                Envelope.from_json(row["body"])
                for row in rows
                if Envelope.from_json(row["body"]).job_id == jid
                and Envelope.from_json(row["body"]).event_id not in seen
            )
            seen.add(task.event_id)
            lease = await claim(pool, task)
            assert lease
            result = Envelope(
                str(uuid.uuid4()),
                "chunker.failed",
                1,
                jid,
                task.book_id,
                None,
                task.attempt,
                task.epoch,
                "failed-" + lease,
                {"stage": "chunker", "lease": lease, "error_type": "ProbeFailure"},
            )
            assert await apply_stage_result(pool, result, None, None)
            async with pool.acquire() as conn:
                stage = await conn.fetchrow(
                    "SELECT status,snapshot FROM ops_stages WHERE job_id=$1 AND name='chunker'",
                    jid,
                )
                status = await conn.fetchval(
                    "SELECT status FROM ops_jobs WHERE id=$1", jid
                )
            assert stage["status"] == ("failed" if number == 3 else "pending")
            assert status == ("failed" if number == 3 else "running")
        assert len(seen) == 3
        await Store(db).command(
            jid, "retry", "probe", "operator", "retry-" + uuid.uuid4().hex
        )
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT body FROM tracker_outbox WHERE routing_key='q.commands'"
            )
        retry = next(
            event
            for row in rows
            if (event := Envelope.from_json(row["body"])).job_id == jid
            and event.event_type == "command.retry"
        )
        assert await apply_retry(pool, retry)
        assert not await apply_retry(pool, retry)
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT body FROM tracker_outbox WHERE routing_key='q.chunker'"
            )
        new_task = next(
            event
            for row in rows
            if (event := Envelope.from_json(row["body"])).job_id == jid
            and event.epoch == retry.epoch
        )
        assert new_task.attempt == retry.attempt
        assert new_task.idempotency_key != task.idempotency_key
        assert not await claim(pool, task)
        assert await claim(pool, new_task)
        async with pool.acquire() as conn:
            snapshot = await conn.fetchval(
                "SELECT snapshot FROM ops_stages WHERE job_id=$1 AND name='chunker'",
                jid,
            )
        assert json.loads(snapshot)["retries"] == 0
        print(
            "Chunker third failure -> explicit retry -> new epoch claim, old task fenced: passed"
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
                    "tracker_event_receipts",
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
