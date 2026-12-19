"""Review Rabbit worker with durable result publication."""

import asyncio
import logging
import os
import uuid

import httpx

from packages.contracts import Envelope
from .core import execute
from .outbox import Outbox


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
    selection,
    objects,
    bucket,
    tracker_url,
    selection_url,
    token,
    outbox,
    flush_lock,
):
    import aio_pika

    queue = await channel.declare_queue(
        "q.review",
        durable=True,
        arguments={"x-queue-type": "quorum", "x-dead-letter-exchange": "book2sft.dead"},
    )
    await channel.set_qos(prefetch_count=1)
    async with queue.iterator() as messages:
        async for message in messages:
            try:
                event = Envelope.from_json(message.body)
                if event.event_type != "review.requested":
                    raise ValueError("unexpected Review message")
            except (ValueError, TypeError):
                await message.reject(requeue=False)
                continue
            try:
                lease = await claim(tracker, tracker_url, token, event)
            except Exception:
                logging.exception("Review claim failed")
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
                            routing_key="q.review.retry",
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
                result = await with_heartbeat(
                    execute(event, objects, bucket, selection, selection_url, token),
                    tracker,
                    tracker_url,
                    token,
                    event,
                    lease,
                )
                event_type, payload = "review.completed", {
                    "stage": "review",
                    "lease": lease,
                    **result,
                }
            except Exception as exc:
                logging.exception("Review execution failed")
                event_type, payload = "review.failed", {
                    "stage": "review",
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
                logging.exception("Review result remains in local outbox")


async def run():
    import aio_pika
    import boto3

    token = os.environ["OPS_SERVICE_TOKEN"]
    if not token:
        raise ValueError("OPS_SERVICE_TOKEN is required")
    bucket = os.environ["OPS_S3_BUCKET"]
    tracker_url = os.environ["TRACKER_URL"]
    selection_url = os.environ["SFT_ORCHESTRATOR_BASE_URL"]
    connection = await aio_pika.connect_robust(os.environ["RABBITMQ_URL"])
    channel = await connection.channel(publisher_confirms=True, on_return_raises=True)
    objects = boto3.client("s3", endpoint_url=os.getenv("OPS_S3_ENDPOINT") or None)
    outbox = Outbox(os.getenv("REVIEW_OUTBOX_DB", "/data/outbox.sqlite"))
    lock = asyncio.Lock()
    async with httpx.AsyncClient(timeout=httpx.Timeout(7200, connect=30)) as client:

        async def relay_loop():
            while True:
                try:
                    async with lock:
                        await outbox.flush(channel)
                except Exception:
                    logging.exception("Review result relay failed")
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
                    selection_url,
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
