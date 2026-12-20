"""Loopback OpenAI-compatible facade backed only by RabbitMQ RPC."""

import asyncio
import json
import logging
import os
import uuid
from pathlib import Path

from .llm import LLMRequest, LLMResponse


class LLMBridge:
    def __init__(self, connection, profile: str, port: int = 8765):
        self.connection = connection
        self.profile = profile
        self.port = port
        self.pending = {}
        self.channel = None
        self.response_task = None
        self.runner = None

    async def start(self):
        import aio_pika
        from aiohttp import web

        identity_path = Path(os.getenv("LLM_RPC_ID_FILE", "/data/llm-rpc-id"))
        if identity_path.exists():
            identity = identity_path.read_text().strip()
        else:
            identity = uuid.uuid4().hex
            identity_path.write_text(identity)
        if not identity.isalnum() or len(identity) > 64:
            raise ValueError("invalid LLM RPC worker identity")
        self.reply_to = "q.llm.responses." + identity
        self.channel = await self.connection.channel(
            publisher_confirms=True, on_return_raises=True
        )
        await self.channel.declare_queue(
            "q.llm.requests", durable=True, arguments={"x-queue-type": "quorum"}
        )
        reply = await self.channel.declare_queue(
            self.reply_to, durable=True, arguments={"x-queue-type": "quorum"}
        )

        async def responses():
            async with reply.iterator() as messages:
                async for message in messages:
                    try:
                        result = LLMResponse.from_json(message.body)
                        future = self.pending.get(result.request_id)
                        if future and not future.done():
                            future.set_result(result)
                    except (ValueError, TypeError, json.JSONDecodeError):
                        logging.warning("Discarded malformed LLM response")
                    finally:
                        await message.ack()

        self.response_task = asyncio.create_task(responses())
        app = web.Application(client_max_size=32 * 1024 * 1024)
        app.router.add_post("/v1/chat/completions", self.handle)
        app.router.add_get("/v1/models", self.handle)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        await web.TCPSite(self.runner, "127.0.0.1", self.port).start()
        return self

    async def handle(self, request):
        import aio_pika
        from aiohttp import web

        try:
            body = await request.json() if request.method == "POST" else None
            if request.method == "POST" and not isinstance(body, dict):
                raise ValueError("request body must be an object")
        except (ValueError, json.JSONDecodeError):
            return web.json_response({"error": {"message": "invalid JSON"}}, status=400)
        request_id = uuid.uuid4().hex
        event = LLMRequest(
            request_id, 1, self.profile, self.reply_to, request.path, body
        )
        future = asyncio.get_running_loop().create_future()
        self.pending[request_id] = future
        try:
            confirmation = await self.channel.default_exchange.publish(
                aio_pika.Message(
                    body=event.to_json(),
                    delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
                    content_type="application/json",
                    correlation_id=request_id,
                ),
                routing_key="q.llm.requests",
                mandatory=True,
            )
            if confirmation is False:
                raise RuntimeError("LLM request publication was not confirmed")
            result = await asyncio.wait_for(future, timeout=7200)
            return web.json_response(result.body, status=result.status)
        except asyncio.TimeoutError:
            return web.json_response(
                {"error": {"message": "LLM RPC timed out"}}, status=504
            )
        except Exception:
            return web.json_response(
                {"error": {"message": "LLM RPC unavailable"}}, status=503
            )
        finally:
            self.pending.pop(request_id, None)

    async def close(self):
        if self.response_task:
            self.response_task.cancel()
            await asyncio.gather(self.response_task, return_exceptions=True)
        if self.runner:
            await self.runner.cleanup()
        if self.channel:
            await self.channel.close()
