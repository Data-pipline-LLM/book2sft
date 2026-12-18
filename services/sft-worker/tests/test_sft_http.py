import asyncio
import sys
import unittest
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from sft_worker.http import generate, select_book


class SFTHTTPCase(unittest.TestCase):
    def test_run_contract(self):
        seen = []

        def respond(request):
            seen.append(request)
            return httpx.Response(200, json={"pairs": []})

        async def run():
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(respond)
            ) as client:
                return await generate(
                    client,
                    "http://sft/",
                    {"chunk": "text"},
                    {
                        "X-Operation-ID": "job:1:0",
                        "X-Service-Token": "test",
                        "X-Book-ID": "book",
                        "X-Job-ID": "job",
                    },
                    30,
                )

        self.assertEqual(asyncio.run(run()), {"pairs": []})
        self.assertEqual(seen[0].url.path, "/run")
        self.assertEqual(seen[0].headers["X-Operation-ID"], "job:1:0")
        self.assertEqual(seen[0].content, b'{"chunk":"text"}')

    def test_book_selection_contract(self):
        seen = []

        def respond(request):
            seen.append(request)
            return httpx.Response(200, json={"selected_pairs": []})

        async def run():
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(respond)
            ) as client:
                return await select_book(
                    client, "http://sft/", {"pairs": []}, "test", 30
                )

        self.assertEqual(asyncio.run(run()), {"selected_pairs": []})
        self.assertEqual(seen[0].url.path, "/select_instruction_book")
        self.assertEqual(seen[0].headers["X-Service-Token"], "test")
