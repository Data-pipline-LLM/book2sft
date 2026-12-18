"""Retention independent of generation; all destructive steps recheck job locks."""

import asyncio
from sqlalchemy import select, and_, func
from .schema import artifacts, policies, runs, jobs
from .store import authorize, uid, Conflict, Missing

CATEGORIES = {
    "temporary_files",
    "job_metadata",
    "chunk_inputs",
    "chunk_outputs",
    "task_details",
    "error_logs",
    "monitoring_events",
    "generated_artifacts",
    "completed_datasets",
}
TERMINAL = {"completed", "failed", "cancelled", "archived", "deleted"}


class Retention:
    def __init__(self, store, objects):
        self.store, self.objects = store, objects

    async def policy(self, category, days, enabled, actor, role):
        authorize(role, "admin")
        if (
            category not in CATEGORIES
            or type(days) is not int
            or not 1 <= days <= 36500
        ):
            raise ValueError("invalid retention category/days")
        async with self.store.db.transaction() as conn:
            # Lock a dedicated category via PostgreSQL advisory lock, including first insert.
            await self.store._serialize_key(conn, "retention-policy", category)
            old = (
                (
                    await conn.execute(
                        select(policies).where(policies.c.category == category)
                    )
                )
                .mappings()
                .first()
            )
            now = self.store.clock()
            values = dict(days=days, enabled=int(enabled), updated=now)
            if old:
                await conn.execute(
                    policies.update()
                    .where(policies.c.category == category)
                    .values(**values)
                )
            else:
                await conn.execute(
                    policies.insert().values(category=category, **values)
                )

            # Reconcile already-registered objects as well as future registrations.
            # For terminal jobs, the retention clock starts at the last job state
            # transition (jobs.updated); active jobs remain unexpired until
            # their first terminal transition. Resumable terminal jobs keep
            # an expiry but are protected by the deletion eligibility check.
            terminal_expiry = (
                select(jobs.c.updated + days * 86400)
                .where(jobs.c.id == artifacts.c.job_id)
                .scalar_subquery()
            )
            eligible_job = (
                select(jobs.c.id)
                .where(
                    and_(
                        jobs.c.id == artifacts.c.job_id,
                        jobs.c.status.in_(TERMINAL),
                    )
                )
                .exists()
            )
            if enabled:
                result = await conn.execute(
                    artifacts.update()
                    .where(
                        and_(
                            artifacts.c.category == category,
                            artifacts.c.status.in_(["available", "deleting"]),
                        )
                    )
                    .values(expires=terminal_expiry)
                    .where(eligible_job)
                )
                # Existing artifacts belonging to active jobs are explicitly
                # protected; terminal transition will assign their expiry.
                await conn.execute(
                    artifacts.update()
                    .where(
                        and_(
                            artifacts.c.category == category,
                            artifacts.c.status.in_(["available", "deleting"]),
                            ~eligible_job,
                        )
                    )
                    .values(expires=None)
                )
            else:
                result = await conn.execute(
                    artifacts.update()
                    .where(
                        and_(
                            artifacts.c.category == category,
                            artifacts.c.status.in_(["available", "deleting"]),
                        )
                    )
                    .values(expires=None)
                )
            reconciled = max(0, result.rowcount or 0)
            await self.store._audit(
                conn,
                actor,
                "retention_policy",
                category,
                {
                    "before": dict(old) if old else None,
                    "after": values,
                    "reconciled_artifacts": reconciled,
                    "applies_to": "existing and future artifacts",
                },
            )
        return {"reconciled_artifacts": reconciled}

    async def register(self, job_id, category, manifest, required=True):
        from .artifacts import validate_key

        validate_key(manifest["key"])
        if (
            category not in CATEGORIES
            or manifest["sha256"] != manifest["key"].split("/")[1]
            or manifest["size"] < 0
        ):
            raise ValueError("invalid manifest")
        async with self.store.db.transaction() as conn:
            job = await self.store._job(conn, job_id)
            if job["status"] == "deleted":
                raise Conflict("job deleted")
            policy = (
                (
                    await conn.execute(
                        select(policies).where(policies.c.category == category)
                    )
                )
                .mappings()
                .first()
            )
            expires = (
                max(self.store.clock(), job["updated"]) + policy["days"] * 86400
                if policy and policy["enabled"] and job["status"] in TERMINAL
                else None
            )
            aid = uid()
            await conn.execute(
                artifacts.insert().values(
                    id=aid,
                    job_id=job_id,
                    category=category,
                    key=manifest["key"],
                    sha256=manifest["sha256"],
                    size=manifest["size"],
                    created=self.store.clock(),
                    expires=expires,
                    required=int(required),
                    status="available",
                )
            )
            return aid

    def _eligible(self):
        return and_(
            artifacts.c.status.in_(["available", "deleting"]),
            artifacts.c.expires.is_not(None),
            artifacts.c.expires <= self.store.clock(),
            jobs.c.status.in_(TERMINAL),
            jobs.c.resumable == 0,
        )

    async def preview(self, role):
        authorize(role, "admin")
        async with self.store.db.transaction() as conn:
            count, size = (
                await conn.execute(
                    select(func.count(), func.coalesce(func.sum(artifacts.c.size), 0))
                    .select_from(artifacts.join(jobs, artifacts.c.job_id == jobs.c.id))
                    .where(self._eligible())
                )
            ).one()
        from .metadata_retention import MetadataRetention

        metadata = await MetadataRetention(self.store).preview()
        async with self.store.db.transaction() as conn:
            missing_expiry = (
                await conn.execute(
                    select(func.count())
                    .select_from(
                        artifacts.join(jobs, artifacts.c.job_id == jobs.c.id).join(
                            policies, artifacts.c.category == policies.c.category
                        )
                    )
                    .where(
                        and_(
                            policies.c.enabled == 1,
                            artifacts.c.status == "available",
                            artifacts.c.expires.is_(None),
                            jobs.c.status.in_(TERMINAL),
                            jobs.c.resumable == 0,
                        )
                    )
                )
            ).scalar_one()
            protected = (
                await conn.execute(
                    select(func.count())
                    .select_from(artifacts.join(jobs, artifacts.c.job_id == jobs.c.id))
                    .where(
                        and_(
                            artifacts.c.status == "available",
                            jobs.c.status.in_(TERMINAL),
                            jobs.c.resumable == 1,
                        )
                    )
                )
            ).scalar_one()
        return {
            "count": count,
            "bytes": size,
            "metadata_jobs_by_category": metadata,
            "artifacts_missing_expiry": missing_expiry,
            "resumable_artifacts_protected": protected,
            "dry_run": True,
            "protection": "active and all resumable jobs excluded",
            "impact": "eligible artifact objects are deleted; job summaries and audit remain",
        }

    async def start(self, actor, role, dry_run=True):
        authorize(role, "admin")
        rid = uid()
        async with self.store.db.transaction() as conn:
            await conn.execute(
                runs.insert().values(
                    id=rid,
                    actor=actor,
                    dry_run=int(dry_run),
                    status="running",
                    created=self.store.clock(),
                    updated=self.store.clock(),
                    deleted=0,
                    bytes=0,
                )
            )
            await self.store._audit(
                conn, actor, "retention_start", rid, {"dry_run": dry_run}
            )
        return rid

    async def control(self, run_id, action, actor, role):
        authorize(role, "admin")
        async with self.store.db.transaction() as conn:
            row = (
                (
                    await conn.execute(
                        select(runs).where(runs.c.id == run_id).with_for_update()
                    )
                )
                .mappings()
                .first()
            )
            if not row:
                raise Missing(run_id)
            states = {
                ("running", "pause"): "paused",
                ("paused", "resume"): "running",
                ("running", "cancel"): "cancelled",
                ("paused", "cancel"): "cancelled",
            }
            target = states.get((row["status"], action))
            if not target:
                raise Conflict("invalid cleanup transition")
            await conn.execute(
                runs.update()
                .where(runs.c.id == run_id)
                .values(status=target, updated=self.store.clock())
            )
            await self.store._audit(
                conn, actor, "retention_" + action, run_id, {"status": target}
            )

    async def batch(self, run_id, limit=100):
        if not 1 <= limit <= 250:
            raise ValueError("invalid batch size")
        # A dry run stores aggregate evidence and never touches objects.
        async with self.store.db.transaction() as conn:
            run = (
                (
                    await conn.execute(
                        select(runs).where(runs.c.id == run_id).with_for_update()
                    )
                )
                .mappings()
                .first()
            )
            if not run:
                raise Missing(run_id)
            if run["status"] != "running":
                return 0
            if run["dry_run"]:
                await conn.execute(
                    runs.update()
                    .where(runs.c.id == run_id)
                    .values(status="completed", updated=self.store.clock())
                )
                return 0
            candidates = (
                await conn.execute(
                    select(artifacts.c.id, artifacts.c.job_id)
                    .select_from(artifacts.join(jobs, artifacts.c.job_id == jobs.c.id))
                    .where(self._eligible())
                    .order_by(artifacts.c.expires, artifacts.c.id)
                    .limit(limit)
                )
            ).all()
            if not candidates:
                await conn.execute(
                    runs.update()
                    .where(runs.c.id == run_id)
                    .values(status="completed", updated=self.store.clock())
                )
        removed = 0
        for aid, job_id in candidates:
            # All lifecycle operations take the same job lock; a concurrent retry
            # cannot begin while its required artifacts are being deleted.
            async with self.store.db.transaction() as conn:
                run = (
                    (
                        await conn.execute(
                            select(runs).where(runs.c.id == run_id).with_for_update()
                        )
                    )
                    .mappings()
                    .one()
                )
                if run["status"] != "running":
                    break
                job = await self.store._job(conn, job_id)
                artifact = (
                    (
                        await conn.execute(
                            select(artifacts)
                            .where(artifacts.c.id == aid)
                            .with_for_update()
                        )
                    )
                    .mappings()
                    .one()
                )
                if (
                    job["status"] not in TERMINAL
                    or job["resumable"]
                    or artifact["status"] not in {"available", "deleting"}
                ):
                    continue
                try:
                    await asyncio.to_thread(self.objects.delete, artifact["key"])
                except Exception as exc:
                    await conn.execute(
                        runs.update()
                        .where(runs.c.id == run_id)
                        .values(
                            status="failed",
                            error=type(exc).__name__,
                            updated=self.store.clock(),
                        )
                    )
                    await self.store._audit(
                        conn,
                        run["actor"],
                        "retention_error",
                        aid,
                        {"error_type": type(exc).__name__},
                    )
                    break
                # If DB commit fails after object deletion, another batch retries
                # the idempotent delete. Only this transaction counts the result.
                await conn.execute(
                    artifacts.update()
                    .where(artifacts.c.id == aid)
                    .values(status="expired")
                )
                await conn.execute(
                    runs.update()
                    .where(runs.c.id == run_id)
                    .values(
                        deleted=runs.c.deleted + 1,
                        bytes=runs.c.bytes + artifact["size"],
                        updated=self.store.clock(),
                    )
                )
                await self.store._audit(
                    conn,
                    run["actor"],
                    "artifact_expired",
                    aid,
                    {"job_id": job_id, "bytes": artifact["size"]},
                )
                removed += 1
        return removed
