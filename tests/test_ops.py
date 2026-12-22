import os
import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from sqlalchemy import select
from ops_api.db import Database
from ops_api.store import Store, Conflict, Forbidden
from ops_api.schema import (
    commands,
    chunks,
    attempts,
    jobs,
    job_owners,
    artifacts,
    runs,
    audit,
    users,
    stages,
    tracker_outbox,
)
from ops_api.artifacts import LocalArtifacts
from ops_api.retention import Retention


class OpsCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # Sandbox blocks socket wakeups from executor threads. A test-only timer
        # keeps the selector polling; it does not mock the threaded operation.
        loop = asyncio.get_running_loop()

        def selector_tick():
            loop.call_later(0.01, selector_tick)

        selector_tick()
        self.temp = tempfile.TemporaryDirectory()
        self.url = "sqlite:///" + self.temp.name + "/ops.sqlite"
        self.db = Database(self.url, test_sqlite=True)
        await self.db.migrate()
        self.now = 1000000.0
        self.store = Store(self.db, clock=lambda: self.now)
        self.objects = LocalArtifacts(Path(self.temp.name) / "artifacts")
        self.retention = Retention(self.store, self.objects)
        self.checkpoints = {}

    async def asyncTearDown(self):
        await self.db.close()
        self.temp.cleanup()

    async def new(self, key="new"):
        return await self.store.create("کتاب آزمایشی", {}, "op", "operator", key)

    async def test_new_job_always_uses_rabbit(self):
        with patch.dict(os.environ, {"OPS_ENGINE": "temporal"}):
            jid = await self.new("rabbit-only")
        async with self.db.transaction() as conn:
            engine = (
                await conn.execute(
                    select(job_owners.c.engine).where(job_owners.c.job_id == jid)
                )
            ).scalar_one()
        self.assertEqual(engine, "rabbit")

    async def started(self):
        jid = await self.new()
        async with self.db.transaction() as conn:
            cid = (
                await conn.execute(
                    select(commands.c.id).where(commands.c.job_id == jid)
                )
            ).scalar_one()
        await self.store.acknowledge(cid)
        return jid

    async def chunk(self, jid, cid="chunk-1", ordinal=0):
        await self.store.add_chunk(jid, cid, ordinal, "s3://test/input")
        return await self.store.begin_chunk(jid, cid, "test-worker")

    async def finish(self, claim, error=None):
        aid = claim["attempt_id"]
        async with self.db.transaction() as conn:
            jid = (
                await conn.execute(
                    select(attempts.c.job_id).where(attempts.c.id == aid)
                )
            ).scalar_one()
        if aid not in self.checkpoints:
            manifest = self.objects.put(b"durable synthetic result")
            reference = await self.retention.register(jid, "chunk_outputs", manifest)
            self.checkpoints[aid] = (reference, manifest["sha256"])
        reference, digest = self.checkpoints[aid]
        return await self.store.finish_chunk(aid, reference, digest, error)

    async def test_idempotency(self):
        jid = await self.new()
        self.assertEqual(jid, await self.new())
        with self.assertRaises(Conflict):
            await self.store.create("different", {}, "op", "operator", "new")
        cmd = await self.store.command(jid, "pause", "op", "operator", "pause")
        self.assertEqual(
            cmd["id"],
            (await self.store.command(jid, "pause", "op", "operator", "pause"))["id"],
        )
        with self.assertRaises(Conflict):
            await self.store.command(jid, "cancel", "op", "operator", "pause")
        await self.store.acknowledge(cmd["id"])
        self.assertEqual((await self.store.get(jid))["status"], "paused")

    async def test_pause_resume_safe_boundary(self):
        jid = await self.started()
        claim = await self.chunk(jid)
        cmd = await self.store.command(jid, "pause", "op", "operator", "pause")
        with self.assertRaises(Conflict):
            await self.store.acknowledge(cmd["id"])
        await self.store.add_chunk(jid, "chunk-2", 1, "input2")
        with self.assertRaises(Conflict):
            await self.store.begin_chunk(jid, "chunk-2", "w")
        self.assertTrue(await self.finish(claim))
        await self.store.acknowledge(cmd["id"])
        cmd = await self.store.command(jid, "resume", "op", "operator", "resume")
        await self.store.acknowledge(cmd["id"])
        self.assertTrue((await self.store.begin_chunk(jid, "chunk-1", "w"))["cached"])
        self.assertFalse((await self.store.begin_chunk(jid, "chunk-2", "w"))["cached"])

    async def test_cancel_late_result(self):
        jid = await self.started()
        claim = await self.chunk(jid)
        cmd = await self.store.command(jid, "cancel", "op", "operator", "cancel")
        with self.assertRaises(Conflict):
            await self.store.acknowledge(cmd["id"])
        self.assertFalse(await self.finish(claim))
        await self.store.acknowledge(cmd["id"])
        self.assertEqual((await self.store.get(jid))["status"], "cancelled")
        async with self.db.transaction() as conn:
            row = (await conn.execute(select(chunks))).mappings().one()
            self.assertIsNone(row["output_ref"])
            self.assertEqual(
                (await conn.execute(select(attempts.c.status))).scalar_one(),
                "discarded",
            )

    async def test_epoch_fences_late_result_while_job_still_running(self):
        jid = await self.started()
        claim = await self.chunk(jid)
        async with self.db.transaction() as conn:
            await conn.execute(
                jobs.update().where(jobs.c.id == jid).values(epoch=claim["epoch"] + 1)
            )
        self.assertFalse(await self.finish(claim))
        async with self.db.transaction() as conn:
            self.assertIsNone(
                (await conn.execute(select(chunks.c.output_ref))).scalar_one()
            )
            self.assertEqual(
                (await conn.execute(select(attempts.c.status))).scalar_one(),
                "discarded",
            )

    async def test_retry_failed_chunk_keeps_success(self):
        jid = await self.started()
        await self.finish(await self.chunk(jid))
        await self.finish(await self.chunk(jid, "chunk-2", 1), {"code": 503})
        await self.store.complete(jid)
        self.assertEqual((await self.store.get(jid))["status"], "failed")
        cmd = await self.store.command(
            jid, "retry_chunk", "op", "operator", "retry", {"chunk_id": "chunk-2"}
        )
        await self.store.acknowledge(cmd["id"])
        self.assertTrue((await self.store.begin_chunk(jid, "chunk-1", "w"))["cached"])
        await self.finish(await self.store.begin_chunk(jid, "chunk-2", "w"))
        await self.store.complete(jid)
        self.assertEqual((await self.store.get(jid))["status"], "completed")
        async with self.db.transaction() as conn:
            self.assertEqual(len((await conn.execute(select(attempts))).all()), 3)

    async def test_restart_crash_fencing(self):
        jid = await self.started()
        await self.finish(await self.chunk(jid))
        old = await self.chunk(jid, "chunk-2", 1)
        await self.db.close()
        self.db = Database(self.url, test_sqlite=True)
        await self.db.migrate()
        self.store = Store(self.db, clock=lambda: self.now)
        self.retention = Retention(self.store, self.objects)
        await self.store.recover(jid)
        await self.store.resume_recovered(jid)
        self.assertTrue(
            (await self.store.begin_chunk(jid, "chunk-1", "new-worker"))["cached"]
        )
        with self.assertRaises(Conflict):
            await self.finish(old)
        await self.finish(await self.store.begin_chunk(jid, "chunk-2", "new-worker"))
        await self.store.complete(jid)

    async def test_recover_claims_interrupts_old_worker(self):
        from ops_api.runtime import Runtime

        jid = await self.started()
        old = await self.chunk(jid)
        await Runtime(self.store).recover_claims(jid)
        new = await self.store.begin_chunk(jid, "chunk-1", "new-worker")
        self.assertNotEqual(old["attempt_id"], new["attempt_id"])
        with self.assertRaises(Conflict):
            await self.finish(old)
        self.assertTrue(await self.finish(new))

    async def test_stage_lease_rejects_stale_chunk_claim(self):
        from ops_api.runtime import Runtime

        jid = await self.started()
        await self.store.add_chunk(jid, "chunk-1", 0, "input")
        runtime = Runtime(self.store)
        await runtime.claim_stage(jid, "sft", "new-lease")
        with self.assertRaises(Conflict):
            await self.store.begin_chunk(
                jid, "chunk-1", "old-worker", stage_lease="old-lease"
            )
        self.assertFalse(
            (
                await self.store.begin_chunk(
                    jid, "chunk-1", "new-worker", stage_lease="new-lease"
                )
            )["cached"]
        )

    async def test_duplicate_claim_publish_and_conflicting_commands(self):
        jid = await self.started()
        claim = await self.chunk(jid)
        with self.assertRaises(Conflict):
            await self.store.begin_chunk(jid, "chunk-1", "other")
        with self.assertRaises(Conflict):
            await self.store.add_chunk(jid, "chunk-1", 0, "changed input")
        self.assertTrue(await self.finish(claim))
        self.assertTrue(await self.finish(claim))
        self.assertEqual((await self.store.overview())["attempts_finished"], 1)
        await self.store.command(jid, "pause", "op", "operator", "pause")
        cancellation = await self.store.command(
            jid, "cancel", "op", "operator", "cancel"
        )
        self.assertEqual(cancellation["status"], "pending")
        self.assertEqual((await self.store.get(jid))["status"], "cancel_requested")

    async def test_rbac_safe_delete_audit(self):
        jid = await self.started()
        with self.assertRaises(Forbidden):
            await self.store.command(jid, "pause", "v", "viewer", "x")
        with self.assertRaises(Conflict):
            await self.store.command(jid, "delete", "a", "admin", "x")
        with self.assertRaises(Forbidden):
            await self.store.command(jid, "delete", "op", "operator", "x")
        await self.finish(await self.chunk(jid))
        await self.store.complete(jid)
        with self.assertRaises(Conflict):
            await self.store.command(jid, "delete", "a", "admin", "x")
        await self.store.command(jid, "disable_recovery", "a", "admin", "disable")
        await self.store.command(jid, "delete", "a", "admin", "delete")
        self.assertEqual((await self.store.get(jid))["status"], "deleted")
        async with self.db.transaction() as conn:
            self.assertGreater(len((await conn.execute(select(audit))).all()), 0)

    async def test_retention_preview_protection_dry_run_control(self):
        jid = await self.started()
        await self.retention.policy("chunk_outputs", 1, True, "a", "admin")
        manifest = self.objects.put(b"checkpoint")
        aid = await self.retention.register(jid, "chunk_outputs", manifest)
        self.now += 2 * 86400
        self.assertEqual((await self.retention.preview("admin"))["count"], 0)
        await self.finish(await self.chunk(jid))
        await self.store.complete(jid)
        # TTL starts at terminal completion, not at upload/registration.
        self.assertEqual((await self.retention.preview("admin"))["count"], 0)
        await self.store.command(jid, "disable_recovery", "a", "admin", "disable")
        self.assertEqual((await self.retention.preview("admin"))["count"], 0)
        self.now += 86401
        self.assertEqual((await self.retention.preview("admin"))["count"], 2)
        dry = await self.retention.start("a", "admin")
        await self.retention.batch(dry)
        self.assertEqual(self.objects.get(manifest["key"]), b"checkpoint")
        run = await self.retention.start("a", "admin", False)
        await self.retention.control(run, "pause", "a", "admin")
        self.assertEqual(await self.retention.batch(run), 0)
        await self.retention.control(run, "resume", "a", "admin")
        self.assertEqual(await self.retention.batch(run), 2)
        self.assertEqual(await self.retention.batch(run), 0)
        async with self.db.transaction() as conn:
            self.assertEqual(
                (
                    await conn.execute(
                        select(artifacts.c.status).where(artifacts.c.id == aid)
                    )
                ).scalar_one(),
                "expired",
            )
            row = (
                (await conn.execute(select(runs).where(runs.c.id == run)))
                .mappings()
                .one()
            )
            self.assertEqual(row["deleted"], 2)
            self.assertEqual(row["status"], "completed")
        with self.assertRaises(FileNotFoundError):
            self.objects.get(manifest["key"])

    async def test_policy_update_reconciles_existing_terminal_artifacts(self):
        jid = await self.new("existing-artifact")
        manifest = self.objects.put(b"legacy object")
        aid = await self.retention.register(jid, "temporary_files", manifest)
        # Existing object was registered while no policy was enabled.
        async with self.db.transaction() as conn:
            self.assertIsNone(
                (
                    await conn.execute(
                        select(artifacts.c.expires).where(artifacts.c.id == aid)
                    )
                ).scalar_one()
            )
            await conn.execute(
                jobs.update()
                .where(jobs.c.id == jid)
                .values(status="completed", resumable=0, updated=self.now - 3 * 86400)
            )
        result = await self.retention.policy(
            "temporary_files", 1, True, "admin", "admin"
        )
        self.assertEqual(result["reconciled_artifacts"], 1)
        preview = await self.retention.preview("admin")
        self.assertEqual(preview["count"], 1)
        self.assertEqual(preview["bytes"], len(b"legacy object"))
        # Disabling the policy disarms deletion for existing as well as future objects.
        await self.retention.policy("temporary_files", 1, False, "admin", "admin")
        self.assertEqual((await self.retention.preview("admin"))["count"], 0)
        self.assertEqual(self.objects.get(manifest["key"]), b"legacy object")

    async def test_path_traversal_and_symlink(self):
        with self.assertRaises(Forbidden):
            await self.retention.preview("operator")
        for key in ["../../outside", "/etc/passwd", "a/../../b"]:
            with self.assertRaises(ValueError):
                self.objects.delete(key)
        manifest = self.objects.put(b"payload")
        prefix, digest = manifest["key"].split("/")
        target = Path(self.temp.name) / "outside"
        target.mkdir()
        (target / digest).write_bytes(b"protected")
        os.rename(
            self.objects.root / prefix, self.objects.root / (prefix + "-original")
        )
        os.symlink(target, self.objects.root / prefix)
        with self.assertRaises(OSError):
            self.objects.delete(manifest["key"])
        self.assertEqual((target / digest).read_bytes(), b"protected")

    async def test_bounded_cursor_page(self):
        for i in range(7):
            await self.new(str(i))
        seen, cursor = [], None
        while True:
            page = await self.store.page(jobs, cursor=cursor, limit=2)
            self.assertLessEqual(len(page["items"]), 2)
            seen += [r["id"] for r in page["items"]]
            cursor = page["next_cursor"]
            if cursor is None:
                break
        self.assertEqual(len(set(seen)), 7)
        with self.assertRaises(ValueError):
            await self.store.page(jobs, limit=500000)

    async def test_production_rejects_sqlite(self):
        with self.assertRaises(ValueError):
            Database("sqlite://")

    async def test_api_original_ui_trusted_mode_without_login_and_unavailable_executor(
        self,
    ):
        import httpx
        from unittest.mock import patch
        from ops_api.api import create_app

        app = create_app(self.db, self.objects)
        app.state.store.clock = lambda: self.now
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            with patch.dict(os.environ, {"OPS_TRUSTED_LOCAL_MODE": "false"}):
                self.assertEqual((await client.get("/v1/ops/jobs")).status_code, 401)
            with patch.dict(os.environ, {"OPS_TRUSTED_LOCAL_MODE": "true"}):
                home = await client.get("/")
                self.assertEqual(home.status_code, 200)
                self.assertIn("مانیتورینگ پایپلاین", home.text)
                self.assertNotIn("ورود امن", home.text)
                self.assertEqual((await client.get("/v1/auth/login")).status_code, 405)
                self.assertEqual((await client.get("/v1/admin/users")).status_code, 200)
                self.assertEqual(
                    (await client.get("/static/monitoring.js")).status_code, 200
                )
                self.assertEqual(
                    (await client.get("/v1/ops/overview")).status_code, 200
                )
                self.assertEqual(
                    (await client.get("/v1/ops/jobs?limit=500000")).status_code, 422
                )
                self.assertEqual((await client.get("/v1/ops/jobs")).json()["items"], [])
                self.assertEqual(
                    (
                        await client.post(
                            "/v1/ops/jobs",
                            headers={"Idempotency-Key": "x"},
                            json={"title": "x"},
                        )
                    ).status_code,
                    503,
                )
                self.assertEqual((await client.get("/ready")).status_code, 503)

    async def test_api_bearer_login_and_logout(self):
        import httpx
        from ops_api.api import create_app
        from ops_api.auth import Auth

        await Auth(self.store).create_user(
            "first-admin", "long-test-password", "admin", "bootstrap", "admin"
        )
        app = create_app(self.db, self.objects)
        app.state.store.clock = lambda: self.now
        with patch.dict(os.environ, {"OPS_TRUSTED_LOCAL_MODE": "false"}):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                self.assertEqual((await client.get("/v1/ops/jobs")).status_code, 401)
                bad = await client.post(
                    "/v1/auth/login",
                    json={"user": "first-admin", "password": "wrong-password"},
                )
                self.assertEqual(bad.status_code, 403)
                login = await client.post(
                    "/v1/auth/login",
                    json={"user": "first-admin", "password": "long-test-password"},
                )
                self.assertEqual(login.status_code, 200)
                headers = {"Authorization": "Bearer " + login.json()["access_token"]}
                self.assertEqual(
                    (await client.get("/v1/auth/me", headers=headers)).json()["role"],
                    "admin",
                )
                self.assertEqual(
                    (await client.get("/v1/ops/jobs", headers=headers)).status_code,
                    200,
                )
                self.assertEqual(
                    (await client.post("/v1/auth/logout", headers=headers)).status_code,
                    200,
                )
                self.assertEqual(
                    (await client.get("/v1/auth/me", headers=headers)).status_code,
                    401,
                )

    async def test_bootstrap_admin_refuses_second_user(self):
        from types import SimpleNamespace
        from ops_api import cli

        args = SimpleNamespace(action="bootstrap-admin", user_id="first-admin")
        with patch.dict(os.environ, {"OPS_DATABASE_URL": self.url}), patch.object(
            cli, "Database", return_value=self.db
        ), patch("getpass.getpass", return_value="long-test-password"):
            await cli.run(args)
            with self.assertRaisesRegex(RuntimeError, "users already exist"):
                await cli.run(args)
        async with self.db.transaction() as conn:
            rows = (await conn.execute(select(users.c.id))).scalars().all()
        self.assertEqual(rows, ["first-admin"])

    async def test_artifact_download_preserves_pdf_and_jsonl_types(self):
        import json
        import httpx
        from unittest.mock import patch
        from urllib.parse import unquote
        from ops_api.api import create_app

        jid = await self.new("download-formats")
        pdf_data = b"%PDF-1.4\n1 0 obj\nendobj\n%%EOF"
        jsonl_data = b'{"messages": []}\n'
        pdf_manifest = self.objects.put(pdf_data)
        jsonl_manifest = self.objects.put(jsonl_data)
        pdf_id = await self.retention.register(jid, "completed_datasets", pdf_manifest)
        jsonl_id = await self.retention.register(
            jid, "completed_datasets", jsonl_manifest
        )
        async with self.db.transaction() as conn:
            await conn.execute(
                stages.insert().values(
                    job_id=jid,
                    name="publish",
                    status="completed",
                    lease="",
                    started=self.now,
                    ended=self.now,
                    updated=self.now,
                    snapshot=json.dumps(
                        {
                            "files": {
                                "review/review_selected.pdf": pdf_id,
                                "sft/sft_pairs.jsonl": jsonl_id,
                            },
                            "job": {"status": "completed"},
                        },
                        ensure_ascii=False,
                    ),
                )
            )
        app = create_app(self.db, self.objects)
        with patch.dict(os.environ, {"OPS_TRUSTED_LOCAL_MODE": "true"}):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://test",
                follow_redirects=True,
            ) as client:
                pdf = await client.get(f"/v1/jobs/{jid}/download/review_selected.pdf")
                self.assertEqual(pdf.status_code, 200)
                self.assertEqual(pdf.content, pdf_data)
                self.assertTrue(
                    pdf.headers["content-type"].startswith("application/pdf")
                )
                self.assertIn(
                    "review_selected.pdf", unquote(pdf.headers["content-disposition"])
                )
                jsonl = await client.get(f"/v1/ops/artifacts/{jsonl_id}")
                self.assertEqual(jsonl.status_code, 200)
                self.assertEqual(jsonl.content, jsonl_data)
                self.assertTrue(
                    jsonl.headers["content-type"].startswith("application/x-ndjson")
                )
                self.assertIn(
                    "sft_pairs.jsonl", unquote(jsonl.headers["content-disposition"])
                )

    async def test_original_pdf_upload_artifact_keeps_pdf_extension(self):
        import json
        import httpx
        from unittest.mock import patch
        from urllib.parse import unquote
        from ops_api.api import create_app

        jid = await self.new("input-pdf")
        data = b"%PDF-1.5\n%%EOF"
        manifest = self.objects.put(data)
        aid = await self.retention.register(jid, "chunk_inputs", manifest)
        async with self.db.transaction() as conn:
            await conn.execute(
                jobs.update()
                .where(jobs.c.id == jid)
                .values(
                    config=json.dumps(
                        {"filename": "temp.pdf", "input_object": manifest}
                    )
                )
            )
        app = create_app(self.db, self.objects)
        with patch.dict(os.environ, {"OPS_TRUSTED_LOCAL_MODE": "true"}):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                response = await client.get(f"/v1/ops/artifacts/{aid}")
                self.assertEqual(response.status_code, 200)
                self.assertTrue(
                    response.headers["content-type"].startswith("application/pdf")
                )
                self.assertIn(
                    "temp.pdf", unquote(response.headers["content-disposition"])
                )

    async def test_jobs_page_newest_first_and_cursor(self):
        from ops_api.queries import jobs_page

        first = await self.store.create("first", {}, "operator", "operator", "key1")
        self.now += 10
        second = await self.store.create("second", {}, "operator", "operator", "key2")
        self.now += 10
        third = await self.store.create("third", {}, "operator", "operator", "key3")
        page = await jobs_page(self.store, limit=2)
        self.assertEqual([j["id"] for j in page["items"]], [third, second])
        self.assertIsNotNone(page["next_cursor"])
        rest = await jobs_page(self.store, cursor=page["next_cursor"], limit=2)
        self.assertEqual([j["id"] for j in rest["items"]], [first])
        self.assertIsNone(rest["next_cursor"])

    async def test_duplicate_publish_hash_conflict(self):
        jid = await self.started()
        claim = await self.chunk(jid)
        await self.finish(claim)
        with self.assertRaises(Conflict):
            await self.store.finish_chunk(
                claim["attempt_id"], self.checkpoints[claim["attempt_id"]][0], "b" * 64
            )

    async def test_cleanup_schedule_durable_disabled_and_no_duplicate(self):
        from ops_api.cleanup_worker import CleanupWorker

        worker = CleanupWorker(self.retention)
        self.assertIsNone(await worker.schedule())
        with self.assertRaises(Forbidden):
            await worker.configure(True, 60, "op", "operator")
        await worker.configure(False, 60, "a", "admin")
        self.now += 100
        self.assertIsNone(await worker.schedule())
        await worker.configure(True, 60, "a", "admin")
        self.now += 61
        run = await worker.schedule()
        self.assertIsNotNone(run)
        self.assertIsNone(await worker.schedule())
        await self.retention.control(run, "pause", "a", "admin")
        self.now += 61
        self.assertIsNone(await worker.schedule())
        await self.retention.control(run, "resume", "a", "admin")
        self.assertEqual(await worker.tick(), 1)
        async with self.db.transaction() as conn:
            self.assertEqual(
                (
                    await conn.execute(select(runs.c.status).where(runs.c.id == run))
                ).scalar_one(),
                "completed",
            )

    async def test_checkpoint_requires_registered_output(self):
        jid = await self.started()
        claim = await self.chunk(jid)
        with self.assertRaises(Conflict):
            await self.store.finish_chunk(
                claim["attempt_id"], "unregistered-output", "a" * 64
            )

    async def test_backup_restore_checksum_and_refuse_existing(self):
        from ops_api.backup import backup, restore

        jid = await self.started()
        await self.finish(await self.chunk(jid))
        await self.new("rabbit-backup")
        path = Path(self.temp.name) / "backup.jsonl"
        result = await backup(self.db, path)
        self.assertGreater(result["rows"], 0)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        with self.assertRaises(Conflict):
            await restore(self.db, path)
        target = Database(
            "sqlite:///" + self.temp.name + "/restored.sqlite", test_sqlite=True
        )
        await target.migrate()
        try:
            await restore(target, path)
            copy = Store(target)
            self.assertEqual((await copy.get(jid))["status"], "running")
            async with self.db.transaction() as conn:
                original_outbox = (
                    (await conn.execute(select(tracker_outbox.c.body))).scalars().all()
                )
            async with target.transaction() as conn:
                copied_outbox = (
                    (await conn.execute(select(tracker_outbox.c.body))).scalars().all()
                )
            self.assertTrue(original_outbox)
            self.assertEqual(sorted(copied_outbox), sorted(original_outbox))
            self.assertTrue(
                (await copy.begin_chunk(jid, "chunk-1", "new-worker"))["cached"]
            )
        finally:
            await target.close()
        broken = Path(self.temp.name) / "broken.jsonl"
        broken.write_bytes(
            path.read_bytes().replace(b'"sha256":', b'"sha256":"corrupt","ignored":', 1)
        )
        clean = Database(
            "sqlite:///" + self.temp.name + "/clean.sqlite", test_sqlite=True
        )
        await clean.migrate()
        try:
            with self.assertRaises(ValueError):
                await restore(clean, broken)
            self.assertEqual((await Store(clean).page(jobs))["items"], [])
        finally:
            await clean.close()
