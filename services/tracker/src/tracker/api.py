"""Private Tracker claim API for queue workers."""

import hmac
import os

import asyncpg
from fastapi import FastAPI, Header, HTTPException, Request

from packages.contracts import Envelope
from .claims import claim, heartbeat


def create_app(pool=None, token=None):
    app = FastAPI(title="Book2SFT Tracker Internal API")
    expected = token if token is not None else os.getenv("OPS_SERVICE_TOKEN", "")

    @app.on_event("startup")
    async def startup():
        if not expected:
            raise RuntimeError("OPS_SERVICE_TOKEN is required")
        app.state.pool = pool or await asyncpg.create_pool(
            os.environ["TRACKER_DATABASE_URL"]
        )

    @app.on_event("shutdown")
    async def shutdown():
        if pool is None:
            await app.state.pool.close()

    @app.get("/health")
    async def health():
        return {"status": "alive"}

    @app.post("/internal/claims")
    async def claim_route(request: Request, x_service_token: str = Header(default="")):
        if not expected or not hmac.compare_digest(x_service_token, expected):
            raise HTTPException(401, "unauthorized")
        try:
            event = Envelope.from_json(await request.body())
            lease = await claim(app.state.pool, event)
        except (ValueError, TypeError) as exc:
            raise HTTPException(422, str(exc)) from exc
        if lease is None:
            raise HTTPException(409, "claim unavailable")
        return {"lease": lease}

    @app.post("/internal/heartbeats/{lease}")
    async def heartbeat_route(
        lease: str, request: Request, x_service_token: str = Header(default="")
    ):
        if not expected or not hmac.compare_digest(x_service_token, expected):
            raise HTTPException(401, "unauthorized")
        try:
            event = Envelope.from_json(await request.body())
        except (ValueError, TypeError) as exc:
            raise HTTPException(422, str(exc)) from exc
        if not await heartbeat(app.state.pool, event, lease):
            raise HTTPException(409, "lease superseded")
        return {"ok": True}

    return app


app = create_app()
