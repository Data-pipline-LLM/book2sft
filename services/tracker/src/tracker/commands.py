"""Apply Rabbit-owned create commands to state and stage outbox atomically."""

import json
import logging
import time
import uuid

from packages.contracts import Envelope
from .rabbit import publish


async def apply_create(pool, event: Envelope) -> bool:
    if (
        event.event_type != "command.create"
        or event.payload.get("command_id") != event.event_id
    ):
        raise ValueError("invalid create command")
    async with pool.acquire() as conn:
        async with conn.transaction():
            job = await conn.fetchrow(
                "SELECT j.id,j.book_id,j.status,j.epoch,j.attempt,j.revision,j.config,o.engine "
                "FROM ops_jobs j JOIN ops_job_owners o ON o.job_id=j.id "
                "WHERE j.id=$1 FOR UPDATE OF j",
                event.job_id,
            )
            if not job or job["engine"] != "rabbit" or job["book_id"] != event.book_id:
                raise ValueError("command has no Rabbit-owned job")
            command = await conn.fetchrow(
                "SELECT action,status FROM ops_commands "
                "WHERE id=$1 AND job_id=$2 FOR UPDATE",
                event.event_id,
                event.job_id,
            )
            if not command or command["action"] != "create":
                raise ValueError("create command missing")
            if command["status"] == "completed":
                return False
            if job["status"] != "queued" or job["epoch"] != event.epoch:
                await conn.execute(
                    "UPDATE ops_commands SET status=$2,completed=$3,result=$4 "
                    "WHERE id=$1",
                    event.event_id,
                    "completed",
                    time.time(),
                    json.dumps({"status": job["status"]}),
                )
                return False
            config = json.loads(job["config"])
            input_object = config.get("input_object") or {}
            stage = "chunker" if config.get("input_type") == "ocr_json" else "ocr"
            valid_input = bool(input_object.get("key") and input_object.get("sha256"))
            target = "running" if valid_input else "failed"
            now = time.time()
            await conn.execute(
                "UPDATE ops_jobs SET status=$2,revision=revision+1,updated=$3 "
                "WHERE id=$1",
                job["id"],
                target,
                now,
            )
            await conn.execute(
                "INSERT INTO ops_events(id,job_id,at,kind,detail) "
                "VALUES($1,$2,$3,$4,$5)",
                str(uuid.uuid4()),
                job["id"],
                now,
                "state",
                json.dumps(
                    {"from": "queued", "to": target, "revision": job["revision"] + 1}
                ),
            )
            await conn.execute(
                "UPDATE ops_commands SET status=$2,completed=$3,result=$4 "
                "WHERE id=$1",
                event.event_id,
                "completed",
                now,
                json.dumps({"status": target}),
            )
            if not valid_input:
                return False
            task_id = str(uuid.uuid4())
            task = Envelope(
                task_id,
                stage + ".requested",
                1,
                job["id"],
                job["book_id"],
                None,
                job["attempt"],
                job["epoch"],
                f'{stage}:{job["id"]}:{job["epoch"]}',
                {
                    "input_object": input_object,
                    "filename": config.get("filename", "book.pdf"),
                },
            )
            await conn.execute(
                "INSERT INTO tracker_outbox(id,routing_key,body,created_at) "
                "VALUES($1,$2,$3,now())",
                task_id,
                "q." + stage,
                task.to_json(),
            )
            return True


