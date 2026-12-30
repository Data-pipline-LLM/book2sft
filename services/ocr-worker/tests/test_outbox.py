import asyncio
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from ocr_worker.outbox import Outbox


class WorkerOutboxCase(unittest.TestCase):
    def test_replays_after_restart_and_marks_only_confirmed_event(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "outbox.sqlite")
            first = Outbox(path)
            first.add("event-1", b'{"done":true}')
            first.close()
            seen = []

            class Exchange:
                async def publish(self, message, **kwargs):
                    seen.append((message, kwargs))
                    return True

            class Channel:
                default_exchange = Exchange()

            fake = types.SimpleNamespace(
                Message=lambda **kw: kw,
                DeliveryMode=types.SimpleNamespace(PERSISTENT="persistent"),
            )
            second = Outbox(path)
            try:
                with patch.dict(sys.modules, {"aio_pika": fake}):
                    self.assertEqual(asyncio.run(second.flush(Channel())), 1)
                    self.assertEqual(asyncio.run(second.flush(Channel())), 0)
            finally:
                second.close()
            self.assertEqual(len(seen), 1)
            self.assertEqual(seen[0][0]["body"], b'{"done":true}')
            self.assertEqual(seen[0][1]["routing_key"], "q.events")
