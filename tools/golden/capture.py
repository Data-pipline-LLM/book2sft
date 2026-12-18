"""Capture deterministic HTTP response shapes from the current ops ASGI app."""

import argparse
import asyncio
import hashlib
import json
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

import httpx
from sqlalchemy import select, update

from backend.ops.api import create_app
from backend.ops.artifacts import LocalArtifacts
from backend.ops.db import Database
from backend.ops.retention import Retention
from backend.ops.schema import artifacts, commands
from backend.ops.store import Store


def shape(value):
    if isinstance(value, dict):
        return {key: shape(value[key]) for key in sorted(value)}
    if isinstance(value, list):
        return [shape(value[0])] if value else []
    return type(value).__name__


def record(response, *, dynamic=False):
    try:
        payload = response.json()
        schema = shape(payload)
    except (ValueError, UnicodeDecodeError):
        schema = {"bytes": len(response.content)}
        payload = None
    result = {
        "status": response.status_code,
        "shape_sha256": hashlib.sha256(
            json.dumps(schema, sort_keys=True).encode()
        ).hexdigest(),
    }
    if payload is not None and not dynamic:
        result["body_sha256"] = hashlib.sha256(
            json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()
        ).hexdigest()
    return result


async def capture():
    # The sandbox can suppress executor wakeups; keep the selector polling.
    loop = asyncio.get_running_loop()

    def selector_tick():
        loop.call_later(0.01, selector_tick)

    selector_tick()
    with tempfile.TemporaryDirectory() as root, patch.dict(
        os.environ, {"OPS_TRUSTED_LOCAL_MODE": "true"}
    ):
        db = Database("sqlite:///" + root + "/ops.sqlite", test_sqlite=True)
        await db.migrate()
        objects = LocalArtifacts(Path(root) / "artifacts")
        ready = False

        async def workflow_ready():
            return ready

        app = create_app(db, objects, workflow_ready=workflow_ready)
        result = {}
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                result["health"] = record(await client.get("/health"))
                result["ready_503"] = record(await client.get("/ready"))
                result["submit_503"] = record(
                    await client.post(
                        "/v1/ops/jobs",
                        headers={"Idempotency-Key": "golden"},
                        json={"title": "Book"},
                    )
                )
                ready = True
                result["ready"] = record(await client.get("/ready"))
                result["submit_invalid_422"] = record(
                    await client.post(
                        "/v1/ops/jobs", headers={"Idempotency-Key": "invalid"}, json={}
                    )
                )
                result["missing_404"] = record(await client.get("/v1/ops/jobs/missing"))
                result["invalid_file_415"] = record(
                    await client.post(
                        "/v1/jobs",
                        files={"input_file": ("bad.txt", b"bad", "text/plain")},
                    )
                )
                result["invalid_page_422"] = record(
                    await client.get("/v1/ops/jobs?limit=500000")
                )
                created = await client.post(
                    "/v1/ops/jobs",
                    headers={"Idempotency-Key": "golden"},
                    json={"title": "Book"},
                )
                assert created.status_code == 202, created.text
                jid = created.json()["job_id"]
                result["submit_202"] = record(created, dynamic=True)
                result["conflict_409"] = record(
                    await client.post(
                        "/v1/ops/jobs",
                        headers={"Idempotency-Key": "golden"},
                        json={"title": "Other"},
                    )
                )
                result["large_command_413"] = record(
                    await client.post(
                        f"/v1/ops/jobs/{jid}/archive",
                        headers={"Idempotency-Key": "large"},
                        content=b"x" * 8193,
                    )
                )

                async with db.transaction() as conn:
                    cid = (
                        await conn.execute(
                            select(commands.c.id).where(commands.c.job_id == jid)
                        )
                    ).scalar_one()
                await app.state.store.acknowledge(cid)

                data = b"%PDF-1.4\n%%EOF\n"
                manifest = objects.put(data)
                aid = await Retention(Store(db), objects).register(
                    jid, "completed_datasets", manifest
                )
                downloaded = await client.get(f"/v1/ops/artifacts/{aid}")
                result["download"] = {
                    **record(downloaded),
                    "content_sha256": hashlib.sha256(downloaded.content).hexdigest(),
                    "header_sha256": downloaded.headers.get("X-Content-SHA256"),
                }
                assert (
                    result["download"]["content_sha256"]
                    == manifest["sha256"]
                    == result["download"]["header_sha256"]
                )
                async with db.transaction() as conn:
                    await conn.execute(
                        update(artifacts)
                        .where(artifacts.c.id == aid)
                        .values(status="expired")
                    )
                result["expired_410"] = record(
                    await client.get(f"/v1/ops/artifacts/{aid}")
                )

                route = next(
                    route
                    for route in app.routes
                    if getattr(route, "path", None) == "/v1/jobs/{jid}/events"
                )

                class Request:
                    def __init__(self):
                        self.calls = 0

                    async def is_disconnected(self):
                        self.calls += 1
                        return self.calls > 1

                async def sse(last_id):
                    response = await route.endpoint(
                        jid,
                        Request(),
                        p={"id": "local-console", "role": "admin"},
                        last_event_id=last_id,
                    )
                    chunks = [chunk async for chunk in response.body_iterator]
                    return response, b"".join(
                        chunk.encode() if isinstance(chunk, str) else chunk
                        for chunk in chunks
                    )

                first, body = await sse(None)
                event_ids = [
                    line[4:].decode()
                    for line in body.splitlines()
                    if line.startswith(b"id: ")
                ]
                assert event_ids, "SSE yielded no event"
                second, resumed = await sse(event_ids[-1])
                assert not any(
                    line.startswith(b"id: ") for line in resumed.splitlines()
                ), "SSE replayed a consumed event"
                result["sse_initial"] = {
                    "status": first.status_code,
                    "event_count": len(event_ids),
                }
                result["sse_resume"] = {"status": second.status_code, "event_count": 0}
        finally:
            await db.close()
        expected = {
            "health": 200,
            "ready_503": 503,
            "submit_503": 503,
            "ready": 200,
            "submit_invalid_422": 422,
            "missing_404": 404,
            "invalid_file_415": 415,
            "invalid_page_422": 422,
            "submit_202": 202,
            "conflict_409": 409,
            "large_command_413": 413,
            "download": 200,
            "expired_410": 410,
            "sse_initial": 200,
            "sse_resume": 200,
        }
        assert {key: value["status"] for key, value in result.items()} == expected
        return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--write", action="store_true", help="create baseline; refuses to overwrite"
    )
    parser.add_argument(
        "--baseline", type=Path, default=Path(__file__).with_name("baseline.json")
    )
    args = parser.parse_args()
    observed = asyncio.run(capture())
    if args.write:
        with args.baseline.open("x") as stream:
            json.dump(observed, stream, indent=2, sort_keys=True)
            stream.write("\n")
    else:
        assert observed == json.loads(args.baseline.read_text()), "golden mismatch"
    print(f"golden {'written' if args.write else 'matched'}: {args.baseline}")
