"""Chunker Rabbit worker with durable result publication."""

import asyncio
import hashlib
import logging
import os
import re
import tempfile
import uuid

import httpx

from packages.contracts import Envelope
from .http import chunk
from .outbox import Outbox


KEY = re.compile(r"^[a-f0-9]{32}/[a-f0-9]{64}$")


def download(objects, bucket, manifest, stream):
    key, expected = manifest["key"], manifest["sha256"]
    if not KEY.fullmatch(key) or key.split("/")[1] != expected:
        raise ValueError("invalid input manifest")
    digest, size = hashlib.sha256(), 0
    body = objects.get_object(Bucket=bucket, Key=key)["Body"]
    try:
        for part in body.iter_chunks(chunk_size=1024 * 1024):
            size += len(part)
            if size > 500 * 1024 * 1024:
                raise ValueError("input exceeds 500 MiB")
            digest.update(part)
            stream.write(part)
    finally:
        body.close()
    if digest.hexdigest() != expected:
        raise ValueError("input checksum mismatch")
    stream.seek(0)


def upload(objects, bucket, data):
    digest = hashlib.sha256(data).hexdigest()
    key = uuid.uuid4().hex + "/" + digest
    objects.put_object(
        Bucket=bucket, Key=key, Body=data, Metadata={"sha256": digest}, IfNoneMatch="*"
    )
    return {"key": key, "sha256": digest, "size": len(data)}


async def claim(client, tracker_url, token, event):
    response = await client.post(
        tracker_url.rstrip("/") + "/internal/claims",
        content=event.to_json(),
        headers={"X-Service-Token": token},
        timeout=10,
    )
    if response.status_code == 409:
        return None
    response.raise_for_status()
    return response.json()["lease"]


async def execute(event, objects, bucket, client, chunker_url, token):
    manifest = event.payload["input_object"]
    with tempfile.SpooledTemporaryFile(max_size=10 * 1024 * 1024) as stream:
        await asyncio.to_thread(download, objects, bucket, manifest, stream)
        headers = {
            "X-Service-Token": token,
            "X-Operation-ID": f"chunker:{event.job_id}:{event.attempt}:chunk",
            "X-Input-SHA256": manifest["sha256"],
            "X-Book-ID": event.book_id,
            "X-Job-ID": event.job_id,
        }
        result = await chunk(
            client,
            chunker_url,
            stream.read(),
            headers,
        )
    return await asyncio.to_thread(upload, objects, bucket, result)


async def with_heartbeat(work, client, tracker_url, token, event, lease):
    task = asyncio.create_task(work)
    try:
        while True:
            try:
                return await asyncio.wait_for(asyncio.shield(task), timeout=30)
            except asyncio.TimeoutError:
                response = await client.post(
                    tracker_url.rstrip("/") + "/internal/heartbeats/" + lease,
                    content=event.to_json(),
                    headers={"X-Service-Token": token},
                    timeout=10,
                )
                response.raise_for_status()
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def consume(
    channel,
    tracker,
    chunker,
    objects,
    bucket,
    tracker_url,
    chunker_url,
    token,
    outbox,
    flush_lock,
):
    import aio_pika

    queue = await channel.declare_queue(
        "q.chunker",
        durable=True,
        arguments={"x-queue-type": "quorum", "x-dead-letter-exchange": "book2sft.dead"},
    )
    await channel.set_qos(prefetch_count=1)
    async with queue.iterator() as messages:
        async for message in messages:
            try:
                event = Envelope.from_json(message.body)
                if event.event_type != "chunker.requested":
                    raise ValueError("unexpected Chunker message")
            except (ValueError, TypeError):
                await message.reject(requeue=False)
                continue
            try:
                lease = await claim(tracker, tracker_url, token, event)
            except Exception:
                logging.exception("Chunker claim failed")
                try:
                    retries = int((message.headers or {}).get("x-retry-count", 0))
                except (TypeError, ValueError):
                    retries = 2
                if retries >= 2:
                    await message.reject(requeue=False)
                else:
                    try:
                        confirmation = await channel.default_exchange.publish(
                            aio_pika.Message(
                                body=message.body,
                                headers={"x-retry-count": retries + 1},
                                delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
                            ),
                            routing_key="q.chunker.retry",
                            mandatory=True,
                        )
                        if confirmation is False:
                            raise RuntimeError("retry publication was not confirmed")
                    except Exception:
                        await message.reject(requeue=True)
                    else:
                        await message.ack()
                continue
            await message.ack()
            if lease is None:
                continue
            try:
                artifact = await with_heartbeat(
                    execute(event, objects, bucket, chunker, chunker_url, token),
                    tracker,
                    tracker_url,
                    token,
                    event,
                    lease,
                )
                event_type, payload = "chunker.completed", {
                    "stage": "chunker",
                    "lease": lease,
                    "artifact": artifact,
                }
            except Exception as exc:
                logging.exception("Chunker execution failed")
                event_type, payload = "chunker.failed", {
                    "stage": "chunker",
                    "lease": lease,
                    "error_type": type(exc).__name__,
                }
            event_id = str(uuid.uuid4())
            result = Envelope(
                event_id,
                event_type,
                1,
                event.job_id,
                event.book_id,
                None,
                event.attempt,
                event.epoch,
                event.idempotency_key + ":" + lease,
                payload,
            )
            outbox.add(event_id, result.to_json())
            try:
                async with flush_lock:
                    await outbox.flush(channel)
            except Exception:
                logging.exception("Chunker result remains in local outbox")


async def run():
    import aio_pika
    import boto3

    token = os.environ["OPS_SERVICE_TOKEN"]
    if not token:
        raise ValueError("OPS_SERVICE_TOKEN is required")
    bucket = os.environ["OPS_S3_BUCKET"]
    tracker_url = os.environ["TRACKER_URL"]
    chunker_url = os.environ["CHUNKER_BASE_URL"]
    connection = await aio_pika.connect_robust(os.environ["RABBITMQ_URL"])
    channel = await connection.channel(publisher_confirms=True, on_return_raises=True)
    objects = boto3.client("s3", endpoint_url=os.getenv("OPS_S3_ENDPOINT") or None)
    outbox = Outbox(os.getenv("CHUNKER_OUTBOX_DB", "/data/outbox.sqlite"))
    lock = asyncio.Lock()
    async with httpx.AsyncClient(timeout=httpx.Timeout(7200, connect=30)) as client:

        async def relay_loop():
            while True:
                try:
                    async with lock:
                        await outbox.flush(channel)
                except Exception:
                    logging.exception("Chunker result relay failed")
                await asyncio.sleep(1)

        try:
            await asyncio.gather(
                relay_loop(),
                consume(
                    channel,
                    client,
                    client,
                    objects,
                    bucket,
                    tracker_url,
                    chunker_url,
                    token,
                    outbox,
                    lock,
                ),
            )
        finally:
            outbox.close()
            await connection.close()


if __name__ == "__main__":
    asyncio.run(run())
