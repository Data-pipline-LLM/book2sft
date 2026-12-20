import sys
import asyncio
from pathlib import Path
from types import SimpleNamespace

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from llm_caller.core import AdaptiveWindow, MultiLevelQueue
from llm_caller.worker import Caller, call_model
from packages.contracts import LLMRequest, LLMResponse


def test_window_grows_and_halves_on_overload():
    window = AdaptiveWindow(4)
    window.success()
    assert window.size == 2
    window.success()
    window.success()
    assert window.size == 3
    window.success()
    window.overload()
    assert window.size == 1 and window.successes == 0
    for _ in range(20):
        window.success()
    assert window.size == 4


def test_failed_work_demotes_without_blocking_fresh_work():
    queue = MultiLevelQueue()
    queue.put("failed", 4)
    for i in range(12):
        queue.put(f"fresh-{i}")
    first = [queue.get() for _ in range(5)]
    assert "failed" in first
    assert sum(item.startswith("fresh") for item in first) == 4
    assert queue.get().startswith("fresh")


def test_model_call_preserves_chat_contract_without_network():
    seen = []

    def respond(request):
        seen.append((request.url.path, request.headers.get("authorization")))
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    async def check():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            request = LLMRequest(
                "id",
                1,
                "ocr",
                "q.llm.responses.worker",
                "/v1/chat/completions",
                {"model": "vision", "messages": []},
            )
            status, body, retryable = await call_model(
                client, request, "http://model/v1", "secret"
            )
            assert (status, retryable) == (200, False)
            assert body["choices"][0]["message"]["content"] == "ok"

    asyncio.run(check())
    assert seen == [("/v1/chat/completions", "Bearer secret")]


def test_response_published_before_request_ack(monkeypatch):
    monkeypatch.setitem(
        sys.modules,
        "aio_pika",
        SimpleNamespace(
            Message=lambda **values: SimpleNamespace(**values),
            DeliveryMode=SimpleNamespace(PERSISTENT=2),
        ),
    )
    order = []

    class Exchange:
        async def publish(self, message, routing_key, mandatory):
            order.append("publish")
            assert routing_key == "q.llm.responses.worker"
            assert LLMResponse.from_json(message.body).status == 200
            return True

    class Message:
        async def ack(self):
            order.append("ack")

    async def check():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, json={}))
        ) as client:
            caller = Caller(
                type("Channel", (), {"default_exchange": Exchange()})(),
                client,
                {"sft": ("http://model/v1", "")},
                2,
            )
            request = LLMRequest(
                "id",
                1,
                "sft",
                "q.llm.responses.worker",
                "/v1/chat/completions",
                {"model": "text"},
            )
            caller.active = 1
            await caller.process(Message(), request, 0)

    asyncio.run(check())
    assert order == ["publish", "ack"]


def test_fifth_transient_failure_returns_error(monkeypatch):
    monkeypatch.setitem(
        sys.modules,
        "aio_pika",
        SimpleNamespace(
            Message=lambda **values: SimpleNamespace(**values),
            DeliveryMode=SimpleNamespace(PERSISTENT=2),
        ),
    )
    published = []

    class Exchange:
        async def publish(self, message, routing_key, mandatory):
            published.append(LLMResponse.from_json(message.body))
            return True

    class Message:
        acknowledged = False

        async def ack(self):
            self.acknowledged = True

    async def check():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda _: httpx.Response(503, json={"error": {"message": "busy"}})
            )
        ) as client:
            caller = Caller(
                type("Channel", (), {"default_exchange": Exchange()})(),
                client,
                {"sft": ("http://model/v1", "")},
                2,
            )
            request = LLMRequest(
                "id",
                1,
                "sft",
                "q.llm.responses.worker",
                "/v1/chat/completions",
                {"model": "text"},
            )
            message = Message()
            caller.active = 1
            await caller.process(message, request, 4)
            assert message.acknowledged

    asyncio.run(check())
    assert len(published) == 1 and published[0].status == 503
