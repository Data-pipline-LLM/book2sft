import asyncio
import hashlib
import io
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from packages.contracts import Envelope
from chunker_worker import worker


class Objects:
    def __init__(self, content):
        self.content = content
        self.saved = None

    def get_object(self, **kwargs):
        class Body(io.BytesIO):
            def iter_chunks(self, chunk_size):
                while part := self.read(chunk_size):
                    yield part

        return {"Body": Body(self.content)}

    def put_object(self, **kwargs):
        self.saved = kwargs


def test_chunker_executes_local_processor(monkeypatch):
    content = b'{"text":"hello"}'
    digest = hashlib.sha256(content).hexdigest()
    objects = Objects(content)
    called = {}

    def fake_chunk(data):
        called.update(data=data)
        return b'{"chunk":"hello"}\n'

    monkeypatch.setattr(worker, "chunk", fake_chunk)

    async def inline_thread(func, *args):
        return func(*args)

    monkeypatch.setattr(worker.asyncio, "to_thread", inline_thread)
    event = Envelope(
        "event",
        "chunker.requested",
        1,
        "job",
        "book",
        None,
        1,
        1,
        "idem",
        {
            "input_object": {
                "key": "a" * 32 + "/" + digest,
                "sha256": digest,
                "size": len(content),
            }
        },
    )
    result = asyncio.run(worker.execute(event, objects, "bucket"))
    assert called["data"] == content
    assert result["sha256"] == hashlib.sha256(objects.saved["Body"]).hexdigest()
