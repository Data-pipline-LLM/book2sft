import hashlib
import io
import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from review.core import get_verified, pair_question_answer, pairs_from_results
from review.selection import select_book


class Body(io.BytesIO):
    def iter_chunks(self, chunk_size):
        while part := self.read(chunk_size):
            yield part


class Objects:
    def __init__(self, value):
        self.value = value

    def get_object(self, **kwargs):
        return {"Body": Body(self.value)}


def test_review_checks_manifest_before_reading_result():
    value = b'{"final_pairs": []}'
    digest = hashlib.sha256(value).hexdigest()
    manifest = {"key": "a" * 32 + "/" + digest, "sha256": digest, "size": len(value)}
    assert get_verified(Objects(value), "bucket", manifest) == value
    with pytest.raises(ValueError, match="checksum"):
        get_verified(Objects(b"corrupt"), "bucket", manifest)


def test_review_selects_only_accepted_pairs():
    result = {
        "final_pairs": [
            {"quality_decision": "accept", "source_pair": {}},
            {"quality_decision": "reject"},
        ]
    }
    candidates, all_pairs = pairs_from_results([("chunk-1", result)])
    assert len(candidates) == 1 and len(all_pairs) == 2
    assert candidates[0]["source_pair"]["source_chunk_id"] == "chunk-1"


def test_review_extracts_persian_pair_for_axolotl():
    assert pair_question_answer(
        {"persian": {"question": "سؤال", "response": "پاسخ"}}
    ) == ("سؤال", "پاسخ")


def test_review_embeds_book_selection_without_sft_http():
    async def run():
        loop = asyncio.get_running_loop()

        def tick():
            loop.call_later(0.01, tick)

        tick()
        return await select_book({"book_id": "book", "pairs": [], "max_pairs": 1})

    result = asyncio.run(run())
    assert result["book_id"] == "book"
    assert result["selected_pairs"] == []
