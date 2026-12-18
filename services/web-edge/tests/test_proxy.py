import asyncio
import sys
import unittest
from pathlib import Path

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import Response

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from web_edge.app import create_app


class EdgeCase(unittest.TestCase):
    def test_status_body_download_and_sse_headers(self):
        upstream = FastAPI()
        seen = []

        @upstream.post("/v1/jobs")
        async def submit(request: Request):
            seen.append((request.headers.get("idempotency-key"), await request.body()))
            response = Response(b'{"job_id":"j"}', 202, media_type="application/json")
            response.headers.append("Set-Cookie", "first=1; HttpOnly")
            response.headers.append("Set-Cookie", "second=2; HttpOnly")
            return response

        @upstream.get("/v1/jobs/j/download/output")
        async def download():
            return Response(b"output", 200, headers={"X-Content-SHA256": "hash"})

        @upstream.get("/v1/jobs/j/events")
        async def events(request: Request):
            seen.append(request.headers.get("last-event-id"))
            return Response(
                b"id: 2\ndata: done\n\n", 200, media_type="text/event-stream"
            )

        async def run():
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=upstream), base_url="http://upstream"
            ) as inner:
                app = create_app("http://upstream", inner)
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://edge"
                ) as outer:
                    submit_response = await outer.post(
                        "/v1/jobs", content=b"input", headers={"Idempotency-Key": "key"}
                    )
                    download_response = await outer.get("/v1/jobs/j/download/output")
                    event_response = await outer.get(
                        "/v1/jobs/j/events", headers={"Last-Event-ID": "1"}
                    )
                    return submit_response, download_response, event_response

        submitted, downloaded, events = asyncio.run(run())
        self.assertEqual(
            (submitted.status_code, submitted.content), (202, b'{"job_id":"j"}')
        )
        self.assertEqual(
            submitted.headers.get_list("set-cookie"),
            ["first=1; HttpOnly", "second=2; HttpOnly"],
        )
        self.assertEqual(seen[0], ("key", b"input"))
        self.assertEqual(downloaded.content, b"output")
        self.assertEqual(downloaded.headers["X-Content-SHA256"], "hash")
        self.assertEqual(
            events.headers["content-type"], "text/event-stream; charset=utf-8"
        )
        self.assertEqual(events.content, b"id: 2\ndata: done\n\n")
        self.assertEqual(seen[1], "1")
