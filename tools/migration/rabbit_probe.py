"""Probe a disposable RabbitMQ stack; requires RABBITMQ_URL."""

import asyncio
import os
import time

import aio_pika

from tracker.rabbit import connect, declare, publish


async def main():
    if os.getenv("RABBIT_PROBE_DISPOSABLE") != "1":
        raise RuntimeError("probe purges test queues; set RABBIT_PROBE_DISPOSABLE=1")
    connection, channel = await connect(os.environ["RABBITMQ_URL"])
    try:
        await declare(channel)
        payload = b'{"probe":true}'
        await publish(channel, "q.events", payload)
        queue = await channel.get_queue("q.events")
        message = await queue.get(timeout=5)
        try:
            assert (
                message.body == payload
            ), "unexpected message in disposable test queue"
            await message.ack()
        except BaseException:
            await message.reject(requeue=True)
            raise
        print("RabbitMQ quorum topology, publish confirm, receive and ack: passed")
        retry_payload = b'{"probe":"retry"}'
        retry_queue = await channel.get_queue("q.ocr")
        retry_input = await channel.get_queue("q.ocr.retry")
        await retry_queue.purge()
        await retry_input.purge()
        await publish(channel, "q.ocr.retry", retry_payload)
        retry_message = None
        deadline = time.monotonic() + 40
        while retry_message is None and time.monotonic() < deadline:
            try:
                retry_message = await retry_queue.get()
            except aio_pika.exceptions.QueueEmpty:
                await asyncio.sleep(1)
        assert (
            retry_message is not None
        ), "retry message did not arrive within 40 seconds"
        try:
            assert (
                retry_message.body == retry_payload
            ), "retry did not route to OCR queue"
            await retry_message.ack()
        except BaseException:
            await retry_message.reject(requeue=True)
            raise
        print("RabbitMQ TTL retry routing to q.ocr: passed")
    finally:
        await connection.close()


if __name__ == "__main__":
    asyncio.run(main())
