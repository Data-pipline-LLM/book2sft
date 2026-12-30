import asyncio
import sys
from pathlib import Path

import pytest

from packages.contracts import Envelope

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from publish.core import execute


def test_publish_requires_committed_review_file_refs():
    payload = {
        "files": {
            "sft/sft_pairs.jsonl": "artifact-1",
            "sft/all_evaluated_pairs.jsonl": "artifact-2",
        },
        "selected_count": 1,
        "chunk_count": 2,
    }
    event = Envelope(
        "event", "publish.requested", 1, "job", "book", None, 1, 1, "idem", payload
    )
    assert asyncio.run(execute(event)) == {"selected_count": 1, "chunk_count": 2}
    event.payload["files"].pop("sft/sft_pairs.jsonl")
    with pytest.raises(ValueError, match="required"):
        asyncio.run(execute(event))
