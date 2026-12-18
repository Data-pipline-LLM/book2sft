import asyncio
import hashlib
import sys
import unittest
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from ocr_worker.worker import execute
from packages.contracts import Envelope


class WorkerCase(unittest.TestCase):
    def test_checked_minio_input_and_ocr_output(self):
        pdf = b"%PDF-1.4\n%%EOF"
        digest = hashlib.sha256(pdf).hexdigest()
        seen = []

        class Body:
            def iter_chunks(self, chunk_size):
                yield pdf

            def close(self):
                pass

        class Objects:
            def get_object(self, **kwargs):
                seen.append(kwargs)
                return {"Body": Body()}

            def put_object(self, **kwargs):
                seen.append(kwargs)

        def respond(request):
            seen.append(request)
            if request.method == "POST":
                return httpx.Response(202, json={"job_id": "child"})
            if request.url.path.endswith("/ocr.json"):
                return httpx.Response(200, content=b'{"pages":[]}')
            return httpx.Response(200, json={"status": "completed"})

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
            {
                "input_object": {"key": "a" * 32 + "/" + digest, "sha256": digest},
                "filename": "book.pdf",
            },
        )

        async def run():
            loop = asyncio.get_running_loop()

            def tick():
                loop.call_later(0.01, tick)

            tick()
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(respond)
            ) as client:
                return await execute(
                    event, Objects(), "bucket", client, "http://chunker", "token"
                )

        result = asyncio.run(run())
        self.assertEqual(result["sha256"], hashlib.sha256(b'{"pages":[]}').hexdigest())
        self.assertEqual(seen[0]["Bucket"], "bucket")
        self.assertIn("X-Chunker-Mode", seen[1].headers)
        self.assertEqual(seen[-1]["Metadata"]["sha256"], result["sha256"])
