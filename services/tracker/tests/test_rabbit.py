import asyncio
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from tracker.rabbit import QUEUES, RETRY_QUEUES, connect, declare, publish


class RabbitCase(unittest.TestCase):
    def test_connection_requires_confirm_and_unroutable_detection(self):
        options = []

        class Connection:
            async def channel(self, **kwargs):
                options.append(kwargs)
                return object()

        fake = types.SimpleNamespace(
            connect_robust=lambda url: asyncio.sleep(0, result=Connection())
        )
        with patch.dict(sys.modules, {"aio_pika": fake}):
            asyncio.run(connect("amqp://test"))
        self.assertEqual(
            options, [{"publisher_confirms": True, "on_return_raises": True}]
        )

    def test_quorum_topology_and_dead_letter_binding(self):
        declared = []

        class Queue:
            async def bind(self, exchange, routing_key):
                declared.append(("bind", routing_key))

        class Channel:
            async def declare_exchange(self, *args, **kwargs):
                return object()

            async def declare_queue(self, name, **kwargs):
                declared.append((name, kwargs))
                return Queue()

        with patch.dict(
            sys.modules,
            {
                "aio_pika": types.SimpleNamespace(
                    ExchangeType=types.SimpleNamespace(DIRECT="direct")
                )
            },
        ):
            asyncio.run(declare(Channel()))
        for name in QUEUES:
            self.assertIn(
                (
                    name,
                    {
                        "durable": True,
                        "arguments": {
                            "x-queue-type": "quorum",
                            "x-dead-letter-exchange": "book2sft.dead",
                        },
                    },
                ),
                declared,
            )
            self.assertIn(("bind", name), declared)
        for name in RETRY_QUEUES:
            self.assertIn(
                (
                    name + ".retry",
                    {
                        "durable": True,
                        "arguments": {
                            "x-queue-type": "quorum",
                            "x-message-ttl": 30000,
                            "x-dead-letter-exchange": "",
                            "x-dead-letter-routing-key": name,
                        },
                    },
                ),
                declared,
            )

    def test_confirmed_persistent_publish(self):
        sent = []

        class Exchange:
            async def publish(self, message, **kwargs):
                sent.append((message, kwargs))
                return True

        class Channel:
            default_exchange = Exchange()

        fake = types.SimpleNamespace(
            Message=lambda **kw: kw,
            DeliveryMode=types.SimpleNamespace(PERSISTENT="persistent"),
        )
        with patch.dict(sys.modules, {"aio_pika": fake}):
            asyncio.run(publish(Channel(), "q.ocr", b"{}"))
        self.assertEqual(sent[0][0]["delivery_mode"], "persistent")
        self.assertEqual(sent[0][1]["routing_key"], "q.ocr")
        self.assertTrue(sent[0][1]["mandatory"])
