import asyncio
import hashlib
import json
import sys
from pathlib import Path

import fitz

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from ocr_worker.worker import execute
from ocr_worker import local
from packages.contracts import Envelope


def test_local_ocr_preserves_chunker_input_shape():
    pdf = fitz.open()
    page = pdf.new_page()
    page.insert_text((72, 72), "Book text")
    content = pdf.tobytes()
    digest = hashlib.sha256(content).hexdigest()

    class Body:
        def iter_chunks(self, chunk_size):
            yield content

        def close(self):
            pass

    class Objects:
        def get_object(self, **kwargs):
            return {"Body": Body()}

        def put_object(self, **kwargs):
            self.saved = kwargs

    objects = Objects()
    event = Envelope(
        "event",
        "ocr.requested",
        1,
        "job",
        "book",
        None,
        1,
        1,
        "ocr:job:1",
        {"input_object": {"key": "a" * 32 + "/" + digest, "sha256": digest}},
    )

    async def run():
        loop = asyncio.get_running_loop()

        def tick():
            loop.call_later(0.01, tick)

        tick()
        return await execute(event, objects, "bucket")

    artifact = asyncio.run(run())
    parsed = json.loads(objects.saved["Body"])
    assert parsed["pages"][0]["blocks"][0]["text"] == "Book text"
    assert artifact["sha256"] == hashlib.sha256(objects.saved["Body"]).hexdigest()


def test_scanned_page_uses_only_vision_llm(monkeypatch):
    pdf = fitz.open()
    pdf.new_page()
    calls = []

    def fake_post(url, **kwargs):
        calls.append((url, kwargs["json"]))

        class Response:
            def raise_for_status(self):
                pass

            def json(self):
                return {"choices": [{"message": {"content": "متن کتاب"}}]}

        return Response()

    monkeypatch.setenv("OCR_LLM_URL", "http://llm/v1/chat/completions")
    monkeypatch.setenv("OCR_LLM_MODEL", "vision-model")
    monkeypatch.setattr(local.httpx, "post", fake_post)
    result = json.loads(local.extract(pdf.tobytes()))
    assert result["pages"][0]["blocks"][0]["text"] == "متن کتاب"
    assert calls[0][0] == "http://llm/v1/chat/completions"
    assert calls[0][1]["messages"][0]["content"][1]["image_url"]["url"].startswith(
        "data:image/png;base64,"
    )
