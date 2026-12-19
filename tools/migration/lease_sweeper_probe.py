"""Prove an acknowledged, expired stage claim is republished from durable state."""

import asyncio
import json
import os
import time
import uuid

import asyncpg
from sqlalchemy import text

from backend.ops.db import Database
from backend.ops.store import Store
from packages.contracts import Envelope
from tracker.claims import claim
from tracker.commands import apply_create, apply_retry
from tracker.sweeper import sweep_expired


async def main():
    if os.getenv("SWEEPER_PROBE_DISPOSABLE") != "1":
        raise RuntimeError("set SWEEPER_PROBE_DISPOSABLE=1 for disposable database")
    db = Database(os.environ["OPS_DATABASE_URL"])
    pool = await asyncpg.create_pool(os.environ["TRACKER_DATABASE_URL"])
    jid = None
    try:
        jid = await Store(db).create(
            "Sweeper probe",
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
            "sweep-" + uuid.uuid4().hex,
        )
        async with pool.acquire() as conn:
            commands = await conn.fetch(
                "SELECT body FROM tracker_outbox WHERE routing_key='q.commands'"
            )
        command = next(
            Envelope.from_json(row["body"])
            for row in commands
            if Envelope.from_json(row["body"]).job_id == jid
        )
        assert await apply_create(pool, command)
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT body FROM tracker_outbox WHERE routing_key='q.chunker'"
            )
        task = next(
            Envelope.from_json(row["body"])
            for row in rows
            if Envelope.from_json(row["body"]).job_id == jid
        )
        lease = await claim(pool, task)
        assert lease
        assert await sweep_expired(pool, now=time.time() + 121) == 1
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT body FROM tracker_outbox WHERE routing_key='q.chunker'"
            )
            stage = await conn.fetchrow(
                "SELECT status,lease FROM ops_stages WHERE job_id=$1 AND name='chunker'",
                jid,
            )
        tasks = [
            Envelope.from_json(row["body"])
            for row in rows
            if Envelope.from_json(row["body"]).job_id == jid
        ]
        assert len(tasks) == 2 and tasks[0].event_id != tasks[1].event_id
        assert stage["status"] == "pending" and stage["lease"] == ""
        assert await claim(pool, tasks[-1])
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE ops_stages SET status='completed' WHERE job_id=$1 AND name='chunker'",
                jid,
            )
            await conn.execute(
                "INSERT INTO ops_chunks(job_id,id,ordinal,status,attempt,input_ref,updated) "
                "VALUES($1,'probe-chunk',0,'pending',0,$2,$3)",
                jid,
                json.dumps({"id": "probe-chunk", "text": "probe"}),
                time.time(),
            )
        sft_task = Envelope(
            str(uuid.uuid4()),
            "sft.requested",
            1,
            jid,
            task.book_id,
            "probe-chunk",
            1,
            1,
            "sft-probe",
            {
                "chunk": {"id": "probe-chunk", "text": "probe"},
                "request": {"mode": "instruction", "chunk_id": "probe-chunk"},
            },
        )
        first_attempt = await claim(pool, sft_task)
        assert first_attempt
        assert await sweep_expired(pool, now=time.time() + 121) == 1
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT status,attempt FROM ops_chunks WHERE job_id=$1 AND id='probe-chunk'",
                jid,
            )
            state = await conn.fetchval(
                "SELECT status FROM ops_attempts WHERE id=$1", first_attempt
            )
            messages = await conn.fetch(
                "SELECT body FROM tracker_outbox WHERE routing_key='q.sft'"
            )
        retried = [
            Envelope.from_json(item["body"])
            for item in messages
            if Envelope.from_json(item["body"]).job_id == jid
        ]
        assert row["status"] == "pending" and row["attempt"] == 1
        assert state == "interrupted" and len(retried) == 1
        assert await claim(pool, retried[0])
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE ops_chunks SET status='failed' WHERE job_id=$1 AND id='probe-chunk'",
                jid,
            )
            await conn.execute("UPDATE ops_jobs SET status='failed' WHERE id=$1", jid)
        await Store(db).command(
            jid,
            "retry_chunk",
            "probe",
            "operator",
            "retry-chunk-" + uuid.uuid4().hex,
            {"chunk_id": "probe-chunk"},
        )
        async with pool.acquire() as conn:
            commands = await conn.fetch(
                "SELECT body FROM tracker_outbox WHERE routing_key='q.commands'"
            )
        retry = next(
            event
            for row in commands
            if (event := Envelope.from_json(row["body"])).job_id == jid
            and event.event_type == "command.retry_chunk"
        )
        assert await apply_retry(pool, retry)
        async with pool.acquire() as conn:
            messages = await conn.fetch(
                "SELECT body FROM tracker_outbox WHERE routing_key='q.sft'"
            )
        new_task = next(
            event
            for row in messages
            if (event := Envelope.from_json(row["body"])).job_id == jid
            and event.epoch == retry.epoch
        )
        assert not await claim(pool, retried[0])
        assert new_task.attempt == retry.attempt
        assert await claim(pool, new_task)
        async with pool.acquire() as conn:
            attempts_in_epoch = await conn.fetchval(
                "SELECT count(*) FROM ops_attempts WHERE job_id=$1 AND chunk_id='probe-chunk' AND epoch=$2",
                jid,
                retry.epoch,
            )
        assert attempts_in_epoch == 1
        print(
            "Expired claims and failed SFT chunk -> retry_chunk with new fenced claim: passed"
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
                    "ops_attempts",
                    "ops_chunks",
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
