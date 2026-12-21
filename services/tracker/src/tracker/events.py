"""Accept fenced OCR results and schedule Chunker from committed state."""

import asyncio
import hashlib
import json
import logging
import math
import os
import re
import time
import uuid

from packages.contracts import Envelope
from .rabbit import publish
from .sweeper import requeue


KEY = re.compile(r"^[a-f0-9]{32}/[a-f0-9]{64}$")


def neighbor(row):
    if row is None:
        return None
    return {
        "chunk_id": str(row.get("id") or row.get("original_id") or "chunk"),
        "content": str(row.get("text") or ""),
        "doc": str(row.get("doc") or ""),
        "source_file": str(row.get("src") or row.get("doc") or ""),
        "metadata": {
            "source_doc": row.get("doc"),
            "source_title": row.get("src"),
            "section": row.get("sec"),
            "ps": row.get("ps"),
            "pe": row.get("pe"),
            "start": row.get("start"),
            "end": row.get("end"),
        },
    }


def sft_request(job, rows, index, chunk_id):
    row = rows[index]
    config = json.loads(job["config"])
    return {
        "mode": "instruction",
        "text": str(row.get("text") or ""),
        "chunk_id": chunk_id,
        "source_file": config.get("filename", "book.pdf"),
        "source_language": os.getenv("SFT_SOURCE_LANGUAGE", "fa"),
        "target_language": os.getenv("SFT_TARGET_LANGUAGE", "fa"),
        "domain": config.get("domain") or os.getenv("SFT_DEFAULT_DOMAIN", "general"),
        "num_variations_per_task": 1,
        "max_pairs": int(os.getenv("SFT_MAX_PAIRS_PER_CHUNK", "12")),
        "pair_concurrency": int(os.getenv("SFT_PAIR_CONCURRENCY", "2")),
        "previous_chunk": neighbor(rows[index - 1]) if index else None,
        "next_chunk": neighbor(rows[index + 1]) if index + 1 < len(rows) else None,
        "enable_context_expansion": True,
        "standalone_sft": True,
        "metadata": {
            "input_kind": "book_chunk",
            "source_doc": row.get("doc"),
            "source_title": job["title"]
            or row.get("src")
            or config.get("filename", "book.pdf"),
            "category": config.get("category", ""),
            "section": row.get("sec"),
            "ps": row.get("ps"),
            "pe": row.get("pe"),
            "page_labels": row.get("page_labels"),
            "start": row.get("start"),
            "end": row.get("end"),
            "original_index": index,
            "book2sft_job_id": job["id"],
            "telemetry_run_id": f'{job["id"]}-{index:06d}-{uuid.uuid4().hex[:8]}',
        },
    }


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
    if event.event_type in {"sft.completed", "sft.failed"}:
        return await apply_sft_result(pool, event, objects, bucket)
    if event.event_type in {"review.completed", "review.failed"}:
        return await apply_review_result(pool, event, objects, bucket)
    if event.event_type in {"publish.completed", "publish.failed"}:
        return await apply_publish_result(pool, event)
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
        and preflight["status"] in {"running", "pause_requested"}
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
                "SELECT j.id,j.book_id,j.status,j.epoch,j.attempt,j.revision,j.title,j.config,o.engine "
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
                    "SELECT status,lease,snapshot FROM ops_stages "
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
                and job["status"] in {"running", "pause_requested"}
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
                previous = json.loads(stage["snapshot"])
                retries = int(previous.get("retries", 0))
                if retries < 2:
                    previous["retries"] = retries + 1
                    await conn.execute(
                        "UPDATE ops_stages SET status='pending',lease='',snapshot=$3,updated=$4 "
                        "WHERE job_id=$1 AND name=$2",
                        job["id"],
                        stage_name,
                        json.dumps(previous),
                        now,
                    )
                    await requeue(
                        conn, Envelope.from_json(previous["task"]), "q." + stage_name
                    )
                    await conn.execute(
                        "INSERT INTO tracker_event_receipts(id,job_id,outcome) "
                        "VALUES($1,$2,'accepted')",
                        event.event_id,
                        event.job_id,
                    )
                    return True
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
                            {
                                "chunk": row,
                                "request": sft_request(job, chunks, index, chunk_id),
                            },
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


