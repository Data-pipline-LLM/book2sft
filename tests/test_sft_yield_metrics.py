"""Exercise the real SFT aggregation path without a live model or Docker."""
import json
import tempfile
import unittest
from pathlib import Path

from backend import main


class MockRunner(main.JobManager):
    def __init__(self, path):
        self.path = path

    def job_dir(self, jid):
        return self.path

    async def set_stage(self, *args, **kwargs):
        pass

    async def finish_stage(self, *args, **kwargs):
        pass

    async def persist(self, *args, **kwargs):
        pass

    async def update_sft_stage(self, *args, **kwargs):
        pass

    async def run_one_sft_chunk(self, client, semaphore, job, chunks, index):
        if index == 0:
            return index, {'final_decision': 'reject', 'chunk_outcome': 'heuristic_reject',
                           'instruction_value_assessment': {'assessment': {'decision': 'reject'}}}, 0.1
        return index, {'error': True, 'chunk_outcome': 'planner_model_error',
                       'generation': {'telemetry': {'metrics': {'unified_planner_rejection_counts': {
                           'no_verified_anchor_evidence': 2}}}}}, 0.2


class YieldMetricsTests(unittest.IsolatedAsyncioTestCase):
    async def test_failed_and_rejected_chunks_and_page_goal_are_distinct(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as t, patch.object(main, 'SFT_TARGET_PAIRS_PER_PAGE', 1.0):
            root = Path(t)
            (root / 'artifacts').mkdir()
            main.write_jsonl(root / 'artifacts/chunks.jsonl', [
                {'id': 'a', 'ps': 0, 'pe': 1}, {'id': 'b', 'ps': 1, 'pe': 3}])
            main.write_json(root / 'artifacts/ocr.json', {'pages': [{}] * 5})
            await MockRunner(root).run_sft(main.JobState('test', 'book.pdf', 0))
            metrics = json.loads((root / 'sft/sft_metrics.json').read_text())
            self.assertEqual(metrics['chunk_outcomes'], {'heuristic_reject': 1, 'planner_model_error': 1})
            self.assertEqual(metrics['target_pairs'], 5)
            self.assertEqual(metrics['coverage_shortfall'], 5)
            self.assertEqual(metrics['failed_chunks'], 1)
            self.assertEqual(metrics['rejected_chunks'], 1)
            self.assertEqual(metrics['planner_rejection_counts'], {'no_verified_anchor_evidence': 2})
