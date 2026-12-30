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
    window = AdaptiveWindow(8, initial=1)
    window.success()
    assert window.size == 2
    window.success()
    assert window.size == 4
    window.success()
    assert window.size == 8
    window.overload()
    assert window.size == 4 and window.ssthresh == 4
    for _ in range(20):
        window.success()
    assert window.size > 4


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


def test_proxy_protocol_error_is_bounded_retryable_failure():
    class ProtocolError(Exception):
        pass

    def broken(_request):
        raise ProtocolError("Malformed reply")

    async def check():
        async with httpx.AsyncClient(transport=httpx.MockTransport(broken)) as client:
            request = LLMRequest(
                "id",
                1,
                "chunker",
                "q.llm.responses.worker",
                "/v1/chat/completions",
                {"model": "text"},
            )
            status, body, retryable = await call_model(
                client, request, "http://model/v1", ""
            )
            assert (status, retryable) == (502, True)
            assert body["error"]["message"] == "ProtocolError"

    asyncio.run(check())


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


def test_transient_calls_retry_five_total_times_without_early_ack(monkeypatch):
    monkeypatch.setitem(
        sys.modules,
        "aio_pika",
        SimpleNamespace(
            Message=lambda **values: SimpleNamespace(**values),
            DeliveryMode=SimpleNamespace(PERSISTENT=2),
        ),
    )
    calls = 0
    published = []

    def respond(_request):
        nonlocal calls
        calls += 1
        return httpx.Response(503, json={"error": {"message": "busy"}})

    class Exchange:
        async def publish(self, message, routing_key, mandatory):
            assert mandatory
            published.append((routing_key, message))
            return True

    class Message:
        def __init__(self):
            self.acked = asyncio.Event()

        async def ack(self):
            self.acked.set()

    async def check():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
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
            for failures in range(5):
                message = Message()
                caller.active = 1
                await caller.process(message, request, failures)
                assert message.acked.is_set()

    asyncio.run(check())
    assert calls == 5
    assert [route for route, _ in published] == ["q.llm.retry"] * 4 + [
        "q.llm.responses.worker"
    ]
    assert [message.headers["x-llm-failures"] for _, message in published[:4]] == [
        1,
        2,
        3,
        4,
    ]
    assert LLMResponse.from_json(published[-1][1].body).status == 503


def test_unconfirmed_retry_requeues_original_on_retry_queue(monkeypatch):
    monkeypatch.setitem(
        sys.modules,
        "aio_pika",
        SimpleNamespace(
            Message=lambda **values: SimpleNamespace(**values),
            DeliveryMode=SimpleNamespace(PERSISTENT=2),
        ),
    )
    routes = []

    class Exchange:
        async def publish(self, message, routing_key, mandatory):
            routes.append(routing_key)
            return True

    class Message:
        acked = False

        def __init__(self):
            self.headers = {"x-llm-failures": 2, "x-llm-requeues": 0}

        async def ack(self):
            self.acked = True

    async def check():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _: httpx.Response(503, json={}))
        ) as client:
            caller = Caller(
                type("Channel", (), {"default_exchange": Exchange()})(),
                client,
                {},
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
            await caller.process(message, request, 2)
            assert message.acked
            assert routes == ["q.llm.retry"]

    asyncio.run(check())


def test_unroutable_failure_response_is_dropped_without_loop(monkeypatch):
    monkeypatch.setitem(
        sys.modules,
        "aio_pika",
        SimpleNamespace(
            Message=lambda **values: SimpleNamespace(**values),
            DeliveryMode=SimpleNamespace(PERSISTENT=2),
        ),
    )

    class Exchange:
        async def publish(self, message, routing_key, mandatory):
            raise RuntimeError("NO_ROUTE " + routing_key)

    class Message:
        rejected = None

        def __init__(self):
            self.headers = {"x-llm-requeues": 4}

        async def ack(self):
            raise AssertionError("must not ack an undeliverable response")

        async def reject(self, requeue):
            self.rejected = requeue

    async def check():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _: httpx.Response(503, json={}))
        ) as client:
            caller = Caller(
                type("Channel", (), {"default_exchange": Exchange()})(),
                client,
                {},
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
            await caller.process(message, request, 0)
            assert message.rejected is False

    asyncio.run(check())


def test_internal_requeue_routes_retry_messages_to_retry_queue(monkeypatch):
    monkeypatch.setitem(
        sys.modules,
        "aio_pika",
        SimpleNamespace(
            Message=lambda **values: SimpleNamespace(**values),
            DeliveryMode=SimpleNamespace(PERSISTENT=2),
        ),
    )
    routes = []

    class Exchange:
        async def publish(self, message, routing_key, mandatory):
            routes.append(routing_key)
            return True

    class Message:
        acked = False

        def __init__(self):
            self.headers = {"x-llm-failures": 2, "x-llm-requeues": 0}

        async def ack(self):
            self.acked = True

    async def check():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _: httpx.Response(503, json={}))
        ) as client:
            caller = Caller(
                type("Channel", (), {"default_exchange": Exchange()})(),
                client,
                {},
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
            await caller.process(message, request, 2)
            assert message.acked
            assert routes == ["q.llm.retry"]

    asyncio.run(check())


def test_unconfirmed_retry_requeues_original_on_requests_queue(monkeypatch):
    monkeypatch.setitem(
        sys.modules,
        "aio_pika",
        SimpleNamespace(
            Message=lambda **values: SimpleNamespace(**values),
            DeliveryMode=SimpleNamespace(PERSISTENT=2),
        ),
    )
    routes = []

    class Exchange:
        async def publish(self, message, routing_key, mandatory):
            routes.append(routing_key)
            return True

    class Message:
        acked = False

        def __init__(self):
            self.headers = {"x-llm-requeues": 0}

        async def ack(self):
            self.acked = True

    async def check():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _: httpx.Response(503, json={}))
        ) as client:
            caller = Caller(
                type("Channel", (), {"default_exchange": Exchange()})(),
                client,
                {},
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
            await caller.process(message, request, 0)
            assert message.acked
            assert routes == ["q.llm.requests"]

    asyncio.run(check())


def test_exhausted_internal_requeues_sends_failure_response(monkeypatch):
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
            published.append((routing_key, message))
            return True

    class Message:
        acked = False

        def __init__(self):
            self.headers = {"x-llm-requeues": 4}

        async def ack(self):
            self.acked = True

    async def check():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _: httpx.Response(503, json={}))
        ) as client:
            caller = Caller(
                type("Channel", (), {"default_exchange": Exchange()})(),
                client,
                {},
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
            await caller.process(message, request, 0)
            assert message.acked
            assert len(published) == 1
            assert published[0][0] == request.reply_to

    asyncio.run(check())
    assert LLMResponse.from_json(published[0][1].body).status == 502
