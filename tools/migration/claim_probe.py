"""Probe Tracker HTTP claim, duplicate prevention, and epoch heartbeat fence."""

import asyncio
import os
import uuid

import asyncpg
import httpx
from sqlalchemy import select

from backend.ops.db import Database
from backend.ops.schema import tracker_outbox
from backend.ops.store import Store
from packages.contracts import Envelope
from tracker.api import create_app
from tracker.commands import apply_create


async def main():
    if os.getenv("CLAIM_PROBE_DISPOSABLE") != "1":
        raise RuntimeError("probe writes test state; set CLAIM_PROBE_DISPOSABLE=1")
    db = Database(os.environ["OPS_DATABASE_URL"])
    pool = await asyncpg.create_pool(os.environ["TRACKER_DATABASE_URL"])
    jid = None
    task_id = None
    try:
        await db.migrate()
        store = Store(db)
        jid = await store.create(
            "Claim probe",
            {
                "input_type": "pdf",
                "input_object": {"key": "a" * 32 + "/" + "b" * 64, "sha256": "b" * 64},
            },
            "probe",
            "operator",
            "probe-" + uuid.uuid4().hex,
        )
        async with db.transaction() as conn:
            command = (
                await conn.execute(
                    select(tracker_outbox.c.body).where(
                        tracker_outbox.c.routing_key == "q.commands"
                    )
                )
            ).scalar_one()
        assert await apply_create(pool, Envelope.from_json(command))
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT id,body FROM tracker_outbox WHERE routing_key='q.ocr'"
            )
            task_id, task = row["id"], Envelope.from_json(bytes(row["body"]))
        app = create_app(pool, "probe-secret")
        await app.router.startup()
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://tracker"
            ) as client:
                url = "/internal/claims"
                assert (
                    await client.post(url, content=task.to_json())
                ).status_code == 401
                response = await client.post(
                    url,
                    content=task.to_json(),
                    headers={"X-Service-Token": "probe-secret"},
                )
                assert response.status_code == 200, response.text
                lease = response.json()["lease"]
                assert (
                    await client.post(
                        url,
                        content=task.to_json(),
                        headers={"X-Service-Token": "probe-secret"},
                    )
                ).status_code == 409
                beat = "/internal/heartbeats/" + lease
                assert (
                    await client.post(
                        beat,
                        content=task.to_json(),
                        headers={"X-Service-Token": "probe-secret"},
                    )
                ).status_code == 200
                await store.command(
                    jid, "cancel", "probe", "operator", "cancel-" + uuid.uuid4().hex
                )
                assert (
                    await client.post(
                        beat,
                        content=task.to_json(),
                        headers={"X-Service-Token": "probe-secret"},
                    )
                ).status_code == 409
        finally:
            await app.router.shutdown()
        print("Tracker HTTP auth, claim dedup, and epoch heartbeat fence: passed")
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
                    await conn.execute("DELETE FROM ops_stages WHERE job_id=$1", jid)
                    await conn.execute("DELETE FROM ops_events WHERE job_id=$1", jid)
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
