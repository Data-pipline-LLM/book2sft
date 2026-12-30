import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services/sft-worker/src/sft_worker/vendor"))
"""Regression cases for genre-neutral source filtering and evaluation."""
import os
import unittest
os.environ.setdefault("VLLM_BASE_URL", "http://mock:8000/v1")
from genre_policy import GENRE_GUIDANCE, PUBLICATION_QUESTION_RE
from instruction_value_assessment import HeuristicFilter, LLMContentAssessor
from diversity_engine import ContentAffordanceProfiler


class GenrePolicyTest(unittest.TestCase):
    def test_domain_prices_are_not_publication_metadata(self):
        text = "قیمت کالا با افزایش تقاضا تغییر می‌کند.\nقیمت مسکن در شهرهای بزرگ تابع عرضه و تقاضاست."
        self.assertEqual(HeuristicFilter().assess_source_value(text)["contact_line_ratio"], 0)
        profile = ContentAffordanceProfiler().profile(text)
        self.assertNotEqual(profile.content_type, "low_value_frontmatter")
        self.assertFalse(PUBLICATION_QUESTION_RE.search("قیمت کالا با افزایش تقاضا چه تغییری می‌کند؟"))

    def test_publication_metadata_still_filtered(self):
        text = "شابک: 9781234567890\nناشر: نمونه\nشمارگان: ۱۰۰۰"
        self.assertEqual(HeuristicFilter().assess_source_value(text)["source_value_class"], "low_value_frontmatter")
        self.assertTrue(PUBLICATION_QUESTION_RE.search("قیمت این کتاب چقدر است؟"))

    def test_assessor_prompt_covers_genres(self):
        prompt = LLMContentAssessor().build_prompt("متن نمونه")
        self.assertIn(GENRE_GUIDANCE, prompt)
        for word in ("Narrative/novels", "Humor/satire", "Poetry/literature", "Philosophy/religion"):
            self.assertIn(word, prompt)

    def test_deterministic_gate_leaves_domain_prices_and_literature_to_judge(self):
        from services.translation_evaluation.app import deterministic_instruction_reject
        self.assertIsNone(deterministic_instruction_reject(
            "قیمت کالا در اثر افزایش عرضه چه تغییری می‌کند؟", "کاهش می‌یابد.",
            "افزایش عرضه قیمت کالا را کاهش می‌دهد.", standalone_sft=False))
        self.assertIsNone(deterministic_instruction_reject(
            "منظور شاعر از تصویر باران چیست؟", "می‌توان آن را نشانه تازگی دانست.",
            "باران رسید و باغ دوباره جوان شد.",
            {"content_profile": {"content_type": "poetry_or_verse"}}, standalone_sft=False))
        self.assertEqual(deterministic_instruction_reject(
            "قیمت این کتاب چقدر است؟", "صد تومان.", "قیمت این کتاب: صد تومان.",
            standalone_sft=False)["tag"], "low_value_metadata_question")
