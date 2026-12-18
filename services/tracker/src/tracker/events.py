"""Accept fenced OCR results and schedule Chunker from committed state."""

import asyncio
import hashlib
import json
import logging
import re
import time
import uuid

from packages.contracts import Envelope
from .rabbit import publish


KEY = re.compile(r"^[a-f0-9]{32}/[a-f0-9]{64}$")


def verify_artifact(objects, bucket, manifest, parse_chunks=False):
    key, expected, size = manifest["key"], manifest["sha256"], manifest["size"]
    if (
        not isinstance(key, str)
        or not isinstance(expected, str)
        or not isinstance(size, int)
        or isinstance(size, bool)
        or not KEY.fullmatch(key)
        or key.split("/")[1] != expected
        or size < 0
    ):
        raise ValueError("invalid result manifest")
    digest, actual_size = hashlib.sha256(), 0
    rows, pending = [], b""
    body = objects.get_object(Bucket=bucket, Key=key)["Body"]
    try:
        for part in body.iter_chunks(chunk_size=1024 * 1024):
            actual_size += len(part)
            if actual_size > 500 * 1024 * 1024:
                raise ValueError("result exceeds 500 MiB")
            digest.update(part)
            if parse_chunks:
                pending += part
                *lines, pending = pending.split(b"\n")
                for line in lines:
                    if not line.strip():
                        continue
                    if len(line) > 1024 * 1024 or len(rows) >= 100000:
                        raise ValueError(
                            "chunk output exceeds per-row or row-count limit"
                        )
                    row = json.loads(line)
                    if not isinstance(row, dict):
                        raise ValueError("chunk output row must be an object")
                    rows.append(row)
                if len(pending) > 1024 * 1024:
                    raise ValueError("chunk output row exceeds limit")
    finally:
        body.close()
    if digest.hexdigest() != expected or actual_size != size:
        raise ValueError("result checksum or size mismatch")
    if parse_chunks:
        if pending.strip():
            if len(rows) >= 100000:
                raise ValueError("chunk output exceeds row-count limit")
            row = json.loads(pending)
            if not isinstance(row, dict):
                raise ValueError("chunk output row must be an object")
            rows.append(row)
        if not rows:
            raise ValueError("chunk output is empty")
        return rows


