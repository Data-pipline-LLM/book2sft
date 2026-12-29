"""Regression tests for LLM Caller HTTP client proxy behavior."""

import asyncio
import importlib
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx


REPO = Path(__file__).resolve().parents[1]


def load_worker():
    src = str(REPO / "services/llm-caller/src")
    if src not in sys.path:
        sys.path.insert(0, src)
    return importlib.import_module("llm_caller.worker")


def test_llm_caller_ignores_proxy_environment(monkeypatch):
    worker = load_worker()
    captured = {}
    events = []
    caller_args = {}
    consumed = []

    class FakeChannel:
        async def set_qos(self, prefetch_count):
            self.prefetch_count = prefetch_count

        async def declare_queue(self, name, **kwargs):
            return SimpleNamespace(name=name)

    class FakeConnection:
        async def channel(self, **kwargs):
            return FakeChannel()

        async def close(self):
            events.append("connection-closed")

    async def connect(url):
        events.append(("connect", url))
        return FakeConnection()

    class FakeServer:
        async def wait_closed(self):
            events.append("server-closed")

        def close(self):
            events.append("server-close-called")

    async def start_server(handler, host, port):
        events.append(("start-server", host, port))
        return FakeServer()

    class FakeCaller:
        def __init__(self, channel, client, profiles, maximum, initial=None):
            caller_args.update(
                channel=channel,
                client=client,
                profiles=profiles,
                maximum=maximum,
                initial=initial,
            )

        async def dispatch(self):
            await asyncio.sleep(0)

    async def fake_consume(queue, caller, retry=False):
        consumed.append((queue.name, retry))

    class FakeAsyncClient:
        def __init__(self, **kwargs):
            captured.update(kwargs)
            events.append("client-created")

        async def __aenter__(self):
            return object()

        async def __aexit__(self, *exc):
            events.append("client-closed")
            return False

    monkeypatch.setitem(
        sys.modules,
        "aio_pika",
        SimpleNamespace(connect_robust=connect),
    )
    monkeypatch.setattr(worker, "Caller", FakeCaller)
    monkeypatch.setattr(worker, "consume", fake_consume)
    monkeypatch.setattr(worker.asyncio, "start_server", start_server)
    monkeypatch.setattr(worker.httpx, "AsyncClient", FakeAsyncClient)

    monkeypatch.setenv("RABBITMQ_URL", "amqp://test/")
    monkeypatch.setenv("LLM_BASE_URL", "http://model/v1")
    monkeypatch.setenv("LLM_API_KEY", "secret")
    monkeypatch.delenv("LLM_CHUNKER_BASE_URL", raising=False)
    monkeypatch.delenv("LLM_SFT_BASE_URL", raising=False)
    monkeypatch.delenv("LLM_CHUNKER_API_KEY", raising=False)
    monkeypatch.delenv("LLM_SFT_API_KEY", raising=False)
    monkeypatch.setenv("LLM_CALLER_MAX_CONCURRENCY", "4")
    monkeypatch.setenv("LLM_CALLER_INITIAL_CONCURRENCY", "1")
    monkeypatch.setenv("LLM_CALLER_QUEUE_LIMIT", "8")
    monkeypatch.setenv("LLM_CALLER_HTTP_TIMEOUT", "30")
    # Even with proxy variables present, the caller must not hand its HTTP
    # traffic to an implicit environment proxy.
    monkeypatch.setenv("ALL_PROXY", "socks5://host.docker.internal:1081")
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.invalid:8080")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:8443")

    asyncio.run(worker.run())

    assert captured["trust_env"] is False
    assert isinstance(captured["timeout"], httpx.Timeout)
    assert captured["timeout"].read == 30
    assert captured["timeout"].connect == 30
    assert caller_args["profiles"] == {
        "chunker": ("http://model/v1", "secret"),
        "sft": ("http://model/v1", "secret"),
    }
    assert caller_args["maximum"] == 4 and caller_args["initial"] == 1
    assert consumed == [("q.llm.requests", False), ("q.llm.retry", True)]
    assert events.count("connection-closed") == 1
    assert "client-closed" in events
    assert "server-close-called" in events and "server-closed" in events
