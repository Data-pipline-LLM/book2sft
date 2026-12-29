import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services/sft-worker/src/sft_worker/vendor"))
"""Offline regression tests for evidence-preserving SFT yield improvements."""
import json
import os
import unittest
from unittest.mock import patch

from generate_instruction import PairValidator
from instruction_value_assessment import LLMContentAssessor
from models import InstructionPair
from response_quality import assess_and_revise
from unified_semantic_planner import UnifiedSemanticPlanner


SOURCE = ('Plants use light energy to make sugars through photosynthesis. '
          'Roots absorb water and mineral nutrients from the soil.')
QUESTION = 'How do plants make sugars?'
ANSWER = 'Plants use light energy to make sugars through the process of photosynthesis.'


def row(quote, question):
    return {'task': 'grounded_qa', 'summary': quote, 'question_blueprint': question,
            'evidence': [quote], 'answer_plan': [{'role': 'core_answer', 'evidence': quote, 'required': True}]}


class Model:
    def __init__(self, *outputs):
        self.outputs = iter(outputs)
        self.prompts = []

    def generate(self, prompt, **kwargs):
        self.prompts.append(prompt)
        return json.dumps(next(self.outputs), ensure_ascii=False)


class CoverageTests(unittest.TestCase):
    def pair(self):
        return InstructionPair(pair_id='p', source_chunk_id='c', task_type='grounded_qa',
                               instruction=QUESTION, response=ANSWER)

    def test_revision_validates_without_self_duplicate_and_keeps_real_dedup(self):
        v = PairValidator()
        p = self.pair()
        self.assertEqual(v.validate_with_reason(p, SOURCE, 'en'), (True, 'accepted'))
        first = dict(fidelity_pass=True, argument_integrity_pass=True, evidence_verified=True,
                     complete=False, flow_good=True, depth_sufficient=True)
        final = dict(first, complete=True)
        model = Model({'instruction': QUESTION, 'response': ANSWER + ' Light provides the energy.'})
        with patch('response_quality._judge', side_effect=[first, final]):
            verified, report = assess_and_revise(model, p, source=SOURCE, required_steps=[],
                                                task='grounded_qa', validator=v, expected_language='en')
        self.assertIs(verified, p)
        self.assertEqual(report['status'], 'revised_verified')
        self.assertEqual(v.validate_with_reason(p, SOURCE, 'en'), (False, 'duplicate_instruction'))
        v.release_instruction(p)
        self.assertEqual(v.validate_with_reason(p, SOURCE, 'en'), (True, 'accepted'))

    def test_revision_still_rejects_bad_content(self):
        v = PairValidator()
        p = self.pair()
        self.assertTrue(v.validate(p, SOURCE, 'en'))
        first = dict(fidelity_pass=True, argument_integrity_pass=True, evidence_verified=True,
                     complete=False, flow_good=True, depth_sufficient=True)
        with patch('response_quality._judge', return_value=first) as judge:
            verified, report = assess_and_revise(Model({'instruction': QUESTION, 'response': 'Short.'}),
                                                p, source=SOURCE, required_steps=[], task='grounded_qa',
                                                validator=v, expected_language='en')
        self.assertIsNone(verified)
        self.assertEqual(report['validation'], 'response_too_short')
        self.assertEqual(p.response, ANSWER)
        self.assertEqual(judge.call_count, 1)

    @patch.dict(os.environ, {'SFT_COVERAGE_PASS': '1'})
    def test_coverage_pass_merges_distinct_attested_targets(self):
        a, b = SOURCE.split('. ', 1)
        one = row(a, QUESTION)
        two = row(b, 'What do roots absorb from the soil?')
        invalid = row('Plants grow exclusively in outer space.', 'Where do plants grow?')
        model = Model({'targets': [one]}, {'targets': [one, two, invalid]})
        result, diag = UnifiedSemanticPlanner().plan(model, anchor_text=SOURCE, generation_context=SOURCE,
                                                    max_targets=4, output_language='en', max_tokens=4000)
        self.assertEqual(len(result), 2)
        self.assertEqual(len({t.target_id for t, _ in result}), 2)
        self.assertEqual(diag['llm_calls'], 2)
        self.assertEqual(diag['coverage_targets_added'], 1)
        self.assertIn(QUESTION, model.prompts[1])

    @patch.dict(os.environ, {'SFT_COVERAGE_PASS': '1'})
    def test_empty_plan_does_not_force_questions(self):
        model = Model({'targets': []})
        result, diag = UnifiedSemanticPlanner().plan(model, anchor_text=SOURCE, generation_context=SOURCE,
                                                    max_targets=12, output_language='en', max_tokens=4000)
        self.assertEqual(result, [])
        self.assertEqual(len(model.prompts), 1)

    def test_assessment_reads_anchor_tail_and_labels_context(self):
        anchor = 'a' * 3100 + ' distinct anchor ending'
        prompt = LLMContentAssessor().build_prompt(anchor, 'neighbor evidence')
        self.assertIn(anchor, prompt)
        self.assertIn('neighbor evidence', prompt)
        self.assertIn('do not score neighbor-only material', prompt)


if __name__ == '__main__':
    unittest.main()
