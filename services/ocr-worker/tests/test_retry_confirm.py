import asyncio
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

from packages.contracts import Envelope

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from ocr_worker import worker


def test_negative_retry_confirm_keeps_original_message(monkeypatch):
    result = {}
    event = Envelope(
        "event",
        "ocr.requested",
        1,
        "job",
        "book",
        None,
        1,
        1,
        "idem",
        {"input_object": {}},
    )

    class Message:
        body = event.to_json()
        headers = {}

        async def reject(self, *, requeue):
            result["requeue"] = requeue

        async def ack(self):
            raise AssertionError("original message must not be acknowledged")

    @asynccontextmanager
    async def iterator():
        async def messages():
            yield Message()

        yield messages()

    class Channel:
        async def declare_queue(self, *args, **kwargs):
            return SimpleNamespace(iterator=iterator)

        async def set_qos(self, **kwargs):
            pass

        default_exchange = SimpleNamespace(publish=None)

    async def negative_confirm(*args, **kwargs):
        return False

    async def failed_claim(*args):
        raise RuntimeError("tracker offline")

    channel = Channel()
    channel.default_exchange.publish = negative_confirm
    monkeypatch.setattr(worker, "claim", failed_claim)
    monkeypatch.setitem(
        sys.modules,
        "aio_pika",
        SimpleNamespace(
            Message=lambda **kwargs: kwargs, DeliveryMode=SimpleNamespace(PERSISTENT=2)
        ),
    )
    asyncio.run(
        worker.consume(
            channel,
            None,
            None,
            None,
            "bucket",
            "tracker",
            "chunker",
            "token",
            None,
            asyncio.Lock(),
        )
    )
    assert result["requeue"] is True