async def apply_publish_result(pool, event: Envelope) -> bool:
    lease = event.payload.get("lease")
    if not isinstance(lease, str) or not lease:
        raise ValueError("publish lease missing")
    async with pool.acquire() as conn:
        async with conn.transaction():
            job = await conn.fetchrow(
                "SELECT j.id,j.book_id,j.status,j.epoch,j.attempt,j.revision,j.created,o.engine "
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
                    "SELECT status,lease,snapshot FROM ops_stages WHERE job_id=$1 AND name='publish' FOR UPDATE",
                    event.job_id,
                )
                if job
                else None
            )
            current = bool(
                job
                and stage
                and job["engine"] == "rabbit"
                and job["status"] in {"running", "pause_requested"}
                and job["book_id"] == event.book_id
                and job["epoch"] == event.epoch
                and job["attempt"] == event.attempt
                and stage["status"] == "running"
                and stage["lease"] == lease
            )
            if not current:
                await conn.execute(
                    "INSERT INTO tracker_event_receipts(id,job_id,outcome) VALUES($1,$2,'discarded')",
                    event.event_id,
                    event.job_id,
                )
                return False
            now = time.time()
            success = event.event_type == "publish.completed"
            if not success:
                previous = json.loads(stage["snapshot"])
                retries = int(previous.get("retries", 0))
                if retries < 2:
                    previous["retries"] = retries + 1
                    await conn.execute(
                        "UPDATE ops_stages SET status='pending',lease='',snapshot=$2,updated=$3 "
                        "WHERE job_id=$1 AND name='publish'",
                        event.job_id,
                        json.dumps(previous),
                        now,
                    )
                    await requeue(
                        conn, Envelope.from_json(previous["task"]), "q.publish"
                    )
                    await conn.execute(
                        "INSERT INTO tracker_event_receipts(id,job_id,outcome) VALUES($1,$2,'accepted')",
                        event.event_id,
                        event.job_id,
                    )
                    return True
            if success:
                review_snapshot = await conn.fetchval(
                    "SELECT snapshot FROM ops_stages WHERE job_id=$1 AND name='review' AND status='completed'",
                    event.job_id,
                )
                if not review_snapshot:
                    raise ValueError("review stage has no completed snapshot")
                reviewed = json.loads(review_snapshot)
                chunks = await conn.fetchval(
                    "SELECT count(*) FROM ops_chunks WHERE job_id=$1", event.job_id
                )
                if reviewed.get("selected_count") != event.payload.get(
                    "selected_count"
                ) or chunks != event.payload.get("chunk_count"):
                    raise ValueError("publication counts do not match committed state")
                await conn.execute(
                    "UPDATE ops_stages SET status='completed',snapshot=$2,ended=$3,updated=$3 "
                    "WHERE job_id=$1 AND name='publish'",
                    event.job_id,
                    review_snapshot,
                    now,
                )
            else:
                await conn.execute(
                    "UPDATE ops_stages SET status='failed',ended=$2,updated=$2 "
                    "WHERE job_id=$1 AND name='publish'",
                    event.job_id,
                    now,
                )
            target = "completed" if success else "failed"
            await conn.execute(
                "UPDATE ops_jobs SET status=$2,revision=revision+1,updated=$3 WHERE id=$1",
                event.job_id,
                target,
                now,
            )
            await conn.execute(
                "INSERT INTO ops_events(id,job_id,at,kind,detail) VALUES($1,$2,$3,'state',$4)",
                str(uuid.uuid4()),
                event.job_id,
                now,
                json.dumps(
                    {"from": "running", "to": target, "revision": job["revision"] + 1}
                ),
            )
            receipt = await conn.fetchval(
                "INSERT INTO ops_book_receipts(job_id,attempt,status) VALUES($1,$2,$3) "
                "ON CONFLICT DO NOTHING RETURNING job_id",
                event.job_id,
                job["attempt"],
                target,
            )
            if receipt:
                await conn.execute(
                    "INSERT INTO ops_book_rollups(bucket,completed,failed,lead_time_sum) "
                    "VALUES($1,$2,$3,$4) ON CONFLICT(bucket) DO UPDATE SET "
                    "completed=ops_book_rollups.completed+EXCLUDED.completed,"
                    "failed=ops_book_rollups.failed+EXCLUDED.failed,"
                    "lead_time_sum=ops_book_rollups.lead_time_sum+EXCLUDED.lead_time_sum",
                    int(now // 60) * 60,
                    int(success),
                    int(not success),
                    max(0, now - job["created"]),
                )
            await conn.execute(
                "UPDATE ops_artifacts a SET expires=$2+p.days*86400 "
                "FROM ops_retention_policies p WHERE a.job_id=$1 AND a.category=p.category "
                "AND a.status='available' AND p.enabled=1",
                event.job_id,
                now,
            )
            await conn.execute(
                "INSERT INTO tracker_event_receipts(id,job_id,outcome) VALUES($1,$2,'accepted')",
                event.event_id,
                event.job_id,
            )
            return True


async def apply_review_result(pool, event: Envelope, objects, bucket) -> bool:
    lease = event.payload.get("lease")
    if not isinstance(lease, str) or not lease:
        raise ValueError("review lease missing")
    artifacts = event.payload.get("artifacts")
    if event.event_type == "review.completed" and (
        not isinstance(artifacts, dict) or "sft/sft_pairs.jsonl" not in artifacts
    ):
        raise ValueError("review artifacts missing")
    async with pool.acquire() as conn:
        if await conn.fetchval(
            "SELECT id FROM tracker_event_receipts WHERE id=$1", event.event_id
        ):
            return False
        preflight = await conn.fetchrow(
            "SELECT j.status,j.epoch,j.attempt,j.book_id,o.engine,s.status AS stage_status,s.lease "
            "FROM ops_jobs j JOIN ops_job_owners o ON o.job_id=j.id "
            "LEFT JOIN ops_stages s ON s.job_id=j.id AND s.name='review' WHERE j.id=$1",
            event.job_id,
        )
    likely_current = bool(
        preflight
        and preflight["engine"] == "rabbit"
        and preflight["status"] in {"running", "pause_requested"}
        and preflight["book_id"] == event.book_id
        and preflight["epoch"] == event.epoch
        and preflight["attempt"] == event.attempt
        and preflight["stage_status"] == "running"
        and preflight["lease"] == lease
    )
    if likely_current and event.event_type == "review.completed":
        if len(artifacts) > 20:
            raise ValueError("too many review artifacts")
        for name, manifest in artifacts.items():
            if name not in {
                "sft/sft_raw_results.jsonl",
                "sft/all_evaluated_pairs.jsonl",
                "sft/quality_pass_candidates.jsonl",
                "sft/sft_book_selection.json",
                "sft/sft_pairs.jsonl",
                "sft/sft_pairs_with_chunks.jsonl",
                "sft/sft_axolotl.jsonl",
                "sft/sft_metrics.json",
                "sft/sft_errors.jsonl",
                "review/review_selected.pdf",
                "review/review_all_evaluated.pdf",
            } or not isinstance(manifest, dict):
                raise ValueError("unexpected review artifact")
            await asyncio.to_thread(verify_artifact, objects, bucket, manifest)
    async with pool.acquire() as conn:
        async with conn.transaction():
            job = await conn.fetchrow(
                "SELECT j.id,j.book_id,j.status,j.epoch,j.attempt,o.engine "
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
                    "SELECT status,lease,snapshot FROM ops_stages WHERE job_id=$1 AND name='review' FOR UPDATE",
                    event.job_id,
                )
                if job
                else None
            )
            current = bool(
                job
                and stage
                and job["engine"] == "rabbit"
                and job["status"] in {"running", "pause_requested"}
                and job["book_id"] == event.book_id
                and job["epoch"] == event.epoch
                and job["attempt"] == event.attempt
                and stage["status"] == "running"
                and stage["lease"] == lease
            )
            if not current:
                await conn.execute(
                    "INSERT INTO tracker_event_receipts(id,job_id,outcome) VALUES($1,$2,'discarded')",
                    event.event_id,
                    event.job_id,
                )
                return False
            if event.event_type == "review.completed" and not likely_current:
                raise RuntimeError("review claim changed during manifest verification")
            now = time.time()
            if event.event_type == "review.failed":
                previous = json.loads(stage["snapshot"])
                retries = int(previous.get("retries", 0))
                if retries < 2:
                    previous["retries"] = retries + 1
                    await conn.execute(
                        "UPDATE ops_stages SET status='pending',lease='',snapshot=$2,updated=$3 "
                        "WHERE job_id=$1 AND name='review'",
                        event.job_id,
                        json.dumps(previous),
                        now,
                    )
                    await requeue(
                        conn, Envelope.from_json(previous["task"]), "q.review"
                    )
                    await conn.execute(
                        "INSERT INTO tracker_event_receipts(id,job_id,outcome) VALUES($1,$2,'accepted')",
                        event.event_id,
                        event.job_id,
                    )
                    return True
                await conn.execute(
                    "UPDATE ops_stages SET status='failed',ended=$2,updated=$2 "
                    "WHERE job_id=$1 AND name='review'",
                    event.job_id,
                    now,
                )
                await conn.execute(
                    "UPDATE ops_jobs SET status='failed',revision=revision+1,updated=$2 WHERE id=$1",
                    event.job_id,
                    now,
                )
            else:
                files = {}
                for name, manifest in artifacts.items():
                    artifact_id = str(uuid.uuid4())
                    await conn.execute(
                        "INSERT INTO ops_artifacts "
                        "(id,job_id,category,key,sha256,size,created,required,status) "
                        "VALUES($1,$2,$3,$4,$5,$6,$7,1,'available')",
                        artifact_id,
                        event.job_id,
                        (
                            "completed_datasets"
                            if name.startswith(("sft/", "review/"))
                            else "generated_artifacts"
                        ),
                        manifest["key"],
                        manifest["sha256"],
                        manifest["size"],
                        now,
                    )
                    files[name] = artifact_id
                await conn.execute(
                    "UPDATE ops_stages SET status='completed',snapshot=$2,ended=$3,updated=$3 "
                    "WHERE job_id=$1 AND name='review'",
                    event.job_id,
                    json.dumps(
                        {
                            "files": files,
                            "selected_count": event.payload.get("selected_count", 0),
                        }
                    ),
                    now,
                )
                task_id = str(uuid.uuid4())
                task = Envelope(
                    task_id,
                    "publish.requested",
                    1,
                    event.job_id,
                    event.book_id,
                    None,
                    event.attempt,
                    event.epoch,
                    f"publish:{event.job_id}:{event.epoch}",
                    {
                        "files": files,
                        "selected_count": event.payload.get("selected_count", 0),
                        "chunk_count": event.payload.get("chunk_count", 0),
                    },
                )
                await conn.execute(
                    "INSERT INTO tracker_outbox(id,routing_key,body,created_at) "
                    "VALUES($1,'q.publish',$2,now())",
                    task_id,
                    task.to_json(),
                )
            await conn.execute(
                "INSERT INTO tracker_event_receipts(id,job_id,outcome) VALUES($1,$2,'accepted')",
                event.event_id,
                event.job_id,
            )
            return True


