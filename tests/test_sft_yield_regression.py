import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services/sft-worker/src/sft_worker/vendor"))
"""Offline regression tests for bounded SFT recovery; no real LLM calls."""
import json
import os
import unittest
from unittest.mock import patch

from instruction_value_assessment import InstructionValueAssessor, LLMContentAssessor
from models import DocumentChunk, Decision
from unified_semantic_planner import UnifiedSemanticPlanner

SOURCE = ('Plants use light energy to make sugars through photosynthesis. '
          'Roots absorb water and mineral nutrients from the soil. '
          'Leaves exchange gases through small openings called stomata. '
          'Water moves through xylem vessels from roots toward leaves.')
SCORES = dict(information_density=2, conceptual_richness=2,
              explanatory_potential=2, factual_groundedness=4, task_suitability=2)


def target(quote, question):
    return {'task': 'grounded_qa', 'summary': quote, 'question_blueprint': question,
            'evidence': [quote], 'answer_plan': [{'role': 'core_answer', 'evidence': quote}]}


class ScriptedModel:
    def __init__(self, *outputs):
        self.outputs = iter(outputs)
        self.calls = []

    def generate(self, prompt, **kwargs):
        self.calls.append((prompt, kwargs))
        value = next(self.outputs)
        if isinstance(value, Exception):
            raise value
        return json.dumps(value)


@patch.dict(os.environ, {'SFT_COVERAGE_PASS': '1', 'SFT_UNIFIED_PLANNER_RECOVERY_RETRY': '1',
                         'SFT_PLANNER_TARGETS_PER_CALL': '4', 'SFT_PLANNER_TOKENS_PER_CALL': '5000'})
class BoundedPlannerTests(unittest.TestCase):
    def plan(self, model, **kwargs):
        return UnifiedSemanticPlanner().plan(model, anchor_text=SOURCE, generation_context=SOURCE,
            max_targets=12, output_language='en', max_tokens=12000, recover_empty=True, **kwargs)

    def test_initial_and_coverage_requests_are_bounded(self):
        rows = [target(q, question) for q, question in zip(SOURCE.split('. '), [
            'How do plants make sugars?', 'What do roots absorb from the soil?',
            'How do leaves exchange gases?', 'How does water move through xylem vessels?'])]
        model = ScriptedModel({'targets': rows[:3]}, {'targets': rows[2:]})
        result, diag = self.plan(model)
        self.assertEqual(len(result), 4)
        self.assertEqual(diag['llm_calls'], 2)
        self.assertEqual(diag['coverage_targets_added'], 1)
        self.assertTrue(all(call[1]['max_tokens'] == 5000 for call in model.calls))
        self.assertTrue(all('at most 4 targets' in call[0] for call in model.calls))

    def test_empty_plan_recovers_supported_fact(self):
        row = target(SOURCE.split('. ')[0], 'How do plants make sugars?')
        model = ScriptedModel({'targets': []}, {'targets': [row]})
        result, diag = self.plan(model)
        self.assertEqual(len(result), 1)
        self.assertEqual(diag['llm_calls'], 2)
        self.assertTrue(diag['recovery_attempted'])

    def test_empty_plan_is_not_forced_and_evidence_is_still_required(self):
        invalid = target('Plants grow exclusively in outer space.', 'Where do plants grow?')
        model = ScriptedModel({'targets': []}, {'targets': [invalid]})
        result, diag = self.plan(model)
        self.assertEqual(result, [])
        self.assertEqual(len(model.calls), 2)
        self.assertEqual(diag['rejection_counts']['no_verified_anchor_evidence'], 1)

    def test_model_error_is_not_a_content_rejection(self):
        model = ScriptedModel(TimeoutError())
        result, diag = self.plan(model)
        self.assertEqual(result, [])
        self.assertEqual(diag['reason'], 'model_error')
        self.assertEqual(diag['llm_calls'], 1)

    def test_coverage_error_preserves_primary_target(self):
        row = target(SOURCE.split('. ')[0], 'How do plants make sugars?')
        model = ScriptedModel({'targets': [row]}, TimeoutError())
        result, diag = self.plan(model)
        self.assertEqual(len(result), 1)
        self.assertEqual(diag['coverage_pass']['reason'], 'model_error')


class AssessmentTests(unittest.TestCase):
    def chunk(self):
        return DocumentChunk('c', 'book', SOURCE)

    @patch.dict(os.environ, {'SFT_ASSESSMENT_ADVISORY': '1'})
    def test_low_score_on_structurally_valid_anchor_is_advisory(self):
        assessor = InstructionValueAssessor(model_wrapper=ScriptedModel({'scores': SCORES}))
        result = assessor.assess(self.chunk())
        self.assertEqual(result.decision, Decision.CAUTION)
        self.assertEqual(assessor.last_metrics['original_llm_decision'], 'reject')
        self.assertTrue(assessor.last_metrics['advisory_override'])

    @patch.dict(os.environ, {'SFT_ASSESSMENT_ADVISORY': '0'})
    def test_advisory_can_be_disabled(self):
        assessor = InstructionValueAssessor(model_wrapper=ScriptedModel({'scores': SCORES}))
        self.assertEqual(assessor.assess(self.chunk()).decision, Decision.REJECT)

    def test_structural_rejection_still_skips_llm(self):
        model = ScriptedModel()
        assessor = InstructionValueAssessor(model_wrapper=model)
        self.assertEqual(assessor.assess(DocumentChunk('c', 'book', 'ISBN')).decision, Decision.REJECT)
        self.assertEqual(model.calls, [])

    def test_incomplete_score_object_is_not_interpreted_as_zero(self):
        assessor = LLMContentAssessor(model_wrapper=ScriptedModel({'scores': {'task_suitability': 4}}))
        self.assertIsNone(assessor.assess(self.chunk()))
        self.assertTrue(assessor.last_metrics['score_schema_invalid'])


class OrchestratorOutcomeTests(unittest.IsolatedAsyncioTestCase):
    async def run_with(self, assessment, generator_metrics):
        from services.orchestrator import app as orchestrator
        from unittest.mock import AsyncMock
        response = {'assessment': assessment, 'chunk': {'content': SOURCE}}
        generated = {'pairs': [], 'telemetry': {'metrics': generator_metrics}}
        req = orchestrator.RunRequest(mode='instruction', text=SOURCE,
                                      source_language='en', target_language='en')
        with patch.object(orchestrator, 'post_json', new=AsyncMock(side_effect=[response, generated])):
            return await orchestrator.run_instruction_branch(None, req)

    async def test_planner_error_counts_as_failed(self):
        result = await self.run_with({'decision': 'proceed', 'layer1_passed': True},
                                     {'unified_planner_reason': 'model_error'})
        self.assertTrue(result['error'])
        self.assertEqual(result['chunk_outcome'], 'planner_model_error')
        self.assertIn('generation', result)

    async def test_zero_targets_counts_as_rejected_not_failed(self):
        result = await self.run_with({'decision': 'caution', 'layer1_passed': True},
                                     {'unified_planner_reason': 'no_valid_targets'})
        self.assertFalse(result.get('error', False))
        self.assertEqual(result['chunk_outcome'], 'planner_no_targets')

    async def test_structural_rejection_is_separate(self):
        result = await self.run_with({'decision': 'reject', 'layer1_passed': False}, {})
        self.assertEqual(result['chunk_outcome'], 'heuristic_reject')


if __name__ == '__main__':
    unittest.main()
