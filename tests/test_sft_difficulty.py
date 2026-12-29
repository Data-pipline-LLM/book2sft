import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services/sft-worker/src/sft_worker/vendor"))
"""Offline difficulty regressions using deterministic scripted model responses."""
import json
import os
import unittest
from unittest.mock import AsyncMock, patch

from difficulty_policy import band, parse_rating, final_label, distribution
from unified_semantic_planner import UnifiedSemanticPlanner
from generate_instruction import PromptBuilder
from models import TaskType

SOURCE = "گیاهان برای ساخت قند از انرژی نور استفاده می‌کنند. ریشه آب را از خاک جذب می‌کند."

def raw_rating(reasoning=0, integration=0, constraints=0, abstraction=0, score=1):
    return dict(reasoning=reasoning, integration=integration, constraints=constraints,
                abstraction=abstraction, score=score,
                rationale="Question requires the specified operation.")


class PolicyTest(unittest.TestCase):
    def test_numeric_score_is_calculated_and_total_mismatch_recorded(self):
        item = parse_rating(raw_rating(2, 2, 1, 0, 10), "planner")
        self.assertEqual(item["score"], 6)
        self.assertTrue(item["score_corrected"])
        self.assertEqual(item["band"], "medium")
        self.assertEqual(item["reported_score"], 10)

    def test_minimum_and_maximum(self):
        self.assertEqual(parse_rating(raw_rating(), "planner")["score"], 1)
        self.assertEqual(parse_rating(raw_rating(3, 3, 2, 1, 10), "planner")["score"], 10)
        self.assertEqual([band(x) for x in (1, 3, 4, 6, 7, 8, 9, 10)],
                         ["easy", "easy", "medium", "medium", "hard", "hard", "expert", "expert"])

    def test_no_fake_ratings(self):
        for bad in (None, {}, raw_rating(reasoning=True), raw_rating(integration=4),
                    raw_rating(reasoning=0, integration=3), raw_rating(reasoning=0, abstraction=1),
                    {**raw_rating(), "rationale": ""}):
            self.assertIsNone(parse_rating(bad, "planner"))

    def test_only_final_evaluator_labels_count(self):
        planned = parse_rating(raw_rating(), "planner")
        verified = parse_rating(raw_rating(2, 1, 0, 0, 4), "final_evaluator")
        self.assertIsNone(final_label({"difficulty": planned}))
        self.assertEqual(distribution([{"difficulty": planned}, {"difficulty": verified}, {}]), {"unrated": 2, "4": 1})
        self.assertIsNone(final_label({"difficulty": {**verified, "score": 10}}))

    @patch.dict(os.environ, {"SFT_DIFFICULTY_ENABLED":"1","SFT_COVERAGE_PASS":"0"})
    def test_planner_propagates_difficulty(self):
        row = dict(task="grounded_qa", summary="ساخت قند با انرژی نور", question_blueprint="گیاهان برای ساخت قند از چه انرژی استفاده می‌کنند؟",
                   evidence=[SOURCE.split(".")[0]], answer_plan=[{"role":"core_answer","evidence":SOURCE.split(".")[0]}],
                   difficulty=raw_rating())
        class Model:
            def generate(self, prompt, **kwargs):
                self.prompt = prompt
                return json.dumps({"targets":[row]}, ensure_ascii=False)
        model = Model()
        assignments, diag = UnifiedSemanticPlanner().plan(model, anchor_text=SOURCE, generation_context=SOURCE,
            max_targets=1, output_language="fa", max_tokens=5000)
        self.assertEqual(len(assignments), 1)
        target, task = assignments[0]
        self.assertEqual(target.to_dict()["difficulty_plan"]["score"], 1)
        self.assertEqual(diag["planned_difficulty_counts"], {"1":1})
        self.assertIn("DIFFICULTY RUBRIC", model.prompt)
        prompt = PromptBuilder.build_targeted(task=task, anchor_text=SOURCE, generation_context=SOURCE,
                          target=target, attributes={}, output_language="fa", standalone_sft=True)
        self.assertIn("PLANNED COGNITIVE DEMAND: 1/10", prompt)