async def apply_cancel(pool, event: Envelope) -> bool:
    if (
        event.event_type != "command.cancel"
        or event.payload.get("command_id") != event.event_id
    ):
        raise ValueError("invalid cancel command")
    async with pool.acquire() as conn:
        async with conn.transaction():
            job = await conn.fetchrow(
                "SELECT j.id,j.book_id,j.status,j.epoch,j.revision,o.engine "
                "FROM ops_jobs j JOIN ops_job_owners o ON o.job_id=j.id "
                "WHERE j.id=$1 FOR UPDATE OF j",
                event.job_id,
            )
            if not job or job["engine"] != "rabbit" or job["book_id"] != event.book_id:
                raise ValueError("command has no Rabbit-owned job")
            command = await conn.fetchrow(
                "SELECT action,status FROM ops_commands "
                "WHERE id=$1 AND job_id=$2 FOR UPDATE",
                event.event_id,
                event.job_id,
            )
            if not command or command["action"] != "cancel":
                raise ValueError("cancel command missing")
            if command["status"] == "completed":
                return False
            if job["status"] != "cancel_requested" or job["epoch"] != event.epoch:
                raise ValueError("cancel command superseded")
            active = await conn.fetchval(
                "SELECT (SELECT count(*) FROM ops_stages WHERE job_id=$1 AND status='running') "
                "+ (SELECT count(*) FROM ops_chunks WHERE job_id=$1 AND status='running')",
                job["id"],
            )
            if active:
                await conn.execute(
                    "UPDATE ops_commands SET status='delivered' WHERE id=$1",
                    event.event_id,
                )
                return False
            now = time.time()
            await conn.execute(
                "UPDATE ops_jobs SET status='cancelled',revision=revision+1,"
                "updated=$2 WHERE id=$1",
                job["id"],
                now,
            )
            await conn.execute(
                "INSERT INTO ops_events(id,job_id,at,kind,detail) "
                "VALUES($1,$2,$3,$4,$5)",
                str(uuid.uuid4()),
                job["id"],
                now,
                "state",
                json.dumps(
                    {
                        "from": "cancel_requested",
                        "to": "cancelled",
                        "revision": job["revision"] + 1,
                    }
                ),
            )
            await conn.execute(
                "UPDATE ops_commands SET status=$2,completed=$3,result=$4 "
                "WHERE id=$1",
                event.event_id,
                "completed",
                now,
                json.dumps({"status": "cancelled"}),
            )
            return True


async def sweep_cancel(pool) -> int:
    async with pool.acquire() as conn:
        pending = await conn.fetch(
            "SELECT c.id,j.id AS job_id,j.book_id,j.epoch,j.attempt "
            "FROM ops_commands c JOIN ops_jobs j ON j.id=c.job_id "
            "JOIN ops_job_owners o ON o.job_id=j.id "
            "WHERE c.action='cancel' AND c.status IN ('pending','delivered') "
            "AND j.status='cancel_requested' AND o.engine='rabbit' LIMIT 100"
        )
    settled = 0
    for row in pending:
        event = Envelope(
            row["id"],
            "command.cancel",
            1,
            row["job_id"],
            row["book_id"],
            None,
            row["attempt"],
            row["epoch"],
            row["id"],
            {"command_id": row["id"], "action": "cancel"},
        )
        settled += await apply_cancel(pool, event)
    return settled


