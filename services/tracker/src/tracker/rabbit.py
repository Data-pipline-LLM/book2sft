"""RabbitMQ topology and confirmed publication owned by Tracker."""

QUEUES = ('q.ocr', 'q.chunker', 'q.sft', 'q.review', 'q.publish',
          'q.events', 'q.commands')


async def connect(url: str):
    import aio_pika

    connection = await aio_pika.connect_robust(url)
    return connection, await connection.channel(publisher_confirms=True)


async def declare(channel):
    import aio_pika

    dead = await channel.declare_exchange('book2sft.dead', aio_pika.ExchangeType.DIRECT,
                                          durable=True)
    for name in QUEUES:
        await channel.declare_queue(name, durable=True, arguments={
            'x-queue-type': 'quorum', 'x-dead-letter-exchange': 'book2sft.dead',
        })
        dlq = await channel.declare_queue(name + '.dlq', durable=True,
                                          arguments={'x-queue-type': 'quorum'})
        await dlq.bind(dead, routing_key=name)


async def publish(channel, queue: str, message: bytes):
    import aio_pika

    if queue not in QUEUES:
        raise ValueError('unknown queue')
    result = await channel.default_exchange.publish(
        aio_pika.Message(body=message, delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
                         content_type='application/json'), routing_key=queue, mandatory=True)
    if result is False:
        raise RuntimeError('RabbitMQ did not confirm publication')
