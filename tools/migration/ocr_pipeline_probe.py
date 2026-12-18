"""Probe OCR queue, claim, external HTTP, MinIO, and worker outbox."""

import asyncio
import hashlib
import os
import uuid

import aio_pika
import boto3
from botocore.exceptions import ClientError

from backend.ops.db import Database
from backend.ops.store import Store
from packages.contracts import Envelope
from tracker.rabbit import connect, publish


async def main():
    if os.getenv("OCR_PROBE_DISPOSABLE") != "1":
        raise RuntimeError("probe purges test queues; set OCR_PROBE_DISPOSABLE=1")
    db = Database(os.environ["OPS_DATABASE_URL"])
    broker, channel = await connect(os.environ["RABBITMQ_URL"])
    objects = boto3.client("s3", endpoint_url=os.environ["OPS_S3_ENDPOINT"])
    bucket = "book2sft-ocr-probe"
    try:
        objects.head_bucket(Bucket=bucket)
    except ClientError as exc:
        if exc.response["Error"]["Code"] not in {"404", "NoSuchBucket"}:
            raise
        objects.create_bucket(Bucket=bucket)
    pdf = b"%PDF-1.4\n%%EOF\n"
    digest = hashlib.sha256(pdf).hexdigest()
    input_key = uuid.uuid4().hex + "/" + digest
    objects.put_object(Bucket=bucket, Key=input_key, Body=pdf)
    jid = None
    output_key = None
    next_task_id = None
    tracker_events = os.getenv("OCR_PROBE_TRACKER_EVENTS") == "1"
    try:
        for name in ("q.commands", "q.ocr", "q.events", "q.chunker"):
            await (await channel.get_queue(name)).purge()
        await db.migrate()
        jid = await Store(db).create(
            "OCR queue probe",
            {
                "input_type": "pdf",
                "filename": "probe.pdf",
                "input_object": {"key": input_key, "sha256": digest, "size": len(pdf)},
            },
            "probe",
            "operator",
            "probe-" + uuid.uuid4().hex,
        )
        queue = await channel.get_queue("q.chunker" if tracker_events else "q.events")
        message = None
        for _ in range(200):
            try:
                message = await queue.get()
                break
            except aio_pika.exceptions.QueueEmpty:
                await asyncio.sleep(0.1)
        assert message is not None, "OCR pipeline did not publish within 20 seconds"
        result = Envelope.from_json(message.body)
        expected_type = "chunker.requested" if tracker_events else "ocr.completed"
        assert (result.event_type, result.job_id, result.epoch) == (
            expected_type,
            jid,
            1,
        ), result
        await message.ack()
        manifest = result.payload["input_object" if tracker_events else "artifact"]
        output_key = manifest["key"]
        with objects.get_object(Bucket=bucket, Key=output_key)["Body"] as body:
            output = body.read()
        assert hashlib.sha256(output).hexdigest() == manifest["sha256"]
        assert b"probe" in output
        if tracker_events:
            async with db.transaction() as conn:
                from sqlalchemy import text

                status = (
                    await conn.execute(
                        text(
                            "SELECT status FROM ops_stages WHERE job_id=:id AND name='ocr'"
                        ),
                        {"id": jid},
                    )
                ).scalar_one()
                next_task_id = (
                    await conn.execute(
                        text(
                            "SELECT id FROM tracker_outbox WHERE routing_key='q.chunker'"
                        )
                    )
                ).scalar_one()
                receipt = (
                    await conn.execute(
                        text(
                            "SELECT outcome FROM tracker_event_receipts WHERE job_id=:id"
                        ),
                        {"id": jid},
                    )
                ).scalar_one()
                receipt_id = (
                    await conn.execute(
                        text(
                            "SELECT id FROM tracker_event_receipts " "WHERE job_id=:id"
                        ),
                        {"id": jid},
                    )
                ).scalar_one()
                lease = (
                    await conn.execute(
                        text(
                            "SELECT lease FROM ops_stages WHERE job_id=:id AND name='ocr'"
                        ),
                        {"id": jid},
                    )
                ).scalar_one()
            assert (status, receipt) == ("completed", "accepted")
            record = await Store(db).get(jid)
            duplicate = Envelope(
                receipt_id,
                "ocr.completed",
                1,
                jid,
                record["book_id"],
                None,
                1,
                1,
                "probe-duplicate",
                {"stage": "ocr", "lease": lease, "artifact": manifest},
            )
            await publish(channel, "q.events", duplicate.to_json())
            await asyncio.sleep(0.5)
            await Store(db).command(
                jid, "cancel", "probe", "operator", "cancel-" + uuid.uuid4().hex
            )
            for _ in range(50):
                if (await Store(db).get(jid))["status"] == "cancelled":
                    break
                await asyncio.sleep(0.1)
            else:
                raise AssertionError("cancel did not settle")
            late_id = str(uuid.uuid4())
            late = Envelope(
                late_id,
                "ocr.completed",
                1,
                jid,
                record["book_id"],
                None,
                1,
                1,
                "probe-late",
                {"stage": "ocr", "lease": lease, "artifact": manifest},
            )
            objects.delete_object(Bucket=bucket, Key=output_key)
            await publish(channel, "q.events", late.to_json())
            for _ in range(50):
                async with db.transaction() as conn:
                    outcome = (
                        await conn.execute(
                            text(
                                "SELECT outcome FROM tracker_event_receipts "
                                "WHERE id=:id"
                            ),
                            {"id": late_id},
                        )
                    ).scalar_one_or_none()
                if outcome:
                    break
                await asyncio.sleep(0.1)
            assert outcome == "discarded"
            async with db.transaction() as conn:
                assert (
                    await conn.execute(
                        text(
                            "SELECT count(*) FROM tracker_event_receipts "
                            "WHERE job_id=:id"
                        ),
                        {"id": jid},
                    )
                ).scalar_one() == 2
                assert (
                    await conn.execute(
                        text(
                            "SELECT count(*) FROM tracker_outbox WHERE routing_key='q.chunker'"
                        )
                    )
                ).scalar_one() == 1
            print(
                "OCR result -> Tracker checksum, dedup and late-result fence -> Chunker task: passed"
            )
        else:
            print(
                "OCR queue -> claim+ack -> OCR HTTP -> MinIO -> durable q.events: passed"
            )
    finally:
        if jid:
            async with db.transaction() as conn:
                from sqlalchemy import text

                bid = (
                    await conn.execute(
                        text("SELECT book_id FROM ops_jobs WHERE id=:id"), {"id": jid}
                    )
                ).scalar_one()
                rows = (
                    await conn.execute(
                        text(
                            "SELECT id,body FROM tracker_outbox WHERE routing_key='q.ocr'"
                        )
                    )
                ).all()
                task_ids = [
                    row.id for row in rows if Envelope.from_json(row.body).job_id == jid
                ]
                for task_id in task_ids:
                    await conn.execute(
                        text("DELETE FROM tracker_outbox WHERE id=:id"), {"id": task_id}
                    )
                if next_task_id:
                    await conn.execute(
                        text("DELETE FROM tracker_outbox WHERE id=:id"),
                        {"id": next_task_id},
                    )
                await conn.execute(
                    text(
                        "DELETE FROM tracker_outbox WHERE id IN "
                        "(SELECT id FROM ops_commands WHERE job_id=:id)"
                    ),
                    {"id": jid},
                )
                await conn.execute(
                    text("DELETE FROM tracker_event_receipts WHERE job_id=:id"),
                    {"id": jid},
                )
                await conn.execute(
                    text("DELETE FROM ops_artifacts WHERE job_id=:id"), {"id": jid}
                )
                for table in (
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
        await broker.close()
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