async def apply_pause(pool, event: Envelope) -> bool:
    if (
        event.event_type != "command.pause"
        or event.payload.get("command_id") != event.event_id
    ):
        raise ValueError("invalid pause command")
    async with pool.acquire() as conn:
        async with conn.transaction():
            job = await conn.fetchrow(
                "SELECT j.id,j.book_id,j.status,j.epoch,j.revision,o.engine "
                "FROM ops_jobs j JOIN ops_job_owners o ON o.job_id=j.id "
                "WHERE j.id=$1 FOR UPDATE OF j",
                event.job_id,
            )
            if not job or job["engine"] != "rabbit" or job["book_id"] != event.book_id:
                raise ValueError("pause has no Rabbit-owned job")
            command = await conn.fetchrow(
                "SELECT action,status FROM ops_commands WHERE id=$1 AND job_id=$2 FOR UPDATE",
                event.event_id,
                event.job_id,
            )
            if not command or command["action"] != "pause":
                raise ValueError("pause command missing")
            if command["status"] == "completed":
                return False
            if job["status"] != "pause_requested" or job["epoch"] != event.epoch:
                await conn.execute(
                    "UPDATE ops_commands SET status='completed',completed=$2,result=$3 WHERE id=$1",
                    event.event_id,
                    time.time(),
                    json.dumps({"status": job["status"]}),
                )
                return False
            active = await conn.fetchval(
                "SELECT (SELECT count(*) FROM ops_stages WHERE job_id=$1 AND status='running') "
                "+ (SELECT count(*) FROM ops_chunks WHERE job_id=$1 AND status='running')",
                job["id"],
            )
            if active:
                await conn.execute(
                    "UPDATE ops_commands SET status='delivered' WHERE id=$1",
                    event.event_id,
                )
                return False
            now = time.time()
            await conn.execute(
                "UPDATE ops_jobs SET status='paused',revision=revision+1,updated=$2 WHERE id=$1",
                job["id"],
                now,
            )
            await conn.execute(
                "INSERT INTO ops_events(id,job_id,at,kind,detail) VALUES($1,$2,$3,'state',$4)",
                str(uuid.uuid4()),
                job["id"],
                now,
                json.dumps(
                    {
                        "from": "pause_requested",
                        "to": "paused",
                        "revision": job["revision"] + 1,
                    }
                ),
            )
            await conn.execute(
                "UPDATE ops_commands SET status='completed',completed=$2,result=$3 WHERE id=$1",
                event.event_id,
                now,
                json.dumps({"status": "paused"}),
            )
            return True


async def sweep_pause(pool) -> int:
    async with pool.acquire() as conn:
        pending = await conn.fetch(
            "SELECT c.id,j.id AS job_id,j.book_id,j.epoch,j.attempt "
            "FROM ops_commands c JOIN ops_jobs j ON j.id=c.job_id "
            "JOIN ops_job_owners o ON o.job_id=j.id "
            "WHERE c.action='pause' AND c.status IN ('pending','delivered') "
            "AND o.engine='rabbit' LIMIT 100"
        )
    settled = 0
    for row in pending:
        event = Envelope(
            row["id"],
            "command.pause",
            1,
            row["job_id"],
            row["book_id"],
            None,
            row["attempt"],
            row["epoch"],
            row["id"],
            {"command_id": row["id"], "action": "pause"},
        )
        settled += await apply_pause(pool, event)
    return settled


async def apply_resume(pool, event: Envelope) -> bool:
    return await apply_restart(pool, event, "resume")


async def apply_retry(pool, event: Envelope) -> bool:
    return await apply_restart(pool, event, event.event_type.removeprefix("command."))


