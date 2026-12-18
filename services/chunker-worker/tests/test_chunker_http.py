import asyncio
import sys
import unittest
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from chunker_worker.http import chunk


class ChunkerHTTPCase(unittest.TestCase):
    def test_submit_poll_and_download(self):
        seen = []

        def respond(request):
            seen.append(request)
            if request.method == "POST":
                return httpx.Response(202, json={"job_id": "child-2"})
            if request.url.path.endswith("/chunks.jsonl"):
                return httpx.Response(200, content=b'{"id":"one"}\n')
            return httpx.Response(200, json={"status": "completed"})

        async def run():
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(respond)
            ) as client:
                return await chunk(
                    client,
                    "http://chunker",
                    b"{}",
                    {
                        "X-Service-Token": "test",
                        "X-Operation-ID": "chunker:job:1:chunker",
                        "X-Input-SHA256": "hash",
                        "X-Book-ID": "book",
                        "X-Job-ID": "job",
                    },
                )

        self.assertEqual(asyncio.run(run()), b'{"id":"one"}\n')
        self.assertEqual(
            [r.url.path for r in seen],
            ["/v1/jobs", "/v1/jobs/child-2", "/v1/jobs/child-2/download/chunks.jsonl"],
        )
        self.assertIn('name="ocr_file"', seen[0].content.decode())
        self.assertNotIn("X-Chunker-Mode", seen[0].headers)
