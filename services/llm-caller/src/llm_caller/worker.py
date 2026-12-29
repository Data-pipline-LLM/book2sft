"""Consume model RPCs; keep each Rabbit delivery unacked through response publication."""

import asyncio
import json
import logging
import os

import httpx

from packages.contracts import LLMRequest, LLMResponse
from .core import AdaptiveWindow, MultiLevelQueue


TRANSIENT = {408, 429, 500, 502, 503, 504}
MAX_INTERNAL_REQUEUES = 4


async def call_model(client, request: LLMRequest, base: str, api_key: str):
    root = base.rstrip("/")
    if not root.endswith("/v1"):
        root += "/v1"
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    try:
        response = await client.request(
            "GET" if request.body is None else "POST",
            root + request.path.removeprefix("/v1"),
            headers=headers,
            json=request.body,
        )
        body = response.json()
        if not isinstance(body, dict):
            raise ValueError("model response is not a JSON object")
        return response.status_code, body, response.status_code in TRANSIENT
    except Exception as exc:
        # Proxy transports (for example socksio.ProtocolError) are not
        # httpx.HTTPError subclasses. Treat every transport/protocol failure as
        # a bounded retryable upstream error instead of escaping to the
        # infinite requeue handler in Caller.process.
        return 502, {"error": {"message": type(exc).__name__}}, True


class Caller:
    def __init__(
        self, channel, client, profiles: dict, maximum: int, initial: int | None = None
    ):
        self.channel = channel
        self.client = client
        self.profiles = profiles
        self.window = AdaptiveWindow(maximum, initial)
        self.pending = MultiLevelQueue()
        self.condition = asyncio.Condition()
        self.active = 0
        self.completed = 0
        self.failed = 0
        self.retries = 0
        self.clients = {}

    def client_id(self, request):
        return request.profile + ":" + request.reply_to.rsplit(".", 1)[-1][:8]

    async def put(self, message, request, failures=0):
        async with self.condition:
            self.clients.setdefault(
                self.client_id(request), {"active": 0, "completed": 0, "failed": 0}
            )
            self.pending.put((message, request, failures), failures)
            self.condition.notify()

    async def delayed_put(self, message, request, failures):
        await asyncio.sleep(min(2 ** (failures - 1), 16))
        await self.put(message, request, failures)

    async def dispatch(self):
        while True:
            async with self.condition:
                await self.condition.wait_for(
                    lambda: self.pending and self.active < self.window.size
                )
                item = self.pending.get()
                self.active += 1
            asyncio.create_task(self.process(*item))

    async def process(self, message, request, failures):
        import aio_pika

        client = self.clients.setdefault(
            self.client_id(request), {"active": 0, "completed": 0, "failed": 0}
        )
        client["active"] += 1
        try:
            base, key = self.profiles[request.profile]
            status, body, retryable = await call_model(self.client, request, base, key)
            if status == 200:
                self.window.success()
                self.completed += 1
                client["completed"] += 1
            elif status == 502:
                self.window.timeout()
            else:
                self.window.overload()
            if retryable and failures < 4:
                confirmation = await self.channel.default_exchange.publish(
                    aio_pika.Message(
                        body=request.to_json(),
                        headers={"x-llm-failures": failures + 1},
                        delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
                        content_type="application/json",
                        correlation_id=request.request_id,
                    ),
                    routing_key="q.llm.retry",
                    mandatory=True,
                )
                if confirmation is False:
                    raise RuntimeError("LLM retry publication was not confirmed")
                self.retries += 1
                client["retried"] = client.get("retried", 0) + 1
                await message.ack()
                return

            result = LLMResponse(request.request_id, 1, status, body)
            if status != 200:
                self.failed += 1
                client["failed"] += 1
            confirmation = await self.channel.default_exchange.publish(
                aio_pika.Message(
                    body=result.to_json(),
                    delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
                    content_type="application/json",
                    correlation_id=request.request_id,
                ),
                routing_key=request.reply_to,
                mandatory=True,
            )
            if confirmation is False:
                raise RuntimeError("LLM response publication was not confirmed")
            await message.ack()
        except Exception:
            logging.exception("LLM RPC failed before confirmed response")
            headers = getattr(message, "headers", None) or {}
            try:
                requeues = int(headers.get("x-llm-requeues", 0))
            except (TypeError, ValueError):
                requeues = MAX_INTERNAL_REQUEUES
            try:
                failure_level = int(headers.get("x-llm-failures", 0))
            except (TypeError, ValueError):
                failure_level = 0
            if requeues < MAX_INTERNAL_REQUEUES:
                # Preserve retry-level messages on their matching queue; the
                # regular consumer rejects x-llm-failures messages by design.
                route = (
                    "q.llm.retry"
                    if 1 <= failure_level <= 4
                    else "q.llm.requests"
                )
                try:
                    confirmation = await self.channel.default_exchange.publish(
                        aio_pika.Message(
                            body=request.to_json(),
                            headers={**headers, "x-llm-requeues": requeues + 1},
                            delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
                            content_type="application/json",
                            correlation_id=request.request_id,
                        ),
                        routing_key=route,
                        mandatory=True,
                    )
                    if confirmation is False:
                        raise RuntimeError("LLM internal requeue was not confirmed")
                except Exception:
                    logging.exception("LLM RPC internal requeue failed")
                    try:
                        await message.reject(requeue=True)
                    except Exception:
                        logging.exception("LLM RPC requeue failed")
                else:
                    self.retries += 1
                    client["retried"] = client.get("retried", 0) + 1
                    await message.ack()
            else:
                result = LLMResponse(
                    request.request_id,
                    1,
                    502,
                    {"error": {"message": "LLM caller internal error"}},
                )
                try:
                    confirmation = await self.channel.default_exchange.publish(
                        aio_pika.Message(
                            body=result.to_json(),
                            delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
                            content_type="application/json",
                            correlation_id=request.request_id,
                        ),
                        routing_key=request.reply_to,
                        mandatory=True,
                    )
                    if confirmation is False:
                        raise RuntimeError(
                            "LLM failure response publication was not confirmed"
                        )
                except Exception:
                    # The requester's reply queue is gone (or publication is
                    # otherwise undeliverable). Requeueing forever would loop
                    # model calls for a response nobody can receive; drop it.
                    logging.exception(
                        "LLM RPC failure response publication failed; dropping request"
                    )
                    try:
                        await message.reject(requeue=False)
                    except Exception:
                        logging.exception("LLM RPC drop failed")
                else:
                    self.failed += 1
                    client["failed"] += 1
                    await message.ack()
        finally:
            async with self.condition:
                self.active -= 1
                client["active"] -= 1
                self.condition.notify()




