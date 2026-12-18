"""Probe a disposable RabbitMQ stack; requires RABBITMQ_URL."""

import asyncio
import os

from tracker.rabbit import connect, declare, publish


async def main():
    connection, channel = await connect(os.environ['RABBITMQ_URL'])
    try:
        await declare(channel)
        payload = b'{"probe":true}'
        await publish(channel, 'q.events', payload)
        queue = await channel.get_queue('q.events')
        message = await queue.get(timeout=5)
        try:
            assert message.body == payload, 'unexpected message in disposable test queue'
            await message.ack()
        except BaseException:
            await message.reject(requeue=True)
            raise
        print('RabbitMQ quorum topology, publish confirm, receive and ack: passed')
    finally:
        await connection.close()


if __name__ == '__main__':
    asyncio.run(main())
