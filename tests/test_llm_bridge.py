import asyncio
import importlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace

from packages.contracts import LLMRequest, LLMResponse
from packages.contracts.llm_bridge import LLMBridge


def test_caller_counts_each_worker_reply_queue():
    sys.path.insert(
        0, str(Path(__file__).resolve().parents[1] / "services/llm-caller/src")
    )
    Caller = importlib.import_module("llm_caller.worker").Caller
    caller = Caller(None, None, {"sft": ("", "")}, 3)
    first = LLMRequest(
        "one", 1, "sft", "q.llm.responses.worker-one", "/v1/models", None
    )
    second = LLMRequest(
        "two", 1, "sft", "q.llm.responses.worker-two", "/v1/models", None
    )

    async def check():
        await caller.put(None, first)
        await caller.put(None, second)

    asyncio.run(check())
    assert set(caller.clients) == {"sft:worker-o", "sft:worker-t"}
    assert sum(len(level) for level in caller.pending.levels) == 2


def test_adaptive_window_starts_warm_and_grows_then_backs_off():
    sys.path.insert(
        0, str(Path(__file__).resolve().parents[1] / "services/llm-caller/src")
    )
    AdaptiveWindow = importlib.import_module("llm_caller.core").AdaptiveWindow
    window = AdaptiveWindow(16)
    assert window.size == 4
    for _ in range(4):
        window.success()
    assert window.size == 16
    window.overload()
    assert window.size == 8
    for _ in range(3):
        window.success()
    assert window.size == 11
    window.success()
    assert window.size == 12
    assert AdaptiveWindow(2).size == 2
    large = AdaptiveWindow(500, initial=100)
    for _ in range(100):
        large.success()
    assert large.size == 500


def test_bridge_publishes_to_rabbit_and_returns_matching_response(monkeypatch):
    monkeypatch.setitem(
        sys.modules,
        "aio_pika",
        SimpleNamespace(
            Message=lambda **values: SimpleNamespace(**values),
            DeliveryMode=SimpleNamespace(PERSISTENT=2),
        ),
    )
    bridge = LLMBridge(None, "ocr")
    bridge.reply_to = "q.llm.responses.worker"
    seen = []

    class Exchange:
        async def publish(self, message, routing_key, mandatory):
            assert routing_key == "q.llm.requests" and mandatory
            request = LLMRequest.from_json(message.body)
            seen.append(request)
            bridge.pending[request.request_id].set_result(
                LLMResponse(request.request_id, 1, 200, {"choices": []})
            )
            return True

    bridge.channel = SimpleNamespace(default_exchange=Exchange())

    async def check():
        request = SimpleNamespace(
            method="POST",
            path="/v1/chat/completions",
            json=lambda: asyncio.sleep(0, result={"model": "vision"}),
        )
        response = await bridge.handle(request)
        assert response.status == 200
        assert json.loads(response.body) == {"choices": []}

    asyncio.run(check())
    assert len(seen) == 1 and seen[0].profile == "ocr"