# from your_module import Caller, LLMRequest

class HealthCheckHandler:

    def __init__(self):
        self.caller = None

    async def __call__(self, reader, writer):
        line = await reader.readline()
        if b"/internal/metrics" in line and self.caller is not None:
            caller = self.caller
            body = json.dumps(
                {
                    "capacity": caller.window.size,
                    "max_concurrency": caller.window.maximum,
                    "target_reached": caller.window.size >= caller.window.maximum,
                    "active": caller.active,
                    "queued": sum(len(level) for level in caller.pending.levels),
                    "queue_limit": getattr(caller, "queue_limit", None),
                    "total_completed": caller.completed,
                    "total_failed": caller.failed,
                    "total_retries": caller.retries,
                    "total_rejected": 0,
                    "clients": {
                        name: {
                            **values,
                            "queued": sum(
                                1
                                for level in caller.pending.levels
                                for _, req, _ in level
                                if caller.client_id(req) == name
                            ),
                        }
                        for name, values in caller.clients.items()
                    },
                }
            ).encode()
        else:
            body = b"OK"

        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
            + str(len(body)).encode()
            + b"\r\n\r\n"
            + body
        )
        await writer.drain()
        writer.close()
        await writer.wait_closed()


async def consume(source, caller, retry=False):

    async with source.iterator() as messages:
        async for message in messages:
            try:
                request = LLMRequest.from_json(message.body)
                failures = int(
                    (message.headers or {}).get("x-llm-failures", 0)
                )
                if retry != (1 <= failures <= 4):
                    raise ValueError("invalid LLM retry level")
            except (ValueError, TypeError):
                await message.reject(requeue=False)
                continue

            if retry:
                await caller.delayed_put(message, request, failures)
            else:
                await caller.put(message, request)


async def run():
    import aio_pika

    profiles = {}
    for name in ("chunker", "sft"):
        base = os.getenv(f"LLM_{name.upper()}_BASE_URL") or os.getenv("LLM_BASE_URL")
        if not base:
            raise ValueError(f"LLM_{name.upper()}_BASE_URL or LLM_BASE_URL is required")
        profiles[name] = (
            base,
            os.getenv(f"LLM_{name.upper()}_API_KEY") or os.getenv("LLM_API_KEY", ""),
        )

    maximum = int(os.getenv("LLM_CALLER_MAX_CONCURRENCY", "32"))
    initial = int(os.getenv("LLM_CALLER_INITIAL_CONCURRENCY", str(min(4, maximum))))
    queue_limit = int(os.getenv("LLM_CALLER_QUEUE_LIMIT", "32"))

    if not 1 <= initial <= maximum <= 1024 or not 1 <= queue_limit <= 10000:
        raise ValueError("invalid LLM caller concurrency or queue limit")

    connection = await aio_pika.connect_robust(os.environ["RABBITMQ_URL"])
    try:
        channel = await connection.channel(
            publisher_confirms=True, on_return_raises=True
        )
        await channel.set_qos(prefetch_count=queue_limit)
        queue = await channel.declare_queue(
            "q.llm.requests", durable=True, arguments={"x-queue-type": "quorum"}
        )

        retry_channel = await connection.channel(
            publisher_confirms=True, on_return_raises=True
        )
        await retry_channel.set_qos(prefetch_count=queue_limit)
        retry_queue = await retry_channel.declare_queue(
            "q.llm.retry", durable=True, arguments={"x-queue-type": "quorum"}
        )


        handler = HealthCheckHandler()
        server = await asyncio.start_server(handler, "0.0.0.0", 8082)

        http_timeout = float(os.getenv("LLM_CALLER_HTTP_TIMEOUT", "600"))
        if not 1 <= http_timeout <= 7200:
            raise ValueError("invalid LLM caller HTTP timeout")
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(http_timeout, connect=30),
            trust_env=False
        ) as client:
            caller = Caller(channel, client, profiles, maximum, initial)
            caller.queue_limit = queue_limit

            handler.caller = caller

            dispatcher = asyncio.create_task(caller.dispatch())


            primary = asyncio.create_task(consume(queue, caller))
            retries = asyncio.create_task(consume(retry_queue, caller, retry=True))

            try:
                await asyncio.gather(primary, retries, dispatcher)
            finally:
                for task in (primary, retries, dispatcher):
                    task.cancel()
                await asyncio.gather(
                    primary, retries, dispatcher, return_exceptions=True
                )
                server.close()
                await server.wait_closed()
    finally:
        await connection.close()


if __name__ == "__main__":
    asyncio.run(run())
