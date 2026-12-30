"""Requeue acknowledged work whose stage or chunk heartbeat has expired."""

import json
import time
import uuid

from packages.contracts import Envelope


async def sweep_expired(pool, *, now=None, lease_seconds=120):
    now = time.time() if now is None else now
    cutoff = now - lease_seconds
    recovered = 0
    async with pool.acquire() as conn:
        async with conn.transaction():
            stages = await conn.fetch(
                "SELECT s.job_id,s.name,s.snapshot,j.status,j.epoch "
                "FROM ops_stages s JOIN ops_jobs j ON j.id=s.job_id "
                "JOIN ops_job_owners o ON o.job_id=j.id "
                "WHERE o.engine='rabbit' AND s.status='running' AND s.updated<$1 "
                "AND j.status IN ('running','cancel_requested','pause_requested') "
                "ORDER BY s.updated LIMIT 100 FOR UPDATE OF j,s SKIP LOCKED",
                cutoff,
            )
            for row in stages:
                snapshot = json.loads(row["snapshot"])
                task = Envelope.from_json(snapshot["task"])
                retry = row["status"] == "running" and task.epoch == row["epoch"]
                snapshot["retries"] = int(snapshot.get("retries", 0)) + int(retry)
                failed = retry and snapshot["retries"] >= 3
                await conn.execute(
                    "UPDATE ops_stages SET status=$3,lease='',snapshot=$4,updated=$5 "
                    "WHERE job_id=$1 AND name=$2",
                    row["job_id"],
                    row["name"],
                    "failed" if failed else "pending",
                    json.dumps(snapshot),
                    now,
                )
                if failed:
                    await conn.execute(
                        "UPDATE ops_jobs SET status='failed',revision=revision+1,updated=$2 "
                        "WHERE id=$1",
                        row["job_id"],
                        now,
                    )
                elif retry:
                    await requeue(conn, task, "q." + row["name"])
                recovered += 1
            chunks = await conn.fetch(
                "SELECT c.job_id,c.id,c.attempt,j.status,j.epoch,a.input_ref "
                "FROM ops_chunks c JOIN ops_jobs j ON j.id=c.job_id "
                "JOIN ops_job_owners o ON o.job_id=j.id "
                "JOIN ops_attempts a ON a.job_id=c.job_id AND a.chunk_id=c.id "
                "AND a.number=c.attempt "
                "WHERE o.engine='rabbit' AND c.status='running' AND c.updated<$1 "
                "AND j.status IN ('running','cancel_requested','pause_requested') "
                "ORDER BY c.updated LIMIT 100 FOR UPDATE OF j,c,a SKIP LOCKED",
                cutoff,
            )
            for row in chunks:
                task = Envelope.from_json(row["input_ref"])
                retry = row["status"] == "running" and task.epoch == row["epoch"]
                epoch_attempts = await conn.fetchval(
                    "SELECT count(*) FROM ops_attempts WHERE job_id=$1 AND chunk_id=$2 AND epoch=$3",
                    row["job_id"],
                    row["id"],
                    row["epoch"],
                )
                failed = retry and epoch_attempts >= 3
                await conn.execute(
                    "UPDATE ops_attempts SET status='interrupted',ended=$2 "
                    "WHERE job_id=$1 AND chunk_id=$3 AND number=$4 AND status='running'",
                    row["job_id"],
                    now,
                    row["id"],
                    row["attempt"],
                )
                await conn.execute(
                    "UPDATE ops_chunks SET status=$3,updated=$4 "
                    "WHERE job_id=$1 AND id=$2",
                    row["job_id"],
                    row["id"],
                    "failed" if failed else "pending",
                    now,
                )
                if failed:
                    await conn.execute(
                        "UPDATE ops_jobs SET status='failed',revision=revision+1,updated=$2 "
                        "WHERE id=$1",
                        row["job_id"],
                        now,
                    )
                elif retry:
                    await requeue(conn, task, "q.sft")
                recovered += 1
    return recovered


async def requeue(conn, task, queue):
    task = Envelope(
        str(uuid.uuid4()),
        task.event_type,
        task.schema_version,
        task.job_id,
        task.book_id,
        task.chunk_id,
        task.attempt,
        task.epoch,
        task.idempotency_key,
        task.payload,
    )
    await conn.execute(
        "INSERT INTO tracker_outbox(id,routing_key,body,created_at) "
        "VALUES($1,$2,$3,now())",
        task.event_id,
        queue,
        task.to_json(),
    )
