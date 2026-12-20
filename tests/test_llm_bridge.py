import asyncio
import json
import sys
from types import SimpleNamespace

from packages.contracts import LLMRequest, LLMResponse
from packages.contracts.llm_bridge import LLMBridge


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