async def apply_restart(pool, event: Envelope, action: str) -> bool:
    if (
        action not in {"resume", "retry", "retry_chunk"}
        or event.event_type != "command." + action
        or event.payload.get("command_id") != event.event_id
    ):
        raise ValueError("invalid restart command")
    from .sweeper import requeue

    async with pool.acquire() as conn:
        async with conn.transaction():
            job = await conn.fetchrow(
                "SELECT j.id,j.book_id,j.status,j.epoch,j.attempt,j.revision,j.config,o.engine "
                "FROM ops_jobs j JOIN ops_job_owners o ON o.job_id=j.id "
                "WHERE j.id=$1 FOR UPDATE OF j",
                event.job_id,
            )
            if not job or job["engine"] != "rabbit" or job["book_id"] != event.book_id:
                raise ValueError("restart has no Rabbit-owned job")
            command = await conn.fetchrow(
                "SELECT action,status FROM ops_commands WHERE id=$1 AND job_id=$2 FOR UPDATE",
                event.event_id,
                event.job_id,
            )
            if not command or command["action"] != action:
                raise ValueError("restart command missing")
            if command["status"] == "completed":
                return False
            expected = "resume_requested" if action == "resume" else "retrying"
            if job["status"] != expected or job["epoch"] != event.epoch:
                raise ValueError("restart command superseded")
            if action != "resume":
                await conn.execute(
                    "UPDATE ops_stages SET snapshot='{}' WHERE job_id=$1 AND status='pending'",
                    job["id"],
                )
            done_stages = {
                row["name"]
                for row in await conn.fetch(
                    "SELECT name FROM ops_stages WHERE job_id=$1 AND status='completed'",
                    job["id"],
                )
            }
            done_chunks = {
                row["id"]
                for row in await conn.fetch(
                    "SELECT id FROM ops_chunks WHERE job_id=$1 AND status='completed'",
                    job["id"],
                )
            }
            latest = {}
            async for row in conn.cursor(
                "SELECT body,routing_key FROM tracker_outbox WHERE routing_key IN "
                "('q.ocr','q.chunker','q.sft','q.review','q.publish') ORDER BY created_at,id"
            ):
                task = Envelope.from_json(row["body"])
                if task.job_id == job["id"] and task.epoch == job["epoch"] - (
                    action != "resume"
                ):
                    latest[(row["routing_key"], task.chunk_id)] = task
            if not latest:
                config = json.loads(job["config"])
                stage = "chunker" if config.get("input_type") == "ocr_json" else "ocr"
                task = Envelope(
                    str(uuid.uuid4()),
                    stage + ".requested",
                    1,
                    job["id"],
                    job["book_id"],
                    None,
                    job["attempt"],
                    job["epoch"],
                    f'{stage}:{job["id"]}:{job["epoch"]}',
                    {
                        "input_object": config["input_object"],
                        "filename": config.get("filename", "book.pdf"),
                    },
                )
                latest[("q." + stage, None)] = task
            now = time.time()
            await conn.execute(
                "UPDATE ops_jobs SET status='running',revision=revision+1,updated=$2 WHERE id=$1",
                job["id"],
                now,
            )
            await conn.execute(
                "INSERT INTO ops_events(id,job_id,at,kind,detail) VALUES($1,$2,$3,'state',$4)",
                str(uuid.uuid4()),
                job["id"],
                now,
                json.dumps(
                    {
                        "from": expected,
                        "to": "running",
                        "revision": job["revision"] + 1,
                    }
                ),
            )
            await conn.execute(
                "UPDATE ops_commands SET status='completed',completed=$2,result=$3 WHERE id=$1",
                event.event_id,
                now,
                json.dumps({"status": "running"}),
            )
            for (queue, chunk_id), task in latest.items():
                if (
                    queue[2:] in done_stages
                    or queue == "q.sft"
                    and chunk_id in done_chunks
                ):
                    continue
                if action != "resume":
                    task = Envelope(
                        task.event_id,
                        task.event_type,
                        task.schema_version,
                        task.job_id,
                        task.book_id,
                        task.chunk_id,
                        job["attempt"],
                        job["epoch"],
                        f"{task.idempotency_key}:retry:{job['epoch']}",
                        task.payload,
                    )
                await requeue(conn, task, queue)
            return True


async def consume(pool, channel):
    queue = await channel.get_queue("q.commands")
    await channel.set_qos(prefetch_count=10)
    async with queue.iterator() as messages:
        async for message in messages:
            try:
                event = Envelope.from_json(message.body)
                if event.event_type == "command.create":
                    await apply_create(pool, event)
                elif event.event_type == "command.cancel":
                    await apply_cancel(pool, event)
                elif event.event_type == "command.pause":
                    await apply_pause(pool, event)
                elif event.event_type == "command.resume":
                    await apply_resume(pool, event)
                elif event.event_type in {"command.retry", "command.retry_chunk"}:
                    await apply_retry(pool, event)
                else:
                    raise ValueError("unsupported Rabbit command")
            except (ValueError, TypeError) as exc:
                logging.warning("invalid Rabbit command: %s", exc)
                await message.reject(requeue=False)
            except Exception:
                logging.exception("Rabbit command processing failed")
                retries = int((message.headers or {}).get("x-retry-count", 0))
                if retries >= 2:
                    await message.reject(requeue=False)
                else:
                    try:
                        await publish(
                            channel,
                            "q.commands.retry",
                            message.body,
                            {"x-retry-count": retries + 1},
                        )
                    except Exception:
                        await message.reject(requeue=True)
                    else:
                        await message.ack()
            else:
                await message.ack()