async def apply_stage_result(pool, event: Envelope, objects, bucket) -> bool:
    stage_name = event.event_type.split(".", 1)[0]
    if stage_name not in {"ocr", "chunker"} or event.event_type not in {
        stage_name + ".completed",
        stage_name + ".failed",
    }:
        raise ValueError("unsupported result event")
    lease = event.payload.get("lease")
    if not lease:
        raise ValueError("result lease missing")
    manifest = event.payload.get("artifact")
    if event.event_type.endswith(".completed"):
        if not isinstance(manifest, dict):
            raise ValueError("result manifest missing")
    async with pool.acquire() as conn:
        if await conn.fetchval(
            "SELECT id FROM tracker_event_receipts WHERE id=$1", event.event_id
        ):
            return False
        preflight = await conn.fetchrow(
            "SELECT j.status,j.epoch,j.attempt,j.book_id,o.engine,s.status AS stage_status,"
            "s.lease FROM ops_jobs j JOIN ops_job_owners o ON o.job_id=j.id "
            "LEFT JOIN ops_stages s ON s.job_id=j.id AND s.name=$2 "
            "WHERE j.id=$1",
            event.job_id,
            stage_name,
        )
    likely_current = bool(
        preflight
        and preflight["engine"] == "rabbit"
        and preflight["status"] == "running"
        and preflight["epoch"] == event.epoch
        and preflight["attempt"] == event.attempt
        and preflight["book_id"] == event.book_id
        and preflight["stage_status"] == "running"
        and preflight["lease"] == lease
    )
    chunks = None
    if likely_current and event.event_type.endswith(".completed"):
        chunks = await asyncio.to_thread(
            verify_artifact, objects, bucket, manifest, stage_name == "chunker"
        )
    async with pool.acquire() as conn:
        async with conn.transaction():
            job = await conn.fetchrow(
                "SELECT j.id,j.book_id,j.status,j.epoch,j.attempt,j.revision,o.engine "
                "FROM ops_jobs j JOIN ops_job_owners o ON o.job_id=j.id "
                "WHERE j.id=$1 FOR UPDATE OF j",
                event.job_id,
            )
            if await conn.fetchval(
                "SELECT id FROM tracker_event_receipts WHERE id=$1", event.event_id
            ):
                return False
            stage = (
                await conn.fetchrow(
                    "SELECT status,lease FROM ops_stages "
                    "WHERE job_id=$1 AND name=$2 FOR UPDATE",
                    event.job_id,
                    stage_name,
                )
                if job
                else None
            )
            current = bool(
                job
                and stage
                and job["engine"] == "rabbit"
                and job["book_id"] == event.book_id
                and job["status"] == "running"
                and job["epoch"] == event.epoch
                and job["attempt"] == event.attempt
                and stage["status"] == "running"
                and stage["lease"] == lease
            )
            if not current:
                await conn.execute(
                    "INSERT INTO tracker_event_receipts(id,job_id,outcome) "
                    "VALUES($1,$2,$3)",
                    event.event_id,
                    event.job_id,
                    "discarded",
                )
                return False
            if event.event_type.endswith(".completed") and not likely_current:
                raise RuntimeError("stage claim changed during manifest verification")
            now = time.time()
            if event.event_type.endswith(".failed"):
                await conn.execute(
                    "UPDATE ops_stages SET status='failed',ended=$2,updated=$2 "
                    "WHERE job_id=$1 AND name=$3",
                    job["id"],
                    now,
                    stage_name,
                )
                await conn.execute(
                    "UPDATE ops_jobs SET status='failed',revision=revision+1,"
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
                            "from": "running",
                            "to": "failed",
                            "revision": job["revision"] + 1,
                        }
                    ),
                )
            else:
                artifact_id, task_id = str(uuid.uuid4()), str(uuid.uuid4())
                await conn.execute(
                    "INSERT INTO ops_artifacts "
                    "(id,job_id,category,key,sha256,size,created,required,status) "
                    "VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9)",
                    artifact_id,
                    job["id"],
                    "generated_artifacts",
                    manifest["key"],
                    manifest["sha256"],
                    manifest["size"],
                    now,
                    1,
                    "available",
                )
                filename = "ocr.json" if stage_name == "ocr" else "chunks.jsonl"
                snapshot = json.dumps({"files": {"artifacts/" + filename: artifact_id}})
                await conn.execute(
                    "UPDATE ops_stages SET status='completed',snapshot=$3,"
                    "ended=$4,updated=$4 WHERE job_id=$1 AND name=$2",
                    job["id"],
                    stage_name,
                    snapshot,
                    now,
                )
                if stage_name == "ocr":
                    task = Envelope(
                        task_id,
                        "chunker.requested",
                        1,
                        job["id"],
                        job["book_id"],
                        None,
                        job["attempt"],
                        job["epoch"],
                        f'chunker:{job["id"]}:{job["epoch"]}',
                        {"input_object": manifest, "filename": "ocr.json"},
                    )
                    await conn.execute(
                        "INSERT INTO tracker_outbox(id,routing_key,body,created_at) "
                        "VALUES($1,$2,$3,now())",
                        task_id,
                        "q.chunker",
                        task.to_json(),
                    )
                else:
                    seen = set()
                    for index, row in enumerate(chunks):
                        chunk_id = str(
                            row.get("id")
                            or row.get("original_id")
                            or f"chunk_{index:06d}"
                        )
                        if chunk_id in seen or len(chunk_id) > 128:
                            raise ValueError("duplicate or oversized chunk id")
                        seen.add(chunk_id)
                        await conn.execute(
                            "INSERT INTO ops_chunks(job_id,id,ordinal,status,attempt,input_ref,updated) "
                            "VALUES($1,$2,$3,'pending',0,$4,$5)",
                            job["id"],
                            chunk_id,
                            index,
                            json.dumps(row),
                            now,
                        )
                        task_id = str(uuid.uuid4())
                        task = Envelope(
                            task_id,
                            "sft.requested",
                            1,
                            job["id"],
                            job["book_id"],
                            chunk_id,
                            job["attempt"],
                            job["epoch"],
                            f'sft:{job["id"]}:{job["epoch"]}:{chunk_id}',
                            {"chunk": row},
                        )
                        await conn.execute(
                            "INSERT INTO tracker_outbox(id,routing_key,body,created_at) "
                            "VALUES($1,$2,$3,now())",
                            task_id,
                            "q.sft",
                            task.to_json(),
                        )
            await conn.execute(
                "INSERT INTO tracker_event_receipts(id,job_id,outcome) "
                "VALUES($1,$2,$3)",
                event.event_id,
                event.job_id,
                "accepted",
            )
            return True


async def consume(pool, channel, objects, bucket):
    queue = await channel.get_queue("q.events")
    await channel.set_qos(prefetch_count=10)
    async with queue.iterator() as messages:
        async for message in messages:
            try:
                await apply_stage_result(
                    pool, Envelope.from_json(message.body), objects, bucket
                )
            except (ValueError, TypeError) as exc:
                logging.warning("invalid result event: %s", exc)
                await message.reject(requeue=False)
            except Exception:
                logging.exception("result event processing failed")
                try:
                    retries = int((message.headers or {}).get("x-retry-count", 0))
                except (TypeError, ValueError):
                    retries = 2
                if retries >= 2:
                    await message.reject(requeue=False)
                else:
                    try:
                        await publish(
                            channel,
                            "q.events.retry",
                            message.body,
                            {"x-retry-count": retries + 1},
                        )
                    except Exception:
                        await message.reject(requeue=True)
                    else:
                        await message.ack()
            else:
                await message.ack()
