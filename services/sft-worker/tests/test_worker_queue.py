import asyncio
import hashlib

from packages.contracts import Envelope
from sft_worker import worker


def test_sft_execute_preserves_run_payload_and_uploads_result(monkeypatch):
    seen = {}

    async def fake_generate(client, url, payload, headers, timeout):
        seen.update(url=url, payload=payload, headers=headers)
        return {"pairs": [{"instruction": "probe"}]}

    async def inline_thread(func, *args):
        return func(*args)

    class Objects:
        def put_object(self, **kwargs):
            seen["stored"] = kwargs

    monkeypatch.setattr(worker, "generate", fake_generate)
    monkeypatch.setattr(worker.asyncio, "to_thread", inline_thread)
    request = {"mode": "instruction", "chunk_id": "c", "text": "probe"}
    event = Envelope(
        "event",
        "sft.requested",
        1,
        "job",
        "book",
        "c",
        1,
        1,
        "idem",
        {"chunk": {"text": "probe"}, "request": request},
    )
    artifact = asyncio.run(
        worker.execute(event, Objects(), "bucket", None, "http://sft", "token")
    )
    assert seen["payload"] == request
    assert seen["headers"]["X-Job-ID"] == "job"
    assert artifact["sha256"] == hashlib.sha256(seen["stored"]["Body"]).hexdigest()
