"""Bounded operational UI data, upload compatibility and streaming downloads."""

import asyncio
import json
import os
import time
import uuid
from pathlib import Path
import httpx
from fastapi import Depends, HTTPException, Header, Request
from fastapi.responses import HTMLResponse, StreamingResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sqlalchemy import select, and_, func
from .schema import stages, chunks, attempts, artifacts, jobs, events
from .queries import job_detail, event_page, pack
from .analytics import Analytics
from .store import authorize, Missing, encoded


class Bulk(BaseModel):
    job_ids: list[str] = Field(max_length=100, min_length=1)
    action: str


def install(app, store, objects, principal, worker_available):
    analytics = Analytics(store)
    app.state.sse_count = 0
    configured_frontend = os.getenv("OPS_FRONTEND_DIR")
    asset_root = (
        Path(configured_frontend)
        if configured_frontend
        else Path(__file__).resolve().parents[3] / "frontend" / "src"
    )

    @app.get("/", response_class=HTMLResponse)
    async def dashboard():
        return (asset_root / "index.html").read_text()

    if asset_root.exists():
        app.mount("/static", StaticFiles(directory=asset_root), name="static")

    @app.post("/v1/jobs", status_code=202)
    async def compatibility_upload(request: Request, p=Depends(principal)):
        authorize(p["role"])
        await worker_available()
        from .ingestion import submit

        form = await request.form(max_files=3, max_fields=10)
        uploads = [
            form.get(key)
            for key in ("pdf_file", "ocr_file", "input_file")
            if form.get(key) is not None
        ]
        if len(uploads) != 1 or not hasattr(uploads[0], "file"):
            raise HTTPException(422, "supply exactly one PDF/OCR file")
        upload = uploads[0]
        extension = Path(upload.filename or "").suffix.lower()
        if extension not in {".pdf", ".json"}:
            raise HTTPException(415, "PDF or OCR JSON required")
        kind = "ocr_json" if extension == ".json" else "pdf"
        try:
            jid = await submit(
                store,
                objects,
                upload,
                title=str(form.get("book_title") or ""),
                category=str(form.get("category") or ""),
                domain=str(form.get("domain") or "general"),
                input_type=kind,
                actor=p["id"],
                role=p["role"],
                key=request.headers.get("Idempotency-Key") or str(uuid.uuid4()),
                max_bytes=int(os.getenv("MAX_UPLOAD_MB", "500")) * 1024 * 1024,
            )
        finally:
            await upload.close()
        return {
            "job_id": jid,
            "status": (await store.get(jid))["status"],
            "input_type": kind,
            "ocr_skipped": kind == "ocr_json",
            "status_url": f"/v1/jobs/{jid}",
            "events_url": f"/v1/jobs/{jid}/events",
        }

    @app.get("/v1/jobs/{jid}")
    async def legacy_status(jid: str, p=Depends(principal)):
        detail = await job_detail(store, jid, p["role"])
        async with store.db.transaction() as conn:
            snapshots = (
                (
                    await conn.execute(
                        select(stages.c.snapshot)
                        .where(stages.c.job_id == jid)
                        .order_by(stages.c.updated.desc())
                    )
                )
                .scalars()
                .all()
            )
        original = next(
            (json.loads(row)["job"] for row in snapshots if "job" in json.loads(row)),
            {},
        )
        files = {path for row in snapshots for path in json.loads(row).get("files", {})}
        downloads = {Path(path).stem: True for path in files}
        downloads.update(
            {
                "sft_jsonl": "sft/sft_pairs.jsonl" in files,
                "review_pdf": "review/review_selected.pdf" in files,
                "review_all_pdf": "review/review_all_evaluated.pdf" in files,
            }
        )
        original["result"] = {**original.get("result", {}), "downloads": downloads}
        if p["role"] == "viewer":
            original.pop("error", None)
        return {
            **original,
            "job_id": jid,
            "book_title": detail["title"],
            "stage": original.get("stage")
            or ("completed" if detail["status"] == "completed" else "queued"),
            "progress": original.get(
                "progress", 100 if detail["status"] == "completed" else 0
            ),
            **detail,
        }

    @app.get("/v1/jobs/{jid}/download/{name}")
    async def legacy_download(jid: str, name: str, p=Depends(principal)):
        authorize(p["role"])
        if "/" in name or "\\" in name or ".." in name:
            raise Missing(name)
        async with store.db.transaction() as conn:
            snapshots = (
                (
                    await conn.execute(
                        select(stages.c.snapshot)
                        .where(stages.c.job_id == jid)
                        .order_by(stages.c.updated.desc())
                        .limit(5)
                    )
                )
                .scalars()
                .all()
            )
        for snapshot in snapshots:
            for path, ref in json.loads(snapshot).get("files", {}).items():
                if Path(path).name == name:
                    return RedirectResponse("/v1/ops/artifacts/" + ref, status_code=307)
        raise Missing(name)

    @app.get("/v1/jobs/{jid}/events")
    async def live(
        jid: str,
        request: Request,
        p=Depends(principal),
        last_event_id: str | None = Header(default=None),
    ):
        await store.get(jid)
        if app.state.sse_count >= 100:
            raise HTTPException(429, "live connection capacity reached")
        app.state.sse_count += 1

        async def stream():
            cursor, started = last_event_id, time.monotonic()
            try:
                while (
                    time.monotonic() - started < 300
                    and not await request.is_disconnected()
                ):
                    rows = await event_page(store, jid, cursor)
                    for row in rows:
                        cursor = pack([row["at"], row["id"]])
                        yield "id: " + cursor + "\ndata: " + encoded(row) + "\n\n"
                    if not rows:
                        yield ": heartbeat\n\n"
                    await asyncio.sleep(2)
            finally:
                app.state.sse_count -= 1

        return StreamingResponse(stream(), media_type="text/event-stream")

    @app.get("/v1/ops/jobs/{jid}/stages")
    async def stage_list(jid: str, p=Depends(principal)):
        return {"items": (await job_detail(store, jid, p["role"]))["stages"]}

    @app.get("/v1/ops/jobs/{jid}/errors")
    async def errors(
        jid: str, cursor: str | None = None, limit: int = 100, p=Depends(principal)
    ):
        authorize(p["role"])
        return await store.page(
            attempts, job_id=jid, cursor=cursor, limit=limit, status="failed"
        )

    @app.get("/v1/ops/jobs/{jid}/chunks/{cid}")
    async def chunk_detail(jid: str, cid: str, p=Depends(principal)):
        authorize(p["role"])
        async with store.db.transaction() as conn:
            row = (
                (
                    await conn.execute(
                        select(chunks).where(
                            and_(chunks.c.job_id == jid, chunks.c.id == cid)
                        )
                    )
                )
                .mappings()
                .first()
            )
            history = [
                dict(r)
                for r in (
                    await conn.execute(
                        select(attempts)
                        .where(
                            and_(attempts.c.job_id == jid, attempts.c.chunk_id == cid)
                        )
                        .order_by(attempts.c.number.desc())
                        .limit(100)
                    )
                ).mappings()
            ]
        if not row:
            raise Missing(cid)
        template = os.getenv("LANGFUSE_TRACE_URL_TEMPLATE", "")
        for item in history:
            item["trace_url"] = (
                template.replace("{trace_id}", item["trace_id"]) if template else None
            )
        return {
            **dict(row),
            "attempts": history,
            "attempt_history_truncated": len(history) == 100,
        }

    @app.get("/v1/ops/analytics")
    async def charts(
        since: float | None = None,
        until: float | None = None,
        max_points: int = 240,
        p=Depends(principal),
    ):
        end = until if until is not None else store.clock()
        return await analytics.series(
            since if since is not None else end - 86400, end, max_points
        )

    @app.get("/v1/ops/live-pipeline")
    async def live_pipeline(limit: int = 50, p=Depends(principal)):
        from .live_pipeline import live_snapshot

        return await live_snapshot(store, limit=limit)

    @app.get("/v1/ops/live-llm")
    async def live_llm(p=Depends(principal)):
        # Metrics only: never route model requests or send service credentials.
        url = os.getenv("LLM_CALLER_BASE_URL", "http://llm-caller:8082").rstrip("/")
        try:
            async with httpx.AsyncClient(timeout=2.5) as client:
                response = await client.get(url + "/internal/metrics")
                response.raise_for_status()
            raw = response.json()
            capacity = int(raw.get("capacity") or 0)
            active = int(raw.get("active") or 0)
            return {
                "available": True,
                "at": store.clock(),
                "capacity": capacity,
                "max_concurrency": raw.get("max_concurrency"),
                "target_reached": bool(raw.get("target_reached")),
                "active": active,
                "queued": raw.get("queued"),
                "queue_limit": raw.get("queue_limit"),
                "slots_available": max(0, capacity - active),
                "total_completed": raw.get("total_completed"),
                "total_failed": raw.get("total_failed"),
                "total_retries": raw.get("total_retries") or 0,
                "total_rejected": raw.get("total_rejected") or 0,
                "clients": raw.get("clients") or {},
                "counter_scope": "since_caller_start",
                "per_book_available": False,
            }
        except (httpx.HTTPError, ValueError, TypeError):
            # Connection failure is unknown, never silently report zero calls.
            return {
                "available": False,
                "at": store.clock(),
                "reason": "gateway metrics unavailable",
            }

    @app.get("/v1/ops/services")
    async def services(p=Depends(principal)):
        urls = {
            "ops_api": "http://127.0.0.1:8088",
            "tracker_api": os.getenv("TRACKER_API_URL", "http://tracker-api:8081"),
            "llm_caller": os.getenv("LLM_CALLER_BASE_URL", "http://llm-caller:8082"),
        }

        async def check(name, url):
            started = time.monotonic()
            try:
                async with httpx.AsyncClient(timeout=3) as client:
                    response = await client.get(url.rstrip("/") + "/health")
                result = {
                    "name": name,
                    "health": "healthy" if response.is_success else "unhealthy",
                    "probe_latency_sec": time.monotonic() - started,
                    "at": store.clock(),
                }
                if name == "llm_caller" and response.is_success:
                    async with httpx.AsyncClient(timeout=3) as client:
                        metrics_response = await client.get(
                            url.rstrip("/") + "/internal/metrics"
                        )
                    metrics_payload = (
                        metrics_response.json() if metrics_response.is_success else {}
                    )
                    result["metrics"] = {
                        "active": int(metrics_payload.get("active") or 0),
                        "capacity": int(metrics_payload.get("capacity") or 0),
                        "max_concurrency": metrics_payload.get("max_concurrency"),
                        "queued": int(metrics_payload.get("queued") or 0),
                        "slots_available": max(
                            0,
                            int(metrics_payload.get("capacity") or 0)
                            - int(metrics_payload.get("active") or 0),
                        ),
                        "target_reached": bool(metrics_payload.get("target_reached")),
                        "total_completed": int(
                            metrics_payload.get("total_completed") or 0
                        ),
                        "total_failed": int(metrics_payload.get("total_failed") or 0),
                        "total_retries": int(
                            metrics_payload.get("total_retries") or 0
                        ),
                        "clients": metrics_payload.get("clients") or {},
                    }
                return result
            except httpx.HTTPError:
                return {
                    "name": name,
                    "health": "unknown",
                    "probe_latency_sec": None,
                    "at": store.clock(),
                }

        fleet = await analytics.fleet()
        checks = await asyncio.gather(*(check(name, url) for name, url in urls.items()))
        import aio_pika

        main_queues = {
            "ocr-worker": "q.ocr",
            "chunker-worker": "q.chunker",
            "sft-worker": "q.sft",
            "review": "q.review",
            "publish": "q.publish",
            "tracker": "q.events",
        }
        queue_specs = [
            ("q.ocr", "work", "ocr-worker"),
            ("q.chunker", "work", "chunker-worker"),
            ("q.sft", "work", "sft-worker"),
            ("q.review", "work", "review"),
            ("q.publish", "work", "publish"),
            ("q.events", "work", "tracker"),
            ("q.commands", "control", "tracker"),
            ("q.llm.requests", "llm", "llm-caller"),
            ("q.llm.retry", "retry", "llm-caller"),
        ]
        for base in ("q.ocr", "q.chunker", "q.sft", "q.review", "q.publish", "q.events", "q.commands"):
            queue_specs.append((base + ".retry", "retry", base.removeprefix("q.")))
            queue_specs.append((base + ".dlq", "dlq", base.removeprefix("q.")))
        rabbit_queues = []
        rabbit_available = False
        try:
            connection = await asyncio.wait_for(
                aio_pika.connect(os.environ["RABBITMQ_URL"]), 3
            )
            rabbit_available = True
            try:
                for queue_name, kind, worker in queue_specs:
                    ready = None
                    consumers = None
                    health = "unknown"
                    try:
                        channel = await connection.channel()
                        try:
                            queue = await channel.declare_queue(
                                queue_name, passive=True
                            )
                            declaration = queue.declaration_result
                            consumers = int(declaration.consumer_count or 0)
                            ready = int(getattr(declaration, "message_count", 0) or 0)
                            health = "healthy" if consumers else "unhealthy"
                        finally:
                            await channel.close()
                    except aio_pika.exceptions.AMQPException:
                        pass
                    rabbit_queues.append(
                        {
                            "name": queue_name,
                            "kind": kind,
                            "worker": worker,
                            "ready": ready,
                            "consumers": consumers,
                            "health": health,
                        }
                    )
                    for label, name in main_queues.items():
                        if name != queue_name:
                            continue
                        checks.append(
                            {
                                "name": label,
                                "queue": queue_name,
                                "health": health,
                                "consumers": consumers,
                                "messages": ready,
                                "at": store.clock(),
                            }
                        )
                        fleet["workers"].append(
                            {
                                "id": queue_name,
                                "kind": label,
                                "health": health,
                                "capacity": consumers or 0,
                                "ready": ready,
                                "heartbeat": store.clock(),
                            }
                        )
            finally:
                await connection.close()
        except (
            OSError,
            asyncio.TimeoutError,
            aio_pika.exceptions.AMQPException,
            KeyError,
        ):
            checks.extend(
                {
                    "name": name,
                    "health": "unknown",
                    "consumers": None,
                    "messages": None,
                    "at": store.clock(),
                }
                for name in main_queues
            )
        fleet["rabbitmq"] = {
            "available": rabbit_available,
            "queues": rabbit_queues,
            "at": store.clock(),
        }
        fleet["services"] = checks
        fleet["telemetry"] = __import__("ops_api.telemetry", fromlist=["status"]).status
        url_template = os.getenv("LANGFUSE_TRACE_URL_TEMPLATE", "")
        fleet["trace_url_template"] = (
            url_template
            if url_template.startswith("https://") and "{trace_id}" in url_template
            else ""
        )
        return fleet

    @app.post("/v1/ops/bulk", status_code=202)
    async def bulk(body: Bulk, p=Depends(principal), idempotency_key: str = Header()):
        import hashlib

        authorize(p["role"])
        if body.action not in {"pause", "resume", "cancel", "retry", "archive"}:
            raise HTTPException(422, "unsupported bulk action")
        await worker_available()
        result = []
        for jid in dict.fromkeys(body.job_ids):
            key = hashlib.sha256((idempotency_key + ":" + jid).encode()).hexdigest()
            try:
                command = await store.command(jid, body.action, p["id"], p["role"], key)
                result.append(
                    {"job_id": jid, "command_id": command["id"], "status": "accepted"}
                )
            except (ValueError, Missing) as exc:
                result.append(
                    {"job_id": jid, "status": "rejected", "error": type(exc).__name__}
                )
            except Exception as exc:
                from .store import Conflict

                if not isinstance(exc, Conflict):
                    raise
                result.append({"job_id": jid, "status": "conflict"})
        return {"items": result}
