"""Regression tests for SFT worker RabbitMQ connection usage and cleanup."""

import asyncio
import importlib
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest


REPO = Path(__file__).resolve().parents[1]


def load_worker():
    src = str(REPO / "services/sft-worker/src")
    if src not in sys.path:
        sys.path.insert(0, src)
    return importlib.import_module("sft_worker.worker")


def run_worker(monkeypatch, *, fail_consume=False):
    worker = load_worker()
    connections = []
    connect_urls = []
    bridges = []
    outboxes = []
    consumed = {}

    class FakeChannel:
        def __init__(self, owner):
            self.owner = owner

    class FakeConnection:
        def __init__(self, url):
            self.url = url
            self.channels = []
            self.closed = False

        async def channel(self, **kwargs):
            channel = FakeChannel(self)
            self.channels.append(channel)
            return channel

        async def close(self):
            self.closed = True

    async def connect(url):
        connect_urls.append(url)
        connection = FakeConnection(url)
        connections.append(connection)
        return connection

    class FakeBridge:
        def __init__(self, connection, profile, port=8765):
            self.connection = connection
            self.profile = profile
            self.port = 8765
            self.channel = None
            self.closed = False
            self.started = False
            bridges.append(self)

        async def start(self):
            self.channel = await self.connection.channel(
                publisher_confirms=True, on_return_raises=True
            )
            self.started = True
            return self

        async def close(self):
            self.closed = True

    class FakeOutbox:
        def __init__(self, path):
            self.path = path
            self.closed = False
            outboxes.append(self)

        async def flush(self, channel):
            self.flushed_with = channel

        def close(self):
            self.closed = True

    async def fake_consume(
        channel, client, objects, bucket, tracker_url, token, outbox, lock
    ):
        consumed.update(
            channel=channel,
            client=client,
            objects=objects,
            bucket=bucket,
            tracker_url=tracker_url,
            token=token,
            outbox=outbox,
            lock=lock,
        )
        if fail_consume:
            raise RuntimeError("consume failed")

    real_asyncio = asyncio

    async def fake_gather(*coroutines):
        relay, consume_coro = coroutines
        # The relay loop is intentionally infinite; close its unstarted
        # coroutine so the test only exercises startup and shutdown cleanup.
        relay.close()
        return [await consume_coro]

    monkeypatch.setitem(
        sys.modules,
        "aio_pika",
        SimpleNamespace(connect_robust=connect),
    )
    monkeypatch.setitem(
        sys.modules,
        "boto3",
        SimpleNamespace(client=lambda *args, **kwargs: object()),
    )
    monkeypatch.setattr(worker, "LLMBridge", FakeBridge)
    monkeypatch.setattr(worker, "Outbox", FakeOutbox)
    monkeypatch.setattr(worker, "consume", fake_consume)
    monkeypatch.setattr(
        worker,
        "asyncio",
        SimpleNamespace(Lock=real_asyncio.Lock, gather=fake_gather),
    )
    monkeypatch.setenv("OPS_SERVICE_TOKEN", "service-token")
    monkeypatch.setenv("OPS_S3_BUCKET", "bucket")
    monkeypatch.setenv("TRACKER_URL", "http://tracker-api:8081")
    monkeypatch.setenv("RABBITMQ_URL", "amqp://test/")
    monkeypatch.setenv("SFT_OUTBOX_DB", "/tmp/outbox.sqlite")
    for key in (
        "VLLM_BASE_URL",
        "VLLM_BASE_URLS",
        "VLLM_API_KEY",
        "SFT_LLM_MAX_ATTEMPTS",
        "SFT_LLM_RPC_TIMEOUT",
    ):
        monkeypatch.setenv(key, "initial")

    error = None
    try:
        asyncio.run(worker.run())
    except RuntimeError as exc:
        error = exc

    return SimpleNamespace(
        worker=worker,
        connections=connections,
        connect_urls=connect_urls,
        bridges=bridges,
        outboxes=outboxes,
        consumed=consumed,
        error=error,
        channels=[channel for conn in connections for channel in conn.channels],
    )


def test_sft_consume_and_outbox_use_dedicated_rabbitmq_connection(monkeypatch):
    result = run_worker(monkeypatch)

    assert result.error is None
    assert result.connect_urls == ["amqp://test/", "amqp://test/"]
    assert len(result.connections) == 2
    bridge_connection, sft_connection = result.connections
    assert result.bridges[0].connection is bridge_connection
    assert result.bridges[0].started is True

    # The bridge owns a channel on the first connection, while consume/outbox
    # get a channel from the dedicated second connection.
    assert len(bridge_connection.channels) == 1
    assert len(sft_connection.channels) == 1
    used_channel = result.consumed["channel"]
    assert used_channel is sft_connection.channels[0]
    assert used_channel is not bridge_connection.channels[0]
    assert result.consumed["outbox"] is result.outboxes[0]
    assert result.consumed["bucket"] == "bucket"
    assert result.consumed["token"] == "service-token"

    assert bridge_connection.closed is True
    assert sft_connection.closed is True
    assert result.bridges[0].closed is True
    assert result.outboxes[0].closed is True


def test_sft_worker_closes_dedicated_connection_on_consume_failure(monkeypatch):
    result = run_worker(monkeypatch, fail_consume=True)

    assert result.error is not None and str(result.error) == "consume failed"
    assert len(result.connections) == 2
    assert all(connection.closed for connection in result.connections)
    assert result.bridges[0].closed is True
    assert result.outboxes[0].closed is True
