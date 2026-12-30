import asyncio
import hashlib
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from packages.contracts import Envelope
from sft_worker import worker


def test_sft_execute_preserves_run_payload_and_uploads_result(monkeypatch):
    seen = {}

    async def fake_generate(payload):
        seen.update(payload=payload)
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
    artifact, quality = asyncio.run(worker.execute(event, Objects(), "bucket"))
    assert seen["payload"] == request
    assert quality is None
    assert artifact["sha256"] == hashlib.sha256(seen["stored"]["Body"]).hexdigest()