async def apply_sft_result(pool, event: Envelope, objects, bucket) -> bool:
    lease = event.payload.get("lease")
    if not event.chunk_id or not isinstance(lease, str) or not lease:
        raise ValueError("SFT result has no chunk or lease")
    manifest = event.payload.get("artifact")
    if event.event_type == "sft.completed" and not isinstance(manifest, dict):
        raise ValueError("SFT result manifest missing")
    quality = event.payload.get("quality")
    if quality is not None and (
        isinstance(quality, bool)
        or not isinstance(quality, (int, float))
        or not math.isfinite(quality)
    ):
        raise ValueError("invalid SFT quality score")
    async with pool.acquire() as conn:
        if await conn.fetchval(
            "SELECT id FROM tracker_event_receipts WHERE id=$1", event.event_id
        ):
            return False
        preflight = await conn.fetchrow(
            "SELECT j.status,j.epoch,j.attempt,j.book_id,o.engine,c.status AS chunk_status,"
            "c.attempt AS chunk_attempt,a.status AS attempt_status,a.number "
            "FROM ops_jobs j JOIN ops_job_owners o ON o.job_id=j.id "
            "LEFT JOIN ops_chunks c ON c.job_id=j.id AND c.id=$2 "
            "LEFT JOIN ops_attempts a ON a.id=$3 AND a.job_id=j.id "
            "WHERE j.id=$1",
            event.job_id,
            event.chunk_id,
            lease,
        )
    likely_current = bool(
        preflight
        and preflight["engine"] == "rabbit"
        and preflight["book_id"] == event.book_id
        and preflight["status"] in {"running", "pause_requested"}
        and preflight["epoch"] == event.epoch
        and preflight["attempt"] == event.attempt
        and preflight["chunk_status"] == "running"
        and preflight["attempt_status"] == "running"
        and preflight["chunk_attempt"] == preflight["number"]
    )
    if likely_current and event.event_type == "sft.completed":
        await asyncio.to_thread(verify_artifact, objects, bucket, manifest)
    async with pool.acquire() as conn:
        async with conn.transaction():
            job = await conn.fetchrow(
                "SELECT j.id,j.book_id,j.status,j.epoch,j.attempt,j.title,j.config,o.engine "
                "FROM ops_jobs j JOIN ops_job_owners o ON o.job_id=j.id "
                "WHERE j.id=$1 FOR UPDATE OF j",
                event.job_id,
            )
            if await conn.fetchval(
                "SELECT id FROM tracker_event_receipts WHERE id=$1", event.event_id
            ):
                return False
            chunk = (
                await conn.fetchrow(
                    "SELECT status,attempt,input_ref FROM ops_chunks "
                    "WHERE job_id=$1 AND id=$2 FOR UPDATE",
                    event.job_id,
                    event.chunk_id,
                )
                if job
                else None
            )
            attempt = (
                await conn.fetchrow(
                    "SELECT status,number FROM ops_attempts WHERE id=$1 AND job_id=$2 "
                    "AND chunk_id=$3 FOR UPDATE",
                    lease,
                    event.job_id,
                    event.chunk_id,
                )
                if chunk
                else None
            )
            current = bool(
                job
                and chunk
                and attempt
                and job["engine"] == "rabbit"
                and job["book_id"] == event.book_id
                and job["status"] in {"running", "pause_requested"}
                and job["epoch"] == event.epoch
                and job["attempt"] == event.attempt
                and chunk["status"] == "running"
                and attempt["status"] == "running"
                and chunk["attempt"] == attempt["number"]
            )
            if not current:
                await conn.execute(
                    "INSERT INTO tracker_event_receipts(id,job_id,outcome) VALUES($1,$2,'discarded')",
                    event.event_id,
                    event.job_id,
                )
                return False
            if event.event_type == "sft.completed" and not likely_current:
                raise RuntimeError("SFT claim changed during manifest verification")
            now = time.time()
            if event.event_type == "sft.completed":
                artifact_id = str(uuid.uuid4())
                await conn.execute(
                    "INSERT INTO ops_artifacts "
                    "(id,job_id,category,key,sha256,size,created,required,status) "
                    "VALUES($1,$2,'generated_artifacts',$3,$4,$5,$6,1,'available')",
                    artifact_id,
                    event.job_id,
                    manifest["key"],
                    manifest["sha256"],
                    manifest["size"],
                    now,
                )
                await conn.execute(
                    "UPDATE ops_attempts SET status='completed',ended=$2,output_ref=$3,quality=$4 "
                    "WHERE id=$1",
                    lease,
                    now,
                    artifact_id,
                    quality,
                )
                await conn.execute(
                    "UPDATE ops_chunks SET status='completed',output_ref=$3,output_hash=$4,"
                    "updated=$5 WHERE job_id=$1 AND id=$2",
                    event.job_id,
                    event.chunk_id,
                    artifact_id,
                    manifest["sha256"],
                    now,
                )
                counts = await conn.fetchrow(
                    "SELECT count(*) AS total,count(*) FILTER (WHERE status='completed') AS done "
                    "FROM ops_chunks WHERE job_id=$1",
                    event.job_id,
                )
                if counts["total"] and counts["total"] == counts["done"]:
                    sft_started = await conn.fetchval(
                        "SELECT min(started) FROM ops_attempts WHERE job_id=$1",
                        event.job_id,
                    )
                    await conn.execute(
                        "INSERT INTO ops_stages(job_id,name,status,snapshot,started,updated,ended) "
                        "VALUES($1,'sft','completed',$2,$3,$4,$4)",
                        event.job_id,
                        json.dumps({"chunk_count": counts["total"]}),
                        sft_started,
                        now,
                    )
                    task_id = str(uuid.uuid4())
                    result_rows = await conn.fetch(
                        "SELECT c.id,c.ordinal,a.key,a.sha256,a.size "
                        "FROM ops_chunks c JOIN ops_artifacts a ON a.id=c.output_ref "
                        "WHERE c.job_id=$1 ORDER BY c.ordinal",
                        event.job_id,
                    )
                    chunker_snapshot = await conn.fetchval(
                        "SELECT snapshot FROM ops_stages WHERE job_id=$1 AND name='chunker'",
                        event.job_id,
                    )
                    chunker_artifact_id = json.loads(chunker_snapshot)["files"][
                        "artifacts/chunks.jsonl"
                    ]
                    chunker_artifact = await conn.fetchrow(
                        "SELECT key,sha256,size FROM ops_artifacts WHERE id=$1",
                        chunker_artifact_id,
                    )
                    task = Envelope(
                        task_id,
                        "review.requested",
                        1,
                        event.job_id,
                        event.book_id,
                        None,
                        event.attempt,
                        event.epoch,
                        f"review:{event.job_id}:{event.epoch}",
                        {
                            "chunk_count": counts["total"],
                            "title": job["title"],
                            "config": json.loads(job["config"]),
                            "chunks_object": dict(chunker_artifact),
                            "results": [
                                {
                                    "chunk_id": row["id"],
                                    "ordinal": row["ordinal"],
                                    "artifact": {
                                        "key": row["key"],
                                        "sha256": row["sha256"],
                                        "size": row["size"],
                                    },
                                }
                                for row in result_rows
                            ],
                        },
                    )
                    await conn.execute(
                        "INSERT INTO tracker_outbox(id,routing_key,body,created_at) "
                        "VALUES($1,'q.review',$2,now())",
                        task_id,
                        task.to_json(),
                    )
            else:
                await conn.execute(
                    "UPDATE ops_attempts SET status='failed',ended=$2,error=$3 WHERE id=$1",
                    lease,
                    now,
                    json.dumps({"type": event.payload.get("error_type", "unknown")}),
                )
                epoch_attempts = await conn.fetchval(
                    "SELECT count(*) FROM ops_attempts WHERE job_id=$1 AND chunk_id=$2 AND epoch=$3",
                    event.job_id,
                    event.chunk_id,
                    event.epoch,
                )
                if epoch_attempts < 3:
                    await conn.execute(
                        "UPDATE ops_chunks SET status='pending',updated=$3 WHERE job_id=$1 AND id=$2",
                        event.job_id,
                        event.chunk_id,
                        now,
                    )
                    task_id = str(uuid.uuid4())
                    task = Envelope(
                        task_id,
                        "sft.requested",
                        1,
                        event.job_id,
                        event.book_id,
                        event.chunk_id,
                        event.attempt,
                        event.epoch,
                        f"sft:{event.job_id}:{event.epoch}:{event.chunk_id}:{chunk['attempt'] + 1}",
                        {
                            "chunk": json.loads(chunk["input_ref"]),
                            "request": event.payload.get("request"),
                        },
                    )
                    await conn.execute(
                        "INSERT INTO tracker_outbox(id,routing_key,body,created_at) "
                        "VALUES($1,'q.sft',$2,now())",
                        task_id,
                        task.to_json(),
                    )
                else:
                    await conn.execute(
                        "UPDATE ops_chunks SET status='failed',updated=$3 WHERE job_id=$1 AND id=$2",
                        event.job_id,
                        event.chunk_id,
                        now,
                    )
                    await conn.execute(
                        "UPDATE ops_jobs SET status='failed',revision=revision+1,updated=$2 WHERE id=$1",
                        event.job_id,
                        now,
                    )
            await conn.execute(
                "INSERT INTO tracker_event_receipts(id,job_id,outcome) VALUES($1,$2,'accepted')",
                event.event_id,
                event.job_id,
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
