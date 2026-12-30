import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from tracker.state import Decision, decide


class TrackerCase(unittest.TestCase):
    def setUp(self):
        self.job = {"id": "job", "status": "running", "epoch": 2}
        self.event = {
            "job_id": "job",
            "stage": "ocr",
            "status": "completed",
            "epoch": 2,
        }

    def test_epoch_and_duplicate_fence(self):
        self.assertEqual(decide(self.job, self.event, set()), Decision(True, "chunker"))
        self.assertFalse(decide(self.job, {**self.event, "epoch": 1}, set()).accepted)
        self.assertFalse(decide(self.job, self.event, {"ocr"}).accepted)
        self.assertFalse(
            decide({**self.job, "status": "cancelled"}, self.event, set()).accepted
        )

    def test_sft_fan_in(self):
        event = {**self.event, "stage": "sft"}
        done = {"ocr", "chunker"}
        self.assertFalse(decide(self.job, event, done, 3, 2).accepted)
        self.assertEqual(decide(self.job, event, done, 3, 3), Decision(True, "review"))
