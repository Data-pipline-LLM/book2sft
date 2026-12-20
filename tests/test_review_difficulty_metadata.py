import unittest
from tools.sft_jsonl_to_review_pdf_audit import build_items, make_document_html


class ReviewDifficultyTest(unittest.TestCase):
    def item(self, rating):
        items, _ = build_items([{"id": "p1", "question": "پرسش", "answer": "پاسخ",
                                 "difficulty": rating, "final_decision": "accept"}],
                               {}, language="fa", include_rejected=True, page_offset=0, limit=0)
        return items[0]

    def test_final_rating_visible(self):
        item = self.item({"stage": "final_evaluator", "score": 5})
        self.assertEqual(item.difficulty, "۵ از ۱۰")
        html = make_document_html([item], book_title="کتاب", include_reference_text=False,
                                  reference_max_chars=1000, show_ids=False)
        self.assertIn("درجه سختی:", html)
        self.assertIn("۵ از ۱۰", html)

    def test_missing_or_unverified_rating(self):
        for bad in (None, {}, {"stage": "planner", "score": 5},
                    {"stage": "final_evaluator", "score": True},
                    {"stage": "final_evaluator", "score": 11}):
            self.assertEqual(self.item(bad).difficulty, "ارزیابی نشده")
