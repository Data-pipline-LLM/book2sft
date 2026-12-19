"""Atomic stage claims with epoch and lease fencing."""

import json
import time
import uuid

from packages.contracts import Envelope


PREVIOUS = {"ocr": None, "chunker": "ocr", "review": "sft", "publish": "review"}


async def claim(pool, event: Envelope) -> str | None:
    stage = event.event_type.removesuffix(".requested")
    if stage == "sft" and event.event_type == "sft.requested":
        return await claim_sft(pool, event)
    if stage not in PREVIOUS or event.event_type != stage + ".requested":
        raise ValueError("unsupported stage claim")
    now = time.time()
    async with pool.acquire() as conn:
        async with conn.transaction():
            job = await conn.fetchrow(
                "SELECT j.id,j.book_id,j.status,j.epoch,j.attempt,j.config,o.engine "
                "FROM ops_jobs j JOIN ops_job_owners o ON o.job_id=j.id "
                "WHERE j.id=$1 FOR UPDATE OF j",
                event.job_id,
            )
            if not job or job["engine"] != "rabbit" or job["book_id"] != event.book_id:
                return None
            if (
                job["status"] != "running"
                or job["epoch"] != event.epoch
                or job["attempt"] != event.attempt
            ):
                return None
            config = json.loads(job["config"])
            if stage == "ocr" and event.payload.get("input_object") != config.get(
                "input_object"
            ):
                return None
            previous = PREVIOUS[stage]
            if previous and not (
                stage == "chunker" and config.get("input_type") == "ocr_json"
            ):
                done = await conn.fetchval(
                    "SELECT status FROM ops_stages " "WHERE job_id=$1 AND name=$2",
                    job["id"],
                    previous,
                )
                if done != "completed":
                    return None
            row = await conn.fetchrow(
                "SELECT status,updated,snapshot FROM ops_stages "
                "WHERE job_id=$1 AND name=$2 FOR UPDATE",
                job["id"],
                stage,
            )
            if row and (
                row["status"] == "completed"
                or row["status"] == "failed"
                or row["status"] == "running"
                and row["updated"] > now - 120
            ):
                return None
            lease = uuid.uuid4().hex
            retries = json.loads(row["snapshot"]).get("retries", 0) if row else 0
            snapshot = json.dumps(
                {"task": event.to_json().decode(), "retries": retries}
            )
            if row:
                await conn.execute(
                    "UPDATE ops_stages SET status='running',lease=$3,"
                    "started=$4,updated=$4,ended=NULL,snapshot=$5 WHERE job_id=$1 AND name=$2",
                    job["id"],
                    stage,
                    lease,
                    now,
                    snapshot,
                )
            else:
                await conn.execute(
                    "INSERT INTO ops_stages "
                    "(job_id,name,status,snapshot,lease,started,updated) "
                    "VALUES($1,$2,$3,$4,$5,$6,$6)",
                    job["id"],
                    stage,
                    "running",
                    snapshot,
                    lease,
                    now,
                )
            return lease


async def claim_sft(pool, event: Envelope) -> str | None:
    if not event.chunk_id or not isinstance(event.payload.get("chunk"), dict):
        raise ValueError("SFT chunk payload missing")
    now = time.time()
    async with pool.acquire() as conn:
        async with conn.transaction():
            job = await conn.fetchrow(
                "SELECT j.id,j.book_id,j.status,j.epoch,j.attempt,o.engine "
                "FROM ops_jobs j JOIN ops_job_owners o ON o.job_id=j.id "
                "WHERE j.id=$1 FOR UPDATE OF j",
                event.job_id,
            )
            if not job or job["engine"] != "rabbit" or job["book_id"] != event.book_id:
                return None
            if (
                job["status"] != "running"
                or job["epoch"] != event.epoch
                or job["attempt"] != event.attempt
            ):
                return None
            done = await conn.fetchval(
                "SELECT status FROM ops_stages WHERE job_id=$1 AND name='chunker'",
                event.job_id,
            )
            if done != "completed":
                return None
            row = await conn.fetchrow(
                "SELECT status,attempt,input_ref,updated FROM ops_chunks "
                "WHERE job_id=$1 AND id=$2 FOR UPDATE",
                event.job_id,
                event.chunk_id,
            )
            if not row or json.loads(row["input_ref"]) != event.payload["chunk"]:
                return None
            if row["status"] in {"completed", "failed"} or (
                row["status"] == "running" and row["updated"] > now - 120
            ):
                return None
            lease = str(uuid.uuid4())
            number = row["attempt"] + 1
            await conn.execute(
                "UPDATE ops_attempts SET status='interrupted',ended=$3 "
                "WHERE job_id=$1 AND chunk_id=$2 AND status='running'",
                event.job_id,
                event.chunk_id,
                now,
            )
            await conn.execute(
                "UPDATE ops_chunks SET status='running',attempt=$3,updated=$4 "
                "WHERE job_id=$1 AND id=$2",
                event.job_id,
                event.chunk_id,
                number,
                now,
            )
            await conn.execute(
                "INSERT INTO ops_attempts(id,job_id,chunk_id,number,epoch,worker,status,started,trace_id,input_ref) "
                "VALUES($1,$2,$3,$4,$5,$6,'running',$7,$8,$9)",
                lease,
                event.job_id,
                event.chunk_id,
                number,
                event.epoch,
                "sft-worker",
                now,
                uuid.uuid4().hex,
                event.to_json().decode(),
            )
            return lease


async def heartbeat(pool, event: Envelope, lease: str) -> bool:
    stage = event.event_type.removesuffix(".requested")
    if (
        stage == "sft"
        and event.event_type == "sft.requested"
        and event.chunk_id
        and lease
    ):
        async with pool.acquire() as conn:
            updated = await conn.fetchval(
                "UPDATE ops_chunks c SET updated=$5 FROM ops_attempts a,ops_jobs j "
                "WHERE c.job_id=j.id AND a.job_id=j.id AND a.chunk_id=c.id "
                "AND c.job_id=$1 AND c.id=$2 AND a.id=$3 AND a.status='running' "
                "AND c.attempt=a.number "
                "AND j.epoch=$4 AND j.status IN ('running','pause_requested') RETURNING c.id",
                event.job_id,
                event.chunk_id,
                lease,
                event.epoch,
                time.time(),
            )
        return updated is not None
    if stage not in PREVIOUS or not lease:
        return False
    async with pool.acquire() as conn:
        updated = await conn.fetchval(
            "UPDATE ops_stages s SET updated=$5 FROM ops_jobs j "
            "WHERE s.job_id=j.id AND s.job_id=$1 AND s.name=$2 AND s.lease=$3 "
            "AND s.status='running' AND j.epoch=$4 "
            "AND j.status IN ('running','pause_requested') "
            "RETURNING s.lease",
            event.job_id,
            stage,
            lease,
            event.epoch,
            time.time(),
        )
    return updated is not None
