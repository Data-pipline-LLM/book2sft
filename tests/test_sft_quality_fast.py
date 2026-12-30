import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services/sft-worker/src/sft_worker/vendor"))
"""Offline regression tests for SFT question quality and argument coverage.

Run: PYTHONPATH=.:sft-generation VLLM_BASE_URL=http://localhost:8000/v1 python -m unittest discover -s tests -p 'test_sft_quality_fast.py'
"""
import json
import unittest

from quality_policy import standalone_problem, is_reasoning_source
from generate_instruction import SemanticTargetPlanner, PairValidator, SemanticTarget, PromptBuilder
from models import InstructionPair, TaskType


class StaticModel:
    def __init__(self, data):
        self.data = data
        self.calls = 0

    def generate(self, *_args, **_kwargs):
        self.calls += 1
        return json.dumps(self.data, ensure_ascii=False)


class FastQualityTests(unittest.TestCase):
    def test_human_feedback_examples_rejected(self):
        problems = [
            'چرا چهار پاسخ در مواجهه با اشکال مورد بحث کافی نبودند؟',
            'اصل زیربنایی قانون علیت چیست؟ با مثال های موجود در متن توضیح دهید.',
            'بر اساس متن، تفاوت وجود عینی و ذهنی چیست؟',
            'مابه الامتیاز و مابه الاشتراک در سه قسم ذکر شده در متن چیست؟',
        ]
        for question in problems:
            with self.subTest(question=question):
                self.assertEqual(standalone_problem(question), 'context_dependent_instruction')

    def test_rejects_ambiguous_response_too(self):
        self.assertEqual(
            standalone_problem('اصل قانون علیت را توضیح دهید.', 'طبق متن، اصل علیت چنین است.'),
            'context_dependent_response',
        )

    def test_isolated_premise_rejected_for_argument_target(self):
        self.assertEqual(
            standalone_problem('مقدمه دوم برهان وجود ذهنی چیست؟', topic='برهان وجود ذهنی', dependency_type='argument_chain'),
            'orphan_premise_question',
        )
        self.assertIsNone(standalone_problem(
            'مقدمات برهان وجود ذهنی چیست و چگونه به نتیجه می‌رسند؟',
            topic='برهان وجود ذهنی', dependency_type='argument_chain'))

    def test_ordinal_issue_requires_verifiable_topic(self):
        topic = 'نظریه وجود ذهنی'
        self.assertEqual(standalone_problem('چرا اشکال دوم دشوارتر است؟', topic=topic),
                         'missing_explicit_reasoning_topic')
        self.assertIsNone(standalone_problem(
            'چرا اشکال دوم در نظریه وجود ذهنی دشوارتر از اشکال اول است؟', topic=topic))

    def test_planner_rejects_orphan_argument_without_another_model_call(self):
        source = 'در برهان وجود ذهنی، مقدمه نخست وجود صورت علمی است. بنابراین نتیجه، تحقق وجود ذهنی است.'
        row = {
            'target_id': 'proof', 'topic': 'وجود ذهنی',
            'summary': 'استدلال درباره برهان وجود ذهنی',
            'dependency_type': 'argument_chain',
            'evidence': ['مقدمه نخست وجود صورت علمی است'],
            'answer_plan': [{'role': 'reason', 'evidence': 'مقدمه نخست وجود صورت علمی است', 'required': True}],
            'recommended_tasks': ['analysis'], 'anchor_supported': True,
        }
        model = StaticModel({'targets': [row]})
        targets, diag = SemanticTargetPlanner().plan(model, source, source, [TaskType.ANALYSIS], 2, 'fa')
        self.assertEqual(model.calls, 1)
        self.assertEqual(len(targets), 0)
        self.assertEqual(diag['rejected_incomplete_reasoning'], 1)

    def test_planner_accepts_complete_argument(self):
        source = 'در برهان وجود ذهنی، مقدمه نخست وجود صورت علمی است. بنابراین نتیجه، تحقق وجود ذهنی است.'
        row = {
            'target_id': 'proof', 'topic': 'وجود ذهنی',
            'summary': 'استدلال درباره برهان وجود ذهنی',
            'dependency_type': 'argument_chain',
            'evidence': ['مقدمه نخست وجود صورت علمی است', 'نتیجه تحقق وجود ذهنی است'],
            'answer_plan': [
                {'role': 'reason', 'evidence': 'مقدمه نخست وجود صورت علمی است', 'required': True},
                {'role': 'conclusion', 'evidence': 'نتیجه تحقق وجود ذهنی است', 'required': True},
            ],
            'recommended_tasks': ['analysis'], 'anchor_supported': True,
        }
        model = StaticModel({'targets': [row]})
        targets, diag = SemanticTargetPlanner().plan(model, source, source, [TaskType.ANALYSIS], 2, 'fa')
        self.assertEqual(model.calls, 1)
        self.assertEqual(len(targets), 1)
        self.assertEqual(targets[0].topic, 'وجود ذهنی')
        self.assertTrue(diag['accepted'])

    def test_validator_checks_topic_with_zero_llm_calls(self):
        source = 'نظریه وجود ذهنی درباره اشکال اول و دوم و پاسخ به آنها بحث می‌کند.'
        pair = InstructionPair(
            pair_id='x', source_chunk_id='chunk_1', task_type='qa',
            instruction='چرا اشکال دوم دشوارتر از اشکال اول است؟',
            response='پاسخ این است که اشکال دوم به دلیل اختلاف مقدمات نسبت به اشکال اول دشوارتر خواهد بود.',
            metadata={'standalone_sft': True, 'semantic_target': {'topic': 'نظریه وجود ذهنی'}},
        )
        accepted, reason = PairValidator().validate_with_reason(pair, source, 'fa')
        self.assertFalse(accepted)
        self.assertEqual(reason, 'missing_explicit_reasoning_topic')

    def test_repair_prompt_uses_previous_failure_without_new_stage(self):
        target = SemanticTarget(target_id='x', summary='اشکالات نظریه وجود ذهنی', evidence=['نظریه وجود ذهنی'], recommended_tasks=['qa'], topic='نظریه وجود ذهنی')
        prompt = PromptBuilder.build_targeted(
            TaskType.QA, 'نظریه وجود ذهنی', 'نظریه وجود ذهنی', target,
            repair_feedback='missing_explicit_reasoning_topic',
        )
        self.assertIn('missing_explicit_reasoning_topic', prompt)
        self.assertIn('نظریه وجود ذهنی', prompt)


if __name__ == '__main__':
    unittest.main()
