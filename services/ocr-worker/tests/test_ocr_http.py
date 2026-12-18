import asyncio
import sys
import unittest
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from ocr_worker.http import extract


class OCRHTTPCase(unittest.TestCase):
    def test_submit_poll_and_download(self):
        seen = []

        def respond(request):
            seen.append(request)
            if request.method == "POST":
                return httpx.Response(202, json={"job_id": "child-1"})
            if request.url.path.endswith("/ocr.json"):
                return httpx.Response(200, content=b'{"pages":[]}')
            return httpx.Response(200, json={"status": "completed"})

        async def run():
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(respond)
            ) as client:
                return await extract(
                    client,
                    "http://chunker",
                    b"%PDF",
                    "book.pdf",
                    {
                        "X-Service-Token": "test",
                        "X-Operation-ID": "ocr:job:1",
                        "X-Input-SHA256": "hash",
                        "X-Book-ID": "book",
                        "X-Job-ID": "job",
                    },
                )

        self.assertEqual(asyncio.run(run()), b'{"pages":[]}')
        self.assertEqual(
            [r.url.path for r in seen],
            ["/v1/jobs", "/v1/jobs/child-1", "/v1/jobs/child-1/download/ocr.json"],
        )
        self.assertEqual(seen[0].headers["X-Chunker-Mode"], "ocr-only")
        self.assertIn('name="pdf_file"', seen[0].content.decode())

    def test_missing_child_id_fails(self):
        async def run():
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(lambda _: httpx.Response(202, json={}))
            ) as client:
                await extract(client, "http://chunker", b"%PDF", "book.pdf", {})

        with self.assertRaises(ValueError):
            asyncio.run(run())
