"""HTTP contract checks for the independently packaged operations API."""

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from ops_api.api import create_app
from ops_api.artifacts import LocalArtifacts
from ops_api.db import Database
from ops_api.schema import stages
from ops_api import web_routes


class Endpoints(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        loop = asyncio.get_running_loop()

        def selector_tick():
            loop.call_later(0.01, selector_tick)

        selector_tick()
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(
            "sqlite:///" + self.temp.name + "/ops.sqlite", test_sqlite=True
        )
        await self.db.migrate()
        self.objects = LocalArtifacts(Path(self.temp.name) / "artifacts")

        async def ready():
            return True

        self.app = create_app(self.db, self.objects, workflow_ready=ready)
        self.env = patch.dict(os.environ, {"OPS_TRUSTED_LOCAL_MODE": "true"})
        self.env.start()
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app),
            base_url="http://test",
            follow_redirects=True,
        )

    async def asyncTearDown(self):
        await self.client.aclose()
        self.env.stop()
        await self.db.close()
        self.temp.cleanup()

    async def test_health(self):
        response = await self.client.get("/health")
        self.assertEqual(
            (response.status_code, response.json()), (200, {"status": "alive"})
        )

    async def test_live_llm_uses_gateway_service_port(self):
        seen = []

        def metrics(request):
            seen.append(str(request.url))
            return httpx.Response(200, json={"capacity": 4, "active": 1})

        client = httpx.AsyncClient

        def gateway_client(**kwargs):
            return client(transport=httpx.MockTransport(metrics), **kwargs)

        with patch.dict(os.environ, {}, clear=False), patch.object(
            web_routes.httpx, "AsyncClient", gateway_client
        ):
            os.environ.pop("LLM_GATEWAY_BASE_URL", None)
            response = await self.client.get("/v1/ops/live-llm")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["available"])
        self.assertEqual(seen, ["http://llm-gateway:8080/internal/metrics"])

    async def test_frontend_override_in_shallow_container_path(self):
        frontend = Path(self.temp.name) / "frontend"
        frontend.mkdir()
        (frontend / "index.html").write_text("container frontend")
        with patch.object(
            web_routes, "__file__", "/app/ops_api/web_routes.py"
        ), patch.dict(os.environ, {"OPS_FRONTEND_DIR": str(frontend)}):
            app = create_app(self.db, self.objects)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                response = await client.get("/")
        self.assertEqual(response.text, "container frontend")

    async def test_ready_after_migration(self):
        response = await self.client.get("/ready")
        self.assertEqual(
            (response.status_code, response.json()), (200, {"status": "ready"})
        )

    async def test_jobs_list_empty(self):
        response = await self.client.get("/v1/ops/jobs")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["items"], [])

    async def test_create_status_and_download(self):
        created = await self.client.post(
            "/v1/ops/jobs",
            headers={"Idempotency-Key": "endpoint-test"},
            json={"title": "Book"},
        )
        self.assertEqual(created.status_code, 202)
        jid = created.json()["job_id"]
        status = await self.client.get(f"/v1/ops/jobs/{jid}")
        self.assertEqual(status.status_code, 200)
        self.assertEqual(status.json()["status"], "queued")
        data = b'{"instruction":"question","response":"answer"}\n'
        manifest = self.objects.put(data)
        aid = await self.app.state.retention.register(
            jid, "completed_datasets", manifest
        )
        async with self.db.transaction() as conn:
            await conn.execute(
                stages.insert().values(
                    job_id=jid,
                    name="publish",
                    status="completed",
                    lease="",
                    started=1,
                    ended=1,
                    updated=1,
                    snapshot=json.dumps({"files": {"sft/sft_pairs.jsonl": aid}}),
                )
            )
        download = await self.client.get(f"/v1/jobs/{jid}/download/sft_pairs.jsonl")
        self.assertEqual(download.status_code, 200)
        self.assertEqual(download.content, data)

    async def test_invalid_command_is_not_found(self):
        created = await self.client.post(
            "/v1/ops/jobs",
            headers={"Idempotency-Key": "invalid-command"},
            json={"title": "Book"},
        )
        jid = created.json()["job_id"]
        response = await self.client.post(
            f"/v1/ops/jobs/{jid}/unknown", headers={"Idempotency-Key": "command"}
        )
        self.assertEqual(response.status_code, 404)

    async def test_jobs_require_auth_outside_trusted_mode(self):
        with patch.dict(os.environ, {"OPS_TRUSTED_LOCAL_MODE": "false"}):
            response = await self.client.get("/v1/ops/jobs")
        self.assertEqual(response.status_code, 401)