@patch.dict(os.environ, {"SFT_DIFFICULTY_ENABLED":"1", "SFT_DIFFICULTY_REQUIRE_RATING":"0",
                        "VLLM_BASE_URL":"http://mock:8000/v1", "VLLM_API_KEY":"mock"})
class FinalEvaluationTest(unittest.IsolatedAsyncioTestCase):
    async def test_final_judge_blind_to_plan_and_uses_actual_question(self):
        from services.translation_evaluation import app as qa
        from services.orchestrator import app as orch
        pair = {"question": "گیاهان برای ساخت قند از چه انرژی استفاده می‌کنند؟",
                "response": "گیاهان از انرژی نور استفاده می‌کنند."}
        planned = parse_rating(raw_rating(3, 3, 2, 1, 10), "planner")
        meta = {"generation_metadata":{"difficulty_plan":planned}, "translation_skipped":True}
        output = {"scores": {k: 4.5 for k in qa.ALL_METRICS},
                  "summary":"good", "decision":"accept","error_tags":[], "difficulty":raw_rating()}
        mock = AsyncMock(return_value=json.dumps(output))
        req = qa.EvaluateRequest(mode="instruction", english=pair, persian=pair, source_context=SOURCE, metadata=meta)
        with patch.object(qa.JUDGE, "generate_async", mock):
            result = await qa._evaluate(req)
        self.assertEqual(result["final_decision"], "accept")
        self.assertEqual(result["difficulty"]["score"],1)
        prompt = mock.call_args.kwargs["prompt"]
        self.assertNotIn('"difficulty_plan"', prompt)
        self.assertIn(pair["question"], prompt)
        self.assertEqual(mock.call_count, 1)
        propagated = orch._difficulty_output(result, {"metadata":{"difficulty_plan":planned}})
        self.assertEqual(propagated["difficulty"]["score_delta"], -9)

    async def test_missing_rating_does_not_invent_score(self):
        from services.translation_evaluation import app as qa
        pair = {"question":"گیاهان برای ساخت قند از چه انرژی استفاده می‌کنند؟","response":"از انرژی نور."}
        req = qa.EvaluateRequest(mode="instruction", english=pair, persian=pair, source_context=SOURCE,
                                 metadata={"translation_skipped":True})
        output = {"scores":{k:4.5 for k in qa.ALL_METRICS}, "decision":"accept","summary":"ok","error_tags":[]}
        with patch.object(qa.JUDGE,"generate_async",AsyncMock(return_value=json.dumps(output))):
            result=await qa._evaluate(req)
        self.assertEqual(result["final_decision"], "accept")
        self.assertIsNone(result["difficulty"])
        with patch.dict(os.environ, {"SFT_DIFFICULTY_REQUIRE_RATING":"1"}), patch.object(qa.JUDGE,"generate_async",AsyncMock(return_value=json.dumps(output))):
            result=await qa._evaluate(req)
        self.assertEqual(result["final_decision"], "reject")

    async def test_translation_mode_no_difficulty_prompt(self):
        from services.translation_evaluation import app as qa
        self.assertNotIn("DIFFICULTY RUBRIC", qa.build_user_prompt("translation", {}, {}))

    async def test_quality_first_book_selection_difficulty_tiebreak(self):
        from services.orchestrator import app as orch
        def row(id, score, raw):
            return {"id":id,"original_idx":0,"final_decision":"accept","final_score":score,
                    "difficulty":parse_rating(raw,"final_evaluator")}
        easy = row("a", 4.7, raw_rating())
        easy2 = row("b", 4.6, raw_rating())
        hard = row("c", 4.6, raw_rating(3,2,1,1,8))
        weak = row("d", 3.8, raw_rating(3,3,2,1,10))
        with patch.object(orch,"_instruction_semantic_similarity",return_value=0), patch.object(orch,"_pair_concept_similarity",return_value=0):
            chosen=orch._select_instruction_book_pairs([easy,easy2,hard,weak],2,2)
        self.assertEqual([x["id"] for x in chosen],["a","c"])


if __name__ == "__main__":
    unittest.main()
