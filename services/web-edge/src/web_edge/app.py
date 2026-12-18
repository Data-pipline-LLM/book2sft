"""Compatibility edge while jobs drain from the existing operations API."""

import os
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import Response, StreamingResponse


HOP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
}


def create_app(
    upstream_url: str | None = None, client: httpx.AsyncClient | None = None
):
    base = (upstream_url or os.getenv("LEGACY_API_URL", "http://api:8088")).rstrip("/")
    owns_client = client is None
    client = client or httpx.AsyncClient(timeout=None, follow_redirects=False)

    @asynccontextmanager
    async def lifespan(app):
        try:
            yield
        finally:
            if owns_client:
                await client.aclose()

    app = FastAPI(title="Book2SFT Web Edge", lifespan=lifespan)

    @app.api_route(
        "/{path:path}",
        methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"],
    )
    async def proxy(path: str, request: Request):
        headers = {
            key: value
            for key, value in request.headers.items()
            if key.lower() not in HOP_HEADERS | {"host", "content-length"}
        }
        url = f"{base}/{path}"
        if request.url.query:
            url += "?" + request.url.query
        content = (
            request.stream() if request.method in {"POST", "PUT", "PATCH"} else None
        )
        upstream = client.build_request(
            request.method, url, headers=headers, content=content
        )
        try:
            response = await client.send(upstream, stream=True)
        except httpx.HTTPError:
            return Response(status_code=503)
        response_headers = [
            (key, value)
            for key, value in response.headers.raw
            if key.decode().lower() not in HOP_HEADERS | {"content-length"}
        ]

        async def body():
            try:
                async for part in response.aiter_raw():
                    yield part
            finally:
                await response.aclose()

        outgoing = StreamingResponse(body(), status_code=response.status_code)
        outgoing.raw_headers = response_headers
        return outgoing

    return app


app = create_app()
