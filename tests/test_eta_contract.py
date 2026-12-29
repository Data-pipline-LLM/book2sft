"""Contract tests for the legacy-compatible ETA calculation."""

import math
import tempfile
import unittest
from pathlib import Path

from ops_api.analytics import estimate_eta
from ops_api.db import Database
from ops_api.schema import chunks, jobs, rollups
from ops_api.store import Store


class EstimateEtaTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(
            "sqlite:///" + str(Path(self.tmp.name) / "ops.sqlite"), test_sqlite=True
        )
        await self.db.migrate()
        self.now = 1_700_000_000.0
        self.store = Store(self.db, clock=lambda: self.now)

    async def asyncTearDown(self):
        await self.db.close()
        self.tmp.cleanup()

    async def create_job(self, title):
        return await self.store.create(
            title, {"input_type": "pdf"}, "op", "operator", title
        )

    async def add_chunk(self, job_id, name, status):
        async with self.db.transaction() as conn:
            await conn.execute(
                chunks.insert().values(
                    job_id=job_id,
                    id=name,
                    ordinal=int(name.rsplit("-", 1)[-1]),
                    status=status,
                    attempt=0,
                    input_ref="{}",
                    updated=self.now,
                )
            )

    async def test_insufficient_data_reports_unknowns_without_inventing_eta(self):
        known = await self.create_job("known")
        await self.add_chunk(known, "pending-0", "pending")
        await self.add_chunk(known, "pending-1", "pending")
        await self.add_chunk(known, "completed-2", "completed")
        await self.create_job("unknown-queued")
        finished = await self.create_job("unknown-completed")
        async with self.db.transaction() as conn:
            await conn.execute(
                jobs.update().where(jobs.c.id == finished).values(status="completed")
            )

        result = await estimate_eta(self.store)
        self.assertEqual(result["pending_known_chunks"], 2)
        self.assertEqual(result["books_with_unknown_chunk_count"], 1)
        self.assertEqual(result["observed_successes"], 0)
        self.assertEqual(result["window_seconds"], 3600)
        self.assertIsNone(result["eta_seconds"])
        self.assertIsNone(result["lower_seconds"])
        self.assertIsNone(result["upper_seconds"])
        self.assertEqual(result["uncertainty"], "insufficient_data")
        self.assertIn("known chunks only", result["scope"])

    async def test_eta_uses_last_hour_successes_and_poisson_bounds(self):
        known = await self.create_job("known")
        for i in range(20):
            await self.add_chunk(known, f"pending-{i}", "pending")
        bucket = int(self.now // 60) * 60
        rows = [
            {
                "bucket": bucket - 600,
                "service": "worker",
                "stage": "sft",
                "calls": 100,
                "errors": 0,
                "retries": 0,
                "generated": 0,
                "accepted": 0,
                "duration_sum": 0.0,
                "duration_hist": "{}",
                "quality_sum": 0.0,
                "quality_count": 0,
                "reasons": "{}",
            },
            {
                "bucket": bucket - 120,
                "service": "worker",
                "stage": "sft",
                "calls": 30,
                "errors": 10,
                "retries": 0,
                "generated": 0,
                "accepted": 0,
                "duration_sum": 0.0,
                "duration_hist": "{}",
                "quality_sum": 0.0,
                "quality_count": 0,
                "reasons": "{}",
            },
            {
                # Older than the one-hour window, so it must be ignored.
                "bucket": bucket - 7200,
                "service": "worker",
                "stage": "sft",
                "calls": 500,
                "errors": 0,
                "retries": 0,
                "generated": 0,
                "accepted": 0,
                "duration_sum": 0.0,
                "duration_hist": "{}",
                "quality_sum": 0.0,
                "quality_count": 0,
                "reasons": "{}",
            },
        ]
        async with self.db.transaction() as conn:
            for row in rows:
                await conn.execute(rollups.insert().values(**row))

        result = await estimate_eta(self.store)
        completed = 120
        rate = completed / 3600
        spread = 1.96 * math.sqrt(completed) / 3600
        self.assertEqual(result["pending_known_chunks"], 20)
        self.assertEqual(result["observed_successes"], completed)
        self.assertAlmostEqual(result["eta_seconds"], 20 / rate)
        self.assertAlmostEqual(result["lower_seconds"], 20 / (rate + spread))
        self.assertAlmostEqual(result["upper_seconds"], 20 / (rate - spread))
        self.assertIn("Poisson", result["uncertainty"])


if __name__ == "__main__":
    unittest.main()
