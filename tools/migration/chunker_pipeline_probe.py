"""Disposable live Chunker result and SFT fan-out probe."""

import asyncio
import hashlib
import json
import os
import uuid

import aio_pika
import asyncpg
import boto3
from sqlalchemy import text

from backend.ops.db import Database
from backend.ops.store import Store
from packages.contracts import Envelope
from tracker.rabbit import connect
from tracker.claims import claim, heartbeat


async def main():
    if os.getenv("CHUNKER_PROBE_DISPOSABLE") != "1":
        raise RuntimeError("probe purges test queues; set CHUNKER_PROBE_DISPOSABLE=1")
    db = Database(os.environ["OPS_DATABASE_URL"])
    broker, channel = await connect(os.environ["RABBITMQ_URL"])
    objects = boto3.client("s3", endpoint_url=os.environ["OPS_S3_ENDPOINT"])
    bucket = "book2sft-ocr-probe"
    full = os.getenv("CHUNKER_PROBE_FULL") == "1"
    content = (
        b"%PDF-1.4\n%%EOF\n" if full else b'{"pages":[{"cells":[{"text":"probe"}]}]}'
    )
    digest = hashlib.sha256(content).hexdigest()
    input_key = uuid.uuid4().hex + "/" + digest
    objects.put_object(Bucket=bucket, Key=input_key, Body=content)
    jid = output_key = None
    sft_artifacts = []
    sft = os.getenv("CHUNKER_PROBE_SFT") == "1"
    review = os.getenv("CHUNKER_PROBE_REVIEW") == "1"
    publish = os.getenv("CHUNKER_PROBE_PUBLISH") == "1"
    try:
        for name in (
            "q.commands",
            "q.ocr",
            "q.chunker",
            "q.events",
            "q.sft",
            "q.review",
            "q.publish",
        ):
            await (await channel.get_queue(name)).purge()
        jid = await Store(db).create(
            "Chunker queue probe",
            {
                "input_type": "pdf" if full else "ocr_json",
                "filename": "probe.pdf" if full else "ocr.json",
                "input_object": {
                    "key": input_key,
                    "sha256": digest,
                    "size": len(content),
                },
            },
            "probe",
            "operator",
            "probe-" + uuid.uuid4().hex,
        )
        if publish:
            for _ in range(300):
                if (await Store(db).get(jid))["status"] == "completed":
                    break
                await asyncio.sleep(0.1)
            else:
                raise AssertionError("pipeline did not complete within 30 seconds")
            task = None
        else:
            queue = await channel.get_queue(
                "q.publish" if review else "q.review" if sft else "q.sft"
            )
            for _ in range(300):
                try:
                    message = await queue.get()
                    break
                except aio_pika.exceptions.QueueEmpty:
                    await asyncio.sleep(0.1)
            else:
                raise AssertionError("pipeline did not advance within 30 seconds")
            task = Envelope.from_json(message.body)
            await message.ack()
        if publish:
            pass
        elif review:
            assert (task.event_type, task.job_id) == ("publish.requested", jid)
        elif sft:
            assert (task.event_type, task.job_id) == ("review.requested", jid)
        else:
            assert (task.event_type, task.job_id, task.chunk_id) == (
                "sft.requested",
                jid,
                "probe-chunk-1",
            )
            assert task.payload["chunk"]["text"] == "probe"
            assert task.payload["request"]["mode"] == "instruction"
        async with db.transaction() as conn:
            stage = (
                await conn.execute(
                    text(
                        "SELECT status FROM ops_stages WHERE job_id=:id AND name='chunker'"
                    ),
                    {"id": jid},
                )
            ).scalar_one()
            chunk = (
                await conn.execute(
                    text(
                        "SELECT status FROM ops_chunks WHERE job_id=:id AND id='probe-chunk-1'"
                    ),
                    {"id": jid},
                )
            ).scalar_one()
            chunker_snapshot = (
                await conn.execute(
                    text(
                        "SELECT snapshot FROM ops_stages WHERE job_id=:id AND name='chunker'"
                    ),
                    {"id": jid},
                )
            ).scalar_one()
            chunker_id = json.loads(chunker_snapshot)["files"]["artifacts/chunks.jsonl"]
            artifact = (
                await conn.execute(
                    text("SELECT key FROM ops_artifacts WHERE id=:id"),
                    {"id": chunker_id},
                )
            ).scalar_one()
            receipt = (
                await conn.execute(
                    text(
                        "SELECT count(*) FROM tracker_event_receipts WHERE job_id=:id AND outcome='accepted'"
                    ),
                    {"id": jid},
                )
            ).scalar_one()
        expected_receipts = (
            (
                1
                + (2 if os.getenv("CHUNKER_PROBE_TWO") == "1" else 1)
                + (1 if review else 0)
                + (1 if publish else 0)
            )
            if sft
            else 1
        )
        if full:
            expected_receipts += 1
            async with db.transaction() as conn:
                ocr_status = (
                    await conn.execute(
                        text(
                            "SELECT status FROM ops_stages WHERE job_id=:id AND name='ocr'"
                        ),
                        {"id": jid},
                    )
                ).scalar_one()
            assert ocr_status == "completed"
        assert stage == "completed" and receipt == expected_receipts
        assert chunk == ("completed" if sft else "pending")
        if sft and os.getenv("CHUNKER_PROBE_TWO") == "1":
            async with db.transaction() as conn:
                counts = (
                    await conn.execute(
                        text(
                            "SELECT count(*) AS total,count(*) FILTER (WHERE status='completed') AS done "
                            "FROM ops_chunks WHERE job_id=:id"
                        ),
                        {"id": jid},
                    )
                ).one()
            assert tuple(counts) == (2, 2)
        if os.getenv("CHUNKER_PROBE_CLAIM_SFT") == "1":
            pool = await asyncpg.create_pool(os.environ["TRACKER_DATABASE_URL"])
            try:
                lease = await claim(pool, task)
                assert lease and await heartbeat(pool, task, lease)
                assert await claim(pool, task) is None
            finally:
                await pool.close()
        output_key = artifact
        if sft:
            async with db.transaction() as conn:
                sft_stage = (
                    await conn.execute(
                        text(
                            "SELECT status FROM ops_stages WHERE job_id=:id AND name='sft'"
                        ),
                        {"id": jid},
                    )
                ).scalar_one()
                sft_artifacts = (
                    (
                        await conn.execute(
                            text(
                                "SELECT key FROM ops_artifacts WHERE job_id=:id AND key<>:key"
                            ),
                            {"id": jid, "key": output_key},
                        )
                    )
                    .scalars()
                    .all()
                )
            assert sft_stage == "completed"
            if review:
                async with db.transaction() as conn:
                    review_row = (
                        await conn.execute(
                            text(
                                "SELECT status,snapshot FROM ops_stages WHERE job_id=:id AND name='review'"
                            ),
                            {"id": jid},
                        )
                    ).one()
                    pdf_id = json.loads(review_row.snapshot)["files"][
                        "review/review_selected.pdf"
                    ]
                    pdf_key = (
                        await conn.execute(
                            text("SELECT key FROM ops_artifacts WHERE id=:id"),
                            {"id": pdf_id},
                        )
                    ).scalar_one()
                assert review_row.status == "completed"
                with objects.get_object(Bucket=bucket, Key=pdf_key)["Body"] as body:
                    assert body.read(4) == b"%PDF"
                if publish:
                    async with db.transaction() as conn:
                        final_stage = (
                            await conn.execute(
                                text(
                                    "SELECT status FROM ops_stages WHERE job_id=:id AND name='publish'"
                                ),
                                {"id": jid},
                            )
                        ).scalar_one()
                        receipt = (
                            await conn.execute(
                                text(
                                    "SELECT status FROM ops_book_receipts WHERE job_id=:id"
                                ),
                                {"id": jid},
                            )
                        ).scalar_one()
                    assert (final_stage, receipt) == ("completed", "completed")
                    print(
                        "PDF -> OCR -> Chunker -> SFT -> Review PDF -> Publish -> completed job: passed"
                        if full
                        else "Chunker -> SFT -> Review PDF -> Publish -> completed job: passed"
                    )
                else:
                    print(
                        "Chunker -> SFT -> Review selection/PDF -> Publish task: passed"
                    )
            else:
                print("Chunker -> Tracker -> SFT /run -> fan-in -> Review task: passed")
        else:
            print("Chunker queue -> HTTP -> checksum -> Tracker -> SFT fan-out: passed")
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
                    "ops_artifacts",
                    "ops_attempts",
                    "ops_book_receipts",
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
        objects.delete_object(Bucket=bucket, Key=input_key)
        if output_key:
            objects.delete_object(Bucket=bucket, Key=output_key)
        for key in sft_artifacts:
            objects.delete_object(Bucket=bucket, Key=key)
        await broker.close()
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
